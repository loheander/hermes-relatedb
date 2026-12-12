"""Thread-affine RelateDB store engine with a bounded single-writer queue.

See ADR-0002, ADR-0005, and tests/e2e/features/memory_schema.feature.
"""

from __future__ import annotations

import math
import queue
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from . import dedupe as _dedupe
from .config import RelateDBConfig
from .embedder import format_vector
from .schema import (
    CAPTURED_ORIGINS,
    FACT_ORIGINS,
    OBSERVATION_KINDS,
    OBSERVATION_ORIGINS,
    OBSERVATION_SPEAKERS,
    STORE_NODE_ID,
    ensure_schema,
    origin_for_episode_kind,
    validate_embedding_dim,
)

#: Default share of ``k`` that captured facts may fill in recall (ADR-0007).
DEFAULT_CAPTURED_SHARE = 0.5
#: Default share of ``k`` that derived observations may fill in recall (ADR-0011).
DEFAULT_OBSERVATION_SHARE = 0.25
DEFAULT_PATTERN_SHARE = 0.15
#: What recall prints for a slot a rollback left without an open fact (ADR-0012).
NO_CONFIRMED_DECISION = "No confirmed decision"
RECALL_POOL_FACTOR = 10
RECALL_POOL_MIN = 64
RECALL_POOL_GROWTH = 4

EPISODE_KINDS: frozenset[str] = frozenset(
    {"message", "tool_call", "memory_write", "delegation", "pre_compress"}
)

DEFAULT_QUEUE_SIZE = 256
DEFAULT_ENQUEUE_TIMEOUT = 5.0
DEFAULT_CALL_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 3
_RETRY_BASE_DELAY_S = 0.01


class StoreClosedError(RuntimeError):
    """Raised when an operation is submitted to a closed store."""


class StoreQueueFullError(TimeoutError):
    """Raised when the bounded worker queue cannot accept work within its timeout."""


class StoreTimeoutError(TimeoutError):
    """Raised when a submitted store operation does not complete within its timeout."""


@dataclass(frozen=True)
class _WorkItem:
    fn: Callable[[Any], Any]
    future: Future[Any]


_CLOSE_SENTINEL = object()


def bump_revision(conn: Any) -> int:
    """Advance the store revision counter by one inside the caller's write and return it (ADR-0012).

    Every write that can change what a Dream proposal assumed (a fact write, a supersession, a
    retraction) calls this on the single worker thread, so the counter only ever grows.
    """
    rows = list(
        conn.execute(
            "MERGE (s:Store {id: $id}) ON CREATE SET s.revision = 0 "
            "SET s.revision = s.revision + 1 RETURN s.revision AS revision",
            {"id": STORE_NODE_ID},
        )
    )
    return int(rows[0]["revision"])


def read_revision(conn: Any) -> int:
    """The current store revision, 0 for a store that has not seen a counted write."""
    rows = list(conn.execute("MATCH (s:Store {id: $id}) RETURN s.revision AS revision", {"id": STORE_NODE_ID}))
    return int(rows[0]["revision"]) if rows and rows[0]["revision"] is not None else 0


def _spawn_worker(target: Callable[[], None], name: str) -> threading.Thread:
    """Spawn a worker thread, propagating Hermes contextvars when available."""
    try:
        from agent.memory_provider import spawn_context_thread
    except ImportError:
        thread = threading.Thread(target=target, name=name, daemon=True)
    else:
        thread = spawn_context_thread(target=target, name=name, daemon=True)
    thread.start()
    return thread


#: Decisions of Dream Mode live in the slot ``dream/<scope>/<topic>`` (ADR-0013).
DECISION_SLOT_PREFIX = "dream/"


def decision_slot(scope: str, topic: str) -> str:
    return f"{DECISION_SLOT_PREFIX}{scope}/{topic}"


#: Inferred patterns live in ``pattern/<topic>`` (personal) or ``pattern/<scope>/<topic>`` (ADR-0014).
PATTERN_SLOT_PREFIX = "pattern/"
PATTERN_KIND = "pattern"


def pattern_slot(scope: str | None, topic: str) -> str:
    return f"{PATTERN_SLOT_PREFIX}{scope}/{topic}" if scope else f"{PATTERN_SLOT_PREFIX}{topic}"


def pattern_scope(slot: str | None) -> str | None:
    """The scope named by a pattern slot; None for a personal pattern. Topics and scopes hold no ``/``."""
    parts = (slot or "").split("/")
    return parts[1] if len(parts) >= 3 else None


def visible_in_scope(slot: str | None, scope: str | None) -> bool:
    """Whether a fact in ``slot`` may be recalled by a session of ``scope`` (ADR-0013, ADR-0014).

    A fact outside ``dream/`` and ``pattern/`` is unscoped and always visible. A decision is visible
    only in its own scope; a session with no scope sees no decision. A pattern with a scope follows
    the same rule; a personal pattern (no scope) is visible everywhere.
    """
    if not slot:
        return True
    if slot.startswith(PATTERN_SLOT_PREFIX):
        owner = pattern_scope(slot)
        return owner is None or owner == scope
    if not slot.startswith(DECISION_SLOT_PREFIX):
        return True
    return scope is not None and slot.startswith(f"{DECISION_SLOT_PREFIX}{scope}/")


def _is_retryable(exc: BaseException) -> bool:
    return getattr(exc, "retryable", False) is True


def conflict_op(fact_id: str, other_id: str, detected_at: str) -> Callable[[Any], None]:
    """The worker-thread function that adds one ``CONFLICTS_WITH`` edge; a repeat adds nothing."""

    def _op(conn: Any) -> None:
        conn.execute(
            "MATCH (a:Fact {id: $a}), (b:Fact {id: $b}) "
            "WHERE NOT EXISTS { MATCH (a)-[:CONFLICTS_WITH]-(b) } "
            "CREATE (a)-[:CONFLICTS_WITH {detectedAt: $at}]->(b)",
            {"a": fact_id, "b": other_id, "at": detected_at},
        )

    return _op


class RelateStore:
    """Single-writer, thread-safe wrapper around a thread-affine ``relate`` connection."""

    def __init__(
        self,
        *,
        config: RelateDBConfig,
        embedding_dim: int,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        enqueue_timeout: float = DEFAULT_ENQUEUE_TIMEOUT,
        call_timeout: float = DEFAULT_CALL_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        if queue_size < 1:
            raise ValueError(f"queue_size must be >= 1, got {queue_size!r}")
        if enqueue_timeout <= 0:
            raise ValueError(f"enqueue_timeout must be > 0, got {enqueue_timeout!r}")
        if call_timeout <= 0:
            raise ValueError(f"call_timeout must be > 0, got {call_timeout!r}")
        if max_retries < 0:
            raise ValueError(f"max_retries must be >= 0, got {max_retries!r}")

        self._config = config
        self._embedding_dim = validate_embedding_dim(embedding_dim)
        self._enqueue_timeout = enqueue_timeout
        self._call_timeout = call_timeout
        self._max_retries = max_retries

        self._queue: queue.Queue[Any] = queue.Queue(maxsize=queue_size)
        self._state_lock = threading.Lock()
        # Ordering gate between one open transaction and every other caller (see ``transaction``).
        self._txn_cv = threading.Condition()
        self._txn_owner: int | None = None
        self._closed = False
        self._ready: Future[None] = Future()
        self._thread = _spawn_worker(
            self._worker_loop,
            name=f"relatedb-store-{config.db_path.name}",
        )

    @classmethod
    def open(
        cls,
        config: RelateDBConfig,
        *,
        embedding_dim: int,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        enqueue_timeout: float = DEFAULT_ENQUEUE_TIMEOUT,
        call_timeout: float = DEFAULT_CALL_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> RelateStore:
        """Open the store on its dedicated worker thread and ensure schema DDL."""
        store = cls(
            config=config,
            embedding_dim=embedding_dim,
            queue_size=queue_size,
            enqueue_timeout=enqueue_timeout,
            call_timeout=call_timeout,
            max_retries=max_retries,
        )
        try:
            store._ready.result(timeout=call_timeout)
        except BaseException:
            store.close()
            raise
        return store

    @property
    def config(self) -> RelateDBConfig:
        return self._config

    @property
    def closed(self) -> bool:
        with self._state_lock:
            return self._closed

    def _worker_loop(self) -> None:
        import relate

        conn = None
        try:
            self._config.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = relate.connect(str(self._config.db_path))
            ensure_schema(conn, self._embedding_dim)
            self._ready.set_result(None)
        except BaseException as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if not self._ready.done():
                self._ready.set_exception(exc)
            return

        try:
            while True:
                item = self._queue.get()
                if item is _CLOSE_SENTINEL:
                    break
                self._execute_item(conn, item)
        finally:
            try:
                flush = getattr(conn, "flush", None)
                if callable(flush):
                    flush()
            finally:
                conn.close()

    def _execute_item(self, conn: Any, item: _WorkItem) -> None:
        if item.future.cancelled():
            return
        for attempt in range(self._max_retries + 1):
            try:
                result = item.fn(conn)
            except BaseException as exc:
                if _is_retryable(exc) and attempt < self._max_retries:
                    time.sleep(_RETRY_BASE_DELAY_S * (2**attempt))
                    continue
                item.future.set_exception(exc)
                return
            item.future.set_result(result)
            return

    def submit(self, fn: Callable[[Any], Any], *, timeout: float | None = None) -> Any:
        """Run ``fn(conn)`` on the owning worker thread and return its result."""
        return self._enqueue(fn, timeout=timeout)

    def _enqueue(self, fn: Callable[[Any], Any], *, timeout: float | None = None) -> Any:
        call_timeout = self._call_timeout if timeout is None else timeout
        future: Future[Any] = Future()
        me = threading.get_ident()
        with self._txn_cv:
            # A write from a thread that did not open the open transaction waits for it to end, so it
            # is never committed with it nor rolled back with it. The put happens under the gate so a
            # transaction cannot begin between the check and the enqueue.
            if not self._txn_cv.wait_for(lambda: self._txn_owner in (None, me), timeout=call_timeout):
                raise StoreTimeoutError(
                    f"Store write waited {call_timeout}s for another thread's open transaction to end"
                )
            with self._state_lock:
                if self._closed:
                    raise StoreClosedError("RelateStore is closed")
                try:
                    self._queue.put(_WorkItem(fn=fn, future=future), timeout=self._enqueue_timeout)
                except queue.Full as exc:
                    raise StoreQueueFullError(
                        f"Store worker queue is full (maxsize={self._queue.maxsize})"
                    ) from exc

        try:
            return future.result(timeout=call_timeout)
        except TimeoutError as exc:
            future.cancel()
            raise StoreTimeoutError(f"Store operation timed out after {call_timeout}s") from exc

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group every ``submit`` made inside the block into one atomic write.

        The block commits when it ends and rolls back when it raises, including a
        ``BaseException`` such as a killed process. Nothing inside it is visible to
        another reader before the commit, and a connection closed without a commit
        discards it. The block owns the store while it is open: a write from any other
        thread waits until the block ends and then runs on its own, so it is never
        committed with, or rolled back with, the block. A write that waits longer than
        the call timeout raises ``StoreTimeoutError``. Transactions do not nest.
        """

        def _begin(conn: Any) -> None:
            conn.autocommit = False

        def _commit(conn: Any) -> None:
            try:
                conn.commit()
            finally:
                conn.autocommit = True

        def _rollback(conn: Any) -> None:
            try:
                conn.rollback()
            finally:
                conn.autocommit = True

        me = threading.get_ident()
        with self._txn_cv:
            if self._txn_owner == me:
                raise RuntimeError("RelateStore transactions do not nest")
            if not self._txn_cv.wait_for(lambda: self._txn_owner is None, timeout=self._call_timeout):
                raise StoreTimeoutError(
                    f"Store transaction waited {self._call_timeout}s for another transaction to end"
                )
            self._txn_owner = me
        try:
            self._enqueue(_begin)
            try:
                yield
            except BaseException:
                try:
                    self._enqueue(_rollback)
                except Exception:
                    pass  # the connection is gone; closing it discards the open transaction
                raise
            else:
                self._enqueue(_commit)
        finally:
            with self._txn_cv:
                self._txn_owner = None
                self._txn_cv.notify_all()

    def publish(self, op: Callable[[Any], Any]) -> Any:
        """Run ``op`` as one atomic write: it commits when ``op`` returns and rolls back when it raises."""
        with self.transaction():
            return self.submit(op)

    def run(self, cypher: str, /, **params: Any) -> list[dict[str, Any]]:
        """Execute a Cypher statement on the worker thread and return row dicts."""
        bound = params or None

        def _query(conn: Any) -> list[dict[str, Any]]:
            cursor = conn.execute(cypher, bound)
            return list(cursor)

        return self.submit(_query)

    def run_read_only(self, cypher: str, /, **params: Any) -> list[dict[str, Any]]:
        """Execute ``cypher`` on a read-only connection and return row dicts (ADR-0022).

        The database refuses every write, so a mutating statement fails whatever it is
        spelled like. The statement runs on the worker thread, after every write queued
        before it and outside any open transaction, so it sees the committed state. The
        connection is opened per call and closed again; it is a snapshot and persists nothing.
        """
        bound = params or None
        db_path = self._config.db_path

        def _query(_writer: Any) -> list[dict[str, Any]]:
            from .storage import connect_read_only

            conn = connect_read_only(db_path)
            try:
                return list(conn.execute(cypher, bound))
            finally:
                conn.close()

        return self.submit(_query)

    def record_episode(
        self,
        *,
        episode_id: str,
        session: str,
        kind: str,
        at: str,
        text: str,
        mentions: Sequence[str] = (),
        summarises: Sequence[str] = (),
        project: str | None = None,
    ) -> None:
        """Idempotently upsert an ``:Episode`` and its ``:MENTIONS`` entity links.

        ``project`` is the session's configured project scope (ADR-0013). It is stored as
        ``Episode.project`` only when given; an unscoped session, and every episode captured
        before the property existed, has none.

        ``summarises`` names the existing episodes this one summarises; each becomes a
        ``(:Episode)-[:SUMMARISES]->(:Episode)`` link (ADR-0014).
        """
        if kind not in EPISODE_KINDS:
            raise ValueError(f"Unsupported episode kind {kind!r}; expected one of {sorted(EPISODE_KINDS)}")
        mention_keys = list(dict.fromkeys(mentions))
        summarised = list(dict.fromkeys(summarises))
        if episode_id in summarised:
            raise ValueError("An episode cannot summarise itself")

        def _op(conn: Any) -> None:
            conn.execute(
                "MERGE (ep:Episode {id: $episode_id}) "
                "ON CREATE SET ep.session = $session, ep.kind = $kind, ep.at = $at, ep.text = $text"
                + (", ep.project = $project" if project is not None else ""),
                {
                    "episode_id": episode_id,
                    "session": session,
                    "kind": kind,
                    "at": at,
                    "text": text,
                    **({"project": project} if project is not None else {}),
                },
            )
            for key in mention_keys:
                conn.execute(
                    "MATCH (ep:Episode {id: $episode_id}) "
                    "MERGE (e:Entity {key: $key}) "
                    "MERGE (ep)-[:MENTIONS]->(e)",
                    {"episode_id": episode_id, "key": key},
                )
            for original in summarised:
                conn.execute(
                    "MATCH (s:Episode {id: $episode_id}), (o:Episode {id: $original}) MERGE (s)-[:SUMMARISES]->(o)",
                    {"episode_id": episode_id, "original": original},
                )

        self.submit(_op)

    def link_summary(self, *, summary_id: str, summarises: Sequence[str]) -> None:
        """Idempotently link an existing episode to the episodes it summarises (ADR-0014)."""
        if summary_id in summarises:
            raise ValueError("An episode cannot summarise itself")
        originals = list(dict.fromkeys(summarises))

        def _op(conn: Any) -> None:
            for original in originals:
                conn.execute(
                    "MATCH (s:Episode {id: $summary}), (o:Episode {id: $original}) MERGE (s)-[:SUMMARISES]->(o)",
                    {"summary": summary_id, "original": original},
                )

        self.submit(_op)

    def record_fact(
        self,
        *,
        fact_id: str,
        text: str,
        slot: str | None,
        valid_from: str,
        recorded_at: str,
        episode_id: str,
        about: Sequence[str] = (),
        embedding: Sequence[float] | None = None,
        supersedes_slot: str | None = None,
        origin: str | None = None,
        run_id: str | None = None,
    ) -> None:
        """Idempotently upsert a ``:Fact``, link provenance, and supersede prior open slot facts.

        ``supersedes_slot`` additionally closes the open facts of a *different* slot
        and links them with ``SUPERSEDES`` (cross-slot supersession).

        ``origin`` records how the fact was captured (see ``schema.FACT_ORIGINS``).
        When omitted it is derived from the kind of the ``episode_id`` episode.
        ``run_id`` marks a fact derived by a Dream run (ADR-0012).
        """
        if origin is not None and origin not in FACT_ORIGINS:
            raise ValueError(f"Unsupported fact origin {origin!r}; expected one of {sorted(FACT_ORIGINS)}")
        vec = (
            format_vector(embedding, expected_dim=self._embedding_dim)
            if embedding is not None
            else None
        )
        about_keys = list(dict.fromkeys(about))
        self.submit(
            self.fact_write_op(
                fact_id=fact_id,
                text=text,
                slot=slot,
                valid_from=valid_from,
                recorded_at=recorded_at,
                episode_id=episode_id,
                about_keys=about_keys,
                vec=vec,
                supersedes_slot=supersedes_slot,
                origin=origin,
                run_id=run_id,
            )
        )

    def fact_write_op(
        self,
        *,
        fact_id: str,
        text: str,
        slot: str | None,
        valid_from: str,
        recorded_at: str,
        episode_id: str,
        about_keys: Sequence[str],
        vec: str | None,
        supersedes_slot: str | None,
        origin: str | None,
        run_id: str | None = None,
    ) -> Callable[[Any], None]:
        """Return the worker-thread function that writes one fact and its links.

        ``record_fact`` submits it alone; the Dream publish runs it inside a larger
        transaction so the fact, the checkpoint and the run record commit together.
        A write that changes the graph advances the store revision and stamps it on the
        fact and on every fact it closes (ADR-0012); replaying a write that changes
        nothing leaves the revision, and so the graph, as it was.
        """

        def _op(conn: Any) -> None:
            is_new = not list(conn.execute("MATCH (f:Fact {id: $fact_id}) RETURN f.id AS id", {"fact_id": fact_id}))
            counted: list[int] = []

            def revision() -> int:
                if not counted:
                    counted.append(bump_revision(conn))
                return counted[0]

            if is_new:
                revision()
            if vec is not None:
                conn.execute(
                    "MERGE (f:Fact {id: $fact_id}) "
                    "ON CREATE SET f.text = $text, f.slot = $slot, f.validFrom = $valid_from, "
                    "f.recordedAt = $recorded_at, f.embedding = vector($embedding, $dim, FLOAT32)",
                    {
                        "fact_id": fact_id,
                        "text": text,
                        "slot": slot,
                        "valid_from": valid_from,
                        "recorded_at": recorded_at,
                        "embedding": vec,
                        "dim": self._embedding_dim,
                    },
                )
            else:
                conn.execute(
                    "MERGE (f:Fact {id: $fact_id}) "
                    "ON CREATE SET f.text = $text, f.slot = $slot, f.validFrom = $valid_from, "
                    "f.recordedAt = $recorded_at",
                    {
                        "fact_id": fact_id,
                        "text": text,
                        "slot": slot,
                        "valid_from": valid_from,
                        "recorded_at": recorded_at,
                    },
                )
            conn.execute(
                "MATCH (f:Fact {id: $fact_id}), (ep:Episode {id: $episode_id}) "
                "MERGE (f)-[:FROM]->(ep)",
                {"fact_id": fact_id, "episode_id": episode_id},
            )
            fact_origin = origin
            if fact_origin is None:
                kinds = list(
                    conn.execute(
                        "MATCH (ep:Episode {id: $episode_id}) RETURN ep.kind AS kind",
                        {"episode_id": episode_id},
                    )
                )
                fact_origin = origin_for_episode_kind(kinds[0]["kind"] if kinds else None)
            conn.execute(
                "MATCH (f:Fact {id: $fact_id}) WHERE f.origin IS NULL SET f.origin = $origin",
                {"fact_id": fact_id, "origin": fact_origin},
            )
            if is_new:
                conn.execute(
                    "MATCH (f:Fact {id: $fact_id}) SET f.revision = $revision",
                    {"fact_id": fact_id, "revision": revision()},
                )
            if run_id is not None:
                conn.execute(
                    "MATCH (f:Fact {id: $fact_id}) WHERE f.runId IS NULL SET f.runId = $run_id",
                    {"fact_id": fact_id, "run_id": run_id},
                )
            for key in about_keys:
                conn.execute(
                    "MATCH (f:Fact {id: $fact_id}) "
                    "MERGE (e:Entity {key: $key}) "
                    "MERGE (f)-[:ABOUT]->(e)",
                    {"fact_id": fact_id, "key": key},
                )
            for old_slot in dict.fromkeys(x for x in (slot, supersedes_slot) if x is not None):
                where = (
                    "WHERE old.slot = $old_slot AND old <> new "
                    "AND old.closedAt IS NULL AND old.recordedAt <= new.recordedAt "
                )
                params = {"fact_id": fact_id, "old_slot": old_slot}
                found = list(
                    conn.execute("MATCH (new:Fact {id: $fact_id}), (old:Fact) " + where + "RETURN count(old) AS c", params)
                )
                if not found or not found[0]["c"]:
                    continue
                conn.execute(
                    "MATCH (new:Fact {id: $fact_id}), (old:Fact) " + where
                    + "SET old.validTo = new.validFrom, old.closedAt = new.recordedAt, old.revision = $revision "
                    "MERGE (new)-[:SUPERSEDES]->(old)",
                    {**params, "revision": revision()},
                )
                # a pattern the user's own write replaced counts as closed by the user (ADR-0014)
                conn.execute(
                    "MATCH (new:Fact {id: $fact_id})-[:SUPERSEDES]->(old:Fact) "
                    "WHERE old.kind = $kind AND old.slot = $old_slot AND old.closedAt = new.recordedAt SET old.closedByUser = true",
                    {**params, "kind": PATTERN_KIND},
                )

        return _op

    def observation_write_op(
        self,
        *,
        observation_id: str,
        text: str,
        kind: str,
        speaker: str,
        sources: Sequence[str],
        episodes: Sequence[str],
        recorded_at: str,
        vec: str | None,
        run_id: str | None = None,
    ) -> Callable[[Any], None]:
        """Return the worker-thread function that writes one ``:Fact:Observation`` (ADR-0011).

        ``run_id`` stamps the observation with the DreamRun that derived it, so ``dream --rollback``
        can close it (ADR-0017).

        ``sources`` are the ids it was derived from (episodes or open facts) and become
        ``DERIVED_FROM`` links. ``episodes`` are the distinct episodes behind them, in
        citation order; ``support`` is their count and the first one is the observation's
        ``FROM`` episode, which recall needs. The write is a merge on ``observation_id``.
        """
        if kind not in OBSERVATION_KINDS:
            raise ValueError(f"Unsupported observation kind {kind!r}; expected one of {list(OBSERVATION_KINDS)}")
        if speaker not in OBSERVATION_SPEAKERS:
            raise ValueError(
                f"Unsupported observation speaker {speaker!r}; expected one of {list(OBSERVATION_SPEAKERS)}"
            )
        if kind == "decision" and speaker != "user":
            raise ValueError("A decision must have speaker 'user'")
        if not sources or not episodes:
            raise ValueError("An observation needs at least one source")
        origin = sorted(OBSERVATION_ORIGINS)[0]
        write_fact = self.fact_write_op(
            fact_id=observation_id,
            text=text,
            slot=None,
            valid_from=recorded_at,
            recorded_at=recorded_at,
            episode_id=episodes[0],
            about_keys=(),
            vec=vec,
            supersedes_slot=None,
            origin=origin,
            run_id=run_id,
        )
        source_ids = list(dict.fromkeys(sources))
        support = len(set(episodes))

        def _op(conn: Any) -> None:
            write_fact(conn)
            conn.execute(
                "MATCH (f:Fact {id: $id}) WHERE f.kind IS NULL "
                "SET f:Observation, f.kind = $kind, f.speaker = $speaker, f.support = $support",
                {"id": observation_id, "kind": kind, "speaker": speaker, "support": support},
            )
            for source in source_ids:
                conn.execute(
                    "MATCH (o:Observation {id: $id}), (s) WHERE s.id = $source AND (s:Episode OR s:Fact) "
                    "MERGE (o)-[:DERIVED_FROM]->(s)",
                    {"id": observation_id, "source": source},
                )

        return _op

    def record_observation(
        self,
        *,
        observation_id: str,
        text: str,
        kind: str,
        speaker: str,
        sources: Sequence[str],
        episodes: Sequence[str],
        recorded_at: str,
        embedding: Sequence[float] | None = None,
        run_id: str | None = None,
    ) -> None:
        """Idempotently upsert one observation and its ``DERIVED_FROM`` links (ADR-0011)."""
        vec = (
            format_vector(embedding, expected_dim=self._embedding_dim) if embedding is not None else None
        )
        self.submit(
            self.observation_write_op(
                observation_id=observation_id,
                text=text,
                kind=kind,
                speaker=speaker,
                sources=sources,
                episodes=episodes,
                recorded_at=recorded_at,
                vec=vec,
                run_id=run_id,
            )
        )

    def pattern_write_op(
        self,
        *,
        pattern_id: str,
        text: str,
        slot: str,
        support: int,
        observations: Sequence[str],
        episodes: Sequence[str],
        recorded_at: str,
        vec: str | None,
        run_id: str | None = None,
    ) -> Callable[[Any], None]:
        """Return the worker-thread function that writes one pattern (ADR-0014).

        A pattern is a ``:Fact`` with ``kind`` ``pattern`` and origin ``dream`` in ``slot``
        (``pattern/<topic>`` or ``pattern/<scope>/<topic>``). ``observations`` are the open
        observation facts it cites and ``episodes`` the distinct original episodes behind them; both
        become ``DERIVED_FROM`` links, and the first episode is the ``FROM`` episode recall needs.
        ``support`` is computed by the caller. An open fact already in the slot is superseded, as for
        any fact; the write is a merge on ``pattern_id``.
        """
        if not observations or not episodes:
            raise ValueError("A pattern needs at least one supporting observation and episode")
        write_fact = self.fact_write_op(
            fact_id=pattern_id,
            text=text,
            slot=slot,
            valid_from=recorded_at,
            recorded_at=recorded_at,
            episode_id=episodes[0],
            about_keys=(),
            vec=vec,
            supersedes_slot=None,
            origin=sorted(OBSERVATION_ORIGINS)[0],
            run_id=run_id,
        )
        update = self.pattern_update_op(
            pattern_id=pattern_id, support=support, observations=observations, episodes=episodes, kind=PATTERN_KIND
        )

        def _op(conn: Any) -> None:
            write_fact(conn)
            update(conn)

        return _op

    @staticmethod
    def pattern_update_op(
        *,
        pattern_id: str,
        support: int,
        observations: Sequence[str] = (),
        episodes: Sequence[str] = (),
        kind: str | None = None,
    ) -> Callable[[Any], None]:
        """Return the function that sets a pattern's ``support`` and adds ``DERIVED_FROM`` links in place.

        The kind is set once, at creation (``kind`` given, on a fact with no kind), and never rewritten, so
        repetition cannot change what a pattern is. Raising ``support`` is not a new version and does not
        advance the store revision.
        """

        def _op(conn: Any) -> None:
            if kind is not None:
                conn.execute(
                    "MATCH (f:Fact {id: $id}) WHERE f.kind IS NULL SET f.kind = $kind",
                    {"id": pattern_id, "kind": kind},
                )
            conn.execute(
                "MATCH (f:Fact {id: $id}) WHERE f.kind = $pattern SET f.support = $support",
                {"id": pattern_id, "support": int(support), "pattern": PATTERN_KIND},
            )
            for source in dict.fromkeys(observations):
                conn.execute(
                    "MATCH (p:Fact {id: $id}), (o:Observation {id: $source}) MERGE (p)-[:DERIVED_FROM]->(o)",
                    {"id": pattern_id, "source": source},
                )
            for source in dict.fromkeys(episodes):
                conn.execute(
                    "MATCH (p:Fact {id: $id}), (e:Episode {id: $source}) MERGE (p)-[:DERIVED_FROM]->(e)",
                    {"id": pattern_id, "source": source},
                )

        return _op

    @staticmethod
    def pattern_close_op(*, pattern_id: str, closed_at: str, retired_by: str | None = None) -> Callable[[Any], int]:
        """Return the function that closes one open pattern without deleting it or its links (ADR-0014).

        ``retired_by`` is the id of the explicit statement that retired it; a pattern closed for lost support has none.
        """

        def _op(conn: Any) -> int:
            if not list(
                conn.execute(
                    "MATCH (f:Fact {id: $id}) WHERE f.closedAt IS NULL AND f.kind = $kind RETURN f.id AS id",
                    {"id": pattern_id, "kind": PATTERN_KIND},
                )
            ):
                return 0
            revision = bump_revision(conn)
            conn.execute(
                "MATCH (f:Fact {id: $id}) "
                "SET f.validTo = $at, f.closedAt = $at, f.revision = $revision",
                {"id": pattern_id, "at": closed_at, "revision": revision},
            )
            if retired_by is not None:
                conn.execute("MATCH (f:Fact {id: $id}) SET f.retiredBy = $by", {"id": pattern_id, "by": retired_by})
            return 1

        return _op

    def retract_slot(self, *, slot: str, valid_to: str, closed_at: str) -> int:
        """Close the active fact in ``slot`` without deleting it; return count closed."""

        def _op(conn: Any) -> int:
            if not list(conn.execute("MATCH (f:Fact {slot: $slot}) WHERE f.closedAt IS NULL RETURN f.id AS id", {"slot": slot})):
                return 0
            revision = bump_revision(conn)
            rows = list(
                conn.execute(
                    "MATCH (f:Fact {slot: $slot}) "
                    "WHERE f.closedAt IS NULL "
                    "SET f.validTo = $valid_to, f.closedAt = $closed_at, f.revision = $revision "
                    "RETURN count(f) AS retracted",
                    {"slot": slot, "valid_to": valid_to, "closed_at": closed_at, "revision": revision},
                )
            )
            conn.execute(
                "MATCH (f:Fact {slot: $slot}) WHERE f.closedAt = $closed_at AND f.kind = $kind SET f.closedByUser = true",
                {"slot": slot, "closed_at": closed_at, "kind": PATTERN_KIND},
            )
            return int(rows[0]["retracted"]) if rows else 0

        return self.submit(_op)

    def close_fact(self, *, fact_id: str, valid_to: str, closed_at: str) -> int:
        """Close one open fact by id without deleting it; return count closed (0 or 1)."""

        def _op(conn: Any) -> int:
            if not list(conn.execute("MATCH (f:Fact {id: $id}) WHERE f.closedAt IS NULL RETURN f.id AS id", {"id": fact_id})):
                return 0
            revision = bump_revision(conn)
            rows = list(
                conn.execute(
                    "MATCH (f:Fact {id: $id}) WHERE f.closedAt IS NULL "
                    "SET f.validTo = $valid_to, f.closedAt = $closed_at, f.revision = $revision "
                    "RETURN count(f) AS closed",
                    {"id": fact_id, "valid_to": valid_to, "closed_at": closed_at, "revision": revision},
                )
            )
            conn.execute(
                "MATCH (f:Fact {id: $id}) WHERE f.closedAt = $closed_at AND f.kind = $kind SET f.closedByUser = true",
                {"id": fact_id, "closed_at": closed_at, "kind": PATTERN_KIND},
            )
            return int(rows[0]["closed"]) if rows else 0

        return self.submit(_op)

    def close_facts(self, fact_ids: Sequence[str], *, valid_to: str, closed_at: str) -> list[str]:
        """Close open facts by id without deleting anything; return the ids closed (ADR-0024).

        One counted write. A closed fact leaves its ``DUPLICATE_OF`` cluster: every such edge to or
        from it is removed, so ``seen=N`` of the cluster stays right. Facts already closed are skipped.
        """
        ids = sorted(set(fact_ids))
        if not ids:
            return []

        def _op(conn: Any) -> list[str]:
            open_ids = [
                r["id"]
                for r in conn.execute(
                    "MATCH (f:Fact) WHERE f.id IN $ids AND f.closedAt IS NULL RETURN f.id AS id", {"ids": ids}
                )
            ]
            if not open_ids:
                return []
            revision = bump_revision(conn)
            conn.execute(
                "MATCH (f:Fact) WHERE f.id IN $ids AND f.closedAt IS NULL "
                "SET f.validTo = $valid_to, f.closedAt = $closed_at, f.revision = $revision",
                {"ids": open_ids, "valid_to": valid_to, "closed_at": closed_at, "revision": revision},
            )
            conn.execute("MATCH (s:Fact)-[r:DUPLICATE_OF]->(:Fact) WHERE s.id IN $ids DELETE r", {"ids": open_ids})
            conn.execute("MATCH (:Fact)-[r:DUPLICATE_OF]->(t:Fact) WHERE t.id IN $ids DELETE r", {"ids": open_ids})
            return sorted(open_ids)

        return self.submit(_op)

    def meta_get(self, key: str) -> str | None:
        """A text note kept on the store node; not a graph change, so the revision does not move."""
        rows = self.run("MATCH (s:Store {id: $id}) RETURN s[$key] AS value", id=STORE_NODE_ID, key=key)
        return rows[0]["value"] if rows and rows[0]["value"] is not None else None

    def meta_set(self, key: str, value: str) -> None:
        """Set a text note on the store node (creating it at revision 0); the revision does not move."""
        self.submit(
            lambda conn: conn.execute(
                "MERGE (s:Store {id: $id}) ON CREATE SET s.revision = 0 SET s[$key] = $value",
                {"id": STORE_NODE_ID, "key": key, "value": value},
            )
        )

    def revision(self) -> int:
        """The store revision: the number of counted writes so far (ADR-0012)."""
        return self.submit(read_revision)

    def record_conflict(self, *, fact_id: str, other_id: str, detected_at: str) -> None:
        """Link two open facts as a possible conflict; both stay open (ADR-0012)."""
        self.submit(conflict_op(fact_id, other_id, detected_at))

    def mark_recalled(self, fact_ids: Sequence[str], at: str) -> None:
        """Stamp ``lastRecalledAt`` on decision facts a session recalled; it orders the context budget (ADR-0013).

        Not a graph change in the sense of ADR-0012: it does not advance the store revision.
        """
        ids = sorted(set(fact_ids))
        if not ids:
            return
        self.submit(
            lambda conn: conn.execute(
                "MATCH (f:Fact) WHERE f.id IN $ids AND f.closedAt IS NULL SET f.lastRecalledAt = $at",
                {"ids": ids, "at": at},
            )
        )

    def open_facts_with_slot_prefix(self, prefix: str) -> list[dict[str, str]]:
        """Return ``{slot, text}`` for open facts whose slot starts with ``prefix``."""
        rows = self.run(
            "MATCH (f:Fact) "
            "WHERE f.closedAt IS NULL AND f.slot STARTS WITH $prefix "
            "RETURN f.slot AS slot, f.text AS text ORDER BY slot",
            prefix=prefix,
        )
        return [{"slot": row["slot"], "text": row["text"]} for row in rows]

    def active_slots(self) -> list[str]:
        """Return distinct slots that currently have an open fact."""
        rows = self.run(
            "MATCH (f:Fact) "
            "WHERE f.closedAt IS NULL AND f.slot IS NOT NULL "
            "RETURN DISTINCT f.slot AS slot "
            "ORDER BY slot"
        )
        return [row["slot"] for row in rows]

    def dedupe_facts(
        self,
        threshold: float = _dedupe.DEFAULT_DEDUPE_THRESHOLD,
        *,
        fact_ids: Sequence[str] | None = None,
        dry_run: bool = False,
        top_n: int = _dedupe.DEFAULT_TOP_N,
        detected_at: str | None = None,
    ) -> list[dict[str, Any]]:
        """Flag near-duplicate open facts with ``DUPLICATE_OF`` edges (ADR-0008).

        With ``fact_ids`` the pass covers those facts, their neighbours and the
        clusters they touch (the on-write path); otherwise every open fact. Returns
        the changes made, or only proposed when ``dry_run``. Idempotent. Writes run
        in small batches through the single writer queue.
        """
        threshold = _dedupe.validate_threshold(threshold)
        ids = None if fact_ids is None else list(fact_ids)
        changes = self.submit(
            lambda conn: _dedupe.plan_links(conn, threshold, fact_ids=ids, top_n=top_n),
            timeout=max(self._call_timeout, 600.0),
        )
        if dry_run or not changes:
            return changes
        stamp = detected_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for i in range(0, len(changes), _dedupe.WRITE_BATCH):
            batch = changes[i : i + _dedupe.WRITE_BATCH]
            self.submit(lambda conn, b=batch: _dedupe.apply_changes(conn, b, stamp))
        return changes

    def vector_recall(
        self,
        query_vector: Sequence[float],
        *,
        k: int = 8,
        captured_share: float = DEFAULT_CAPTURED_SHARE,
        dedupe: bool = False,
        observation_share: float = DEFAULT_OBSERVATION_SHARE,
        pattern_share: float = DEFAULT_PATTERN_SHARE,
        scope: str | None = None,
    ) -> list[dict[str, Any]]:
        """Run pre-filtered vector recall over open facts (``closedAt IS NULL``).

        ``scope`` is the session's project (ADR-0013): a decision in ``dream/<scope>/...`` is
        returned only for its own scope, and a session with no scope gets no decision. Facts
        outside ``dream/`` are unscoped and unaffected, so a store without decisions recalls as before.

        Deliberate facts (``memory_write``, ``remember``) are always eligible.
        Captured facts (``turn``, ``pre_compress``) fill at most
        ``max(1, floor(k * captured_share))`` of the ``k`` results, or none when
        ``captured_share`` is 0 (ADR-0007). Each hit carries its ``origin``.

        Derived observations (origin ``dream``, ADR-0011) come after the other facts and
        fill at most ``max(1, floor(k * observation_share))`` of the ``k`` results, or
        none when ``observation_share`` is 0, within the room the other facts leave.
        User-speaker observations sort ahead of assistant-speaker ones at any score.
        Each observation hit carries ``kind``, ``speaker`` and ``support``.

        Inferred patterns (``kind`` ``pattern``, ADR-0014) come last and fill at most
        ``max(1, floor(k * pattern_share))`` of the ``k`` results, or none when ``pattern_share`` is 0,
        within the room the other facts leave. A pattern hit carries ``kind`` and ``support``. A pattern
        with a scope is returned only for its own scope; a personal pattern for every session.

        With ``dedupe`` each duplicate cluster yields one hit, the canonical fact,
        carrying ``seen``: the number of distinct episodes that support it (ADR-0008).
        """
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            raise ValueError(f"k must be a positive integer, got {k!r}")
        if (
            isinstance(captured_share, bool)
            or not isinstance(captured_share, (int, float))
            or not 0 <= captured_share <= 1
        ):
            raise ValueError(f"captured_share must be between 0 and 1, got {captured_share!r}")
        if (
            isinstance(observation_share, bool)
            or not isinstance(observation_share, (int, float))
            or not 0 <= observation_share <= 1
        ):
            raise ValueError(f"observation_share must be between 0 and 1, got {observation_share!r}")
        if (
            isinstance(pattern_share, bool)
            or not isinstance(pattern_share, (int, float))
            or not 0 <= pattern_share <= 1
        ):
            raise ValueError(f"pattern_share must be between 0 and 1, got {pattern_share!r}")
        vec = format_vector(query_vector, expected_dim=self._embedding_dim)
        # Over-fetch so deliberate facts are not crowded out of the candidate pool.
        pool = k if captured_share >= 1 and observation_share <= 0 else max(k * RECALL_POOL_FACTOR, RECALL_POOL_MIN)
        rows = self._scoped_candidates(vec, pool, scope)
        if dedupe:
            rows = [r for r in self._collapse_duplicates(rows) if visible_in_scope(r["slot"], scope)]
        captured_cap = 0 if captured_share <= 0 else max(1, int(k * captured_share))
        observation_cap = 0 if observation_share <= 0 else max(1, int(k * observation_share))
        pattern_cap = 0 if pattern_share <= 0 else max(1, int(k * pattern_share))
        hits: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []
        patterns: list[dict[str, Any]] = []
        captured = 0
        for row in rows:
            origin = row["origin"] or origin_for_episode_kind(row["ep_kind"])
            if row["kind"] == PATTERN_KIND:
                patterns.append(self._hit(row, origin, dedupe))
                continue
            if origin in OBSERVATION_ORIGINS and not (row["slot"] or "").startswith(DECISION_SLOT_PREFIX):
                observations.append(self._hit(row, origin, dedupe))
                continue
            if len(hits) >= k:
                continue
            if origin in CAPTURED_ORIGINS:
                if captured >= captured_cap:
                    continue
                captured += 1
            hits.append(self._hit(row, origin, dedupe))
        if observations and len(hits) < k:
            # The user's own words outrank an assistant's reading of them at any score.
            observations.sort(key=lambda h: (h["speaker"] != "user", -h["score"], h["id"]))
            hits.extend(observations[: min(observation_cap, k - len(hits))])
        if patterns and len(hits) < k:
            patterns.sort(key=lambda h: (-h["score"], h["id"]))
            hits.extend(patterns[: min(pattern_cap, k - len(hits))])
        hits = [h for h in self._with_conflict_partners(hits, dedupe) if visible_in_scope(h["slot"], scope)]
        room = k - len(hits)
        if room > 0:
            hits.extend(h for h in self._unconfirmed_slots(query_vector, room) if visible_in_scope(h["slot"], scope))
        return hits

    def _scoped_candidates(self, vec: str, pool: int, scope: str | None) -> list[dict[str, Any]]:
        """Vector candidates visible in ``scope``, at least ``pool`` of them while the index holds that many.

        The vector index pre-filter takes only exact or range predicates, so the scope rule cannot go
        into it. Instead the search limit grows until ``pool`` facts visible in ``scope`` are found or the
        index is exhausted, so facts of other scopes never crowd the session's own out of the pool
        (ADR-0013, ADR-0014). The widening searches fetch only id, slot and score; the heavy columns
        (text, episode, edges) are read once, for the surviving ids. A store without decisions or patterns
        needs one search, as before. The exhaustion check counts index hits, so it does not depend on a
        fact having a FROM edge.
        """
        limit = pool
        while True:
            light = self.run(
                "MATCH (f:Fact) "
                "SEARCH f IN (VECTOR INDEX fact_embedding FOR vector($q, $dim, FLOAT32) "
                "WHERE f.closedAt IS NULL LIMIT $pool) SCORE AS score "
                "RETURN f.id AS id, f.slot AS slot, round(score, 4) AS score "
                "ORDER BY score DESC",
                q=vec,
                dim=self._embedding_dim,
                pool=limit,
            )
            visible = [r for r in light if visible_in_scope(r["slot"], scope)]
            if len(visible) >= pool or len(light) < limit:
                break
            limit *= RECALL_POOL_GROWTH
        if not visible:
            return []
        scores = {r["id"]: r["score"] for r in visible}
        rows = self._recall_rows(list(scores), open_only=False)
        order = {fid: i for i, fid in enumerate(scores)}
        out = [{**r, "score": scores[r["id"]]} for r in rows]
        out.sort(key=lambda r: order[r["id"]])
        return out

    def _recall_rows(self, ids: Sequence[str], *, open_only: bool = True) -> list[dict[str, Any]]:
        """The one recall row query: a fact with its episode, entities, replaced text and open conflicts.

        ``open_only`` keeps facts with ``closedAt IS NULL``. Every row carries ``canon``, the open
        canonical facts it duplicates.
        """
        closed = "AND f.closedAt IS NULL " if open_only else ""
        return self.run(
            "MATCH (f:Fact) WHERE f.id IN $ids " + closed +
            "MATCH (f)-[:FROM]->(ep:Episode) "
            "RETURN f.id AS id, f.text AS text, f.slot AS slot, f.origin AS origin, "
            "f.kind AS kind, f.speaker AS speaker, f.support AS support, "
            "COLLECT { MATCH (f)-[:ABOUT]->(e:Entity) RETURN e.key ORDER BY e.key } AS about, "
            "ep.id AS ep_id, ep.kind AS ep_kind, ep.text AS ep_text, "
            "COLLECT { MATCH (f)-[:SUPERSEDES]->(old:Fact) RETURN old.text } AS replaced, "
            "COLLECT { MATCH (f)-[:CONFLICTS_WITH]-(o:Fact) WHERE o.closedAt IS NULL RETURN o.id ORDER BY o.id } AS conflicts, "
            "COLLECT { MATCH (f)-[:DUPLICATE_OF]->(c:Fact) WHERE c.closedAt IS NULL RETURN c.id } AS canon",
            ids=list(ids),
        )

    def _open_fact_rows(self, ids: Sequence[str]) -> list[dict[str, Any]]:
        return self._recall_rows(sorted(set(ids)))

    def _with_conflict_partners(self, hits: list[dict[str, Any]], dedupe: bool) -> list[dict[str, Any]]:
        """Show both sides of an unresolved conflict (ADR-0012).

        A hit with a ``CONFLICTS_WITH`` partner that recall did not return pulls the partner in, even
        past ``k``, so recall never picks a side. Each such hit lists its partners in ``conflicts``.
        """
        present = {h["id"] for h in hits}
        missing = sorted({pid for h in hits for pid in h.get("conflicts", ()) if pid not in present})
        if not missing:
            return hits
        scores = {pid: h["score"] for h in hits for pid in h.get("conflicts", ())}
        for row in self._open_fact_rows(missing):
            origin = row["origin"] or origin_for_episode_kind(row["ep_kind"])
            hit_row = {**row, "score": scores.get(row["id"], 0.0), "seen": 1}
            hits.append(self._hit(hit_row, origin, dedupe))
        return hits

    def _unconfirmed_slots(self, query_vector: Sequence[float], room: int) -> list[dict[str, Any]]:
        """Slots a rollback left without an open fact, best match first, at most ``room`` (ADR-0012).

        Rollback restores nothing, so recall must not stay silent about such a slot: it prints
        ``No confirmed decision`` for it, ranked by how close its rolled-back fact is to the query.
        """
        rows = self.run(
            "MATCH (f:Fact)-[:PROPOSED_BY]->(r:DreamRun) "
            "WHERE r.rolledBackAt IS NOT NULL AND f.slot IS NOT NULL AND f.closedAt = r.rolledBackAt "
            "AND NOT f.slot STARTS WITH 'pattern/' "
            "RETURN f.slot AS slot, f.embedding AS vec"
        )
        slots = sorted({r["slot"] for r in rows})
        if not slots:
            return []
        open_slots = {
            r["slot"]
            for r in self.run("MATCH (o:Fact) WHERE o.slot IN $slots AND o.closedAt IS NULL RETURN DISTINCT o.slot AS slot", slots=slots)
        }
        query = [float(x) for x in query_vector]
        norm_q = math.sqrt(sum(x * x for x in query)) or 1.0
        best: dict[str, float] = {}
        for r in rows:
            if r["slot"] in open_slots or r["vec"] is None:
                continue
            values = [float(x) for x in getattr(r["vec"], "values", r["vec"])]
            norm_v = math.sqrt(sum(x * x for x in values)) or 1.0
            score = sum(a * b for a, b in zip(query, values)) / (norm_q * norm_v)
            best[r["slot"]] = max(best.get(r["slot"], -1.0), score)
        ranked = sorted(best.items(), key=lambda item: (-item[1], item[0]))[:room]
        return [
            {
                "id": f"unconfirmed:{slot}",
                "text": NO_CONFIRMED_DECISION,
                "slot": slot,
                "origin": None,
                "score": round(score, 4),
                "about": [],
                "learnedFrom": {},
                "replaced": [],
                "unconfirmed": True,
            }
            for slot, score in ranked
        ]

    @staticmethod
    def _hit(row: dict[str, Any], origin: str, dedupe: bool) -> dict[str, Any]:
        hit: dict[str, Any] = {
            "id": row["id"],
            "text": row["text"],
            "slot": row["slot"],
            "origin": origin,
            "score": row["score"],
            "about": row["about"],
            "learnedFrom": {
                "id": row["ep_id"],
                "kind": row["ep_kind"],
                "text": row["ep_text"],
            },
            # A superseded decision must not reach the session; it stays readable through ``relatedb_as_of``.
            "replaced": [] if (row["slot"] or "").startswith(DECISION_SLOT_PREFIX) else row["replaced"],
        }
        if dedupe:
            hit["seen"] = row["seen"]
        if row.get("kind") == PATTERN_KIND:
            hit.update(kind=PATTERN_KIND, support=row.get("support"))
        elif origin in OBSERVATION_ORIGINS:
            hit.update(kind=row.get("kind"), speaker=row.get("speaker"), support=row.get("support"))
        if row.get("conflicts"):
            hit["conflicts"] = list(row["conflicts"])
        return hit

    def _collapse_duplicates(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replace duplicates by their canonical fact and add ``seen`` to every row.

        A canonical missing from the candidate pool is fetched and takes the best
        score of its duplicates. ``seen`` counts distinct episodes across the open
        cluster, so repeating a statement within one episode adds nothing.
        """
        by_id = {r["id"]: r for r in rows}
        wanted: dict[str, float] = {}
        for r in rows:
            for cid in r["canon"]:
                if cid not in by_id:
                    wanted[cid] = max(wanted.get(cid, r["score"]), r["score"])
        if wanted:
            for r in self._recall_rows(sorted(wanted)):
                by_id.setdefault(r["id"], {**r, "score": wanted[r["id"]], "canon": []})
        survivors: dict[str, dict[str, Any]] = {}
        for r in rows:
            target = by_id[r["canon"][0]] if r["canon"] else r
            if target["id"] not in survivors:
                survivors[target["id"]] = {**target, "score": max(target["score"], r["score"])}
            else:
                survivors[target["id"]]["score"] = max(survivors[target["id"]]["score"], r["score"])
        ids = sorted(survivors)
        episodes: dict[str, set[str]] = {i: {survivors[i]["ep_id"]} for i in ids}
        for r in self.run(
            "MATCH (d:Fact)-[:DUPLICATE_OF]->(c:Fact) "
            "WHERE c.id IN $ids AND d.closedAt IS NULL AND c.closedAt IS NULL "
            "MATCH (d)-[:FROM]->(e:Episode) RETURN c.id AS cid, e.id AS eid",
            ids=ids,
        ):
            episodes[r["cid"]].add(r["eid"])
        out = [{**survivors[i], "seen": len(episodes[i])} for i in ids]
        out.sort(key=lambda r: (-r["score"], r["id"]))
        return out

    def close(self, timeout: float | None = None) -> None:
        """Flush pending operations and close the connection on its owning thread."""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._queue.put(_CLOSE_SENTINEL)

        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)

    def __enter__(self) -> RelateStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
