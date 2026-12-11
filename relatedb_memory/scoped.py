"""Scoped decisions, USER.md proposals and the maintained context (ADR-0013).

``run_scoped_pass`` is the Dream Mode pass that ``dream.register(ctx, provider)`` schedules. It
reads the episodes it has not yet processed, calls the model once under a closed schema and
receives ``{"observations": [{"scope", "kind", "topic", "text"}]}``:

- a ``decision`` is written as a fact in the slot ``dream/<scope>/<topic>``, stamped with the
  time of the newest episode of the batch, so the bitemporal supersession of ADR-0001 gives
  "latest wins within a scope" and ``relatedb_as_of`` keeps the earlier one readable. A decision
  with no scope is rejected as ``scope_missing`` and recorded in the ``rejected`` list of the
  run's ``(:DreamRun)``; it is never stored, recalled or proposed. By default the scope the model names
  is trusted. With ``dream_strict_provenance`` on (ADR-0018) a decision is stored only when that scope
  equals the project of its source episodes; any other decision is held back as a review item
  (``relatedb_memory.heldback``), listed in the run's ``heldBack``, and is never stored or recalled;
- a ``preference`` has no scope. It becomes a pending ``(:ProfileProposal)`` for ``USER.md``,
  which only ``approve_proposal`` writes.

The pass honours the route rules of ADR-0010 and ADR-0016 before any call, and it applies each
decision through the store's single writer with the revision checks of ADR-0012.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import unicodedata
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from . import config as _config
from . import llm_compat as _llm_compat
from . import dream as _dream
from . import heldback as _heldback
from . import strict as _strict
from .embedder import Embedder, format_vector
from .store import DECISION_SLOT_PREFIX, RelateStore, decision_slot

_LOG = logging.getLogger(__name__)

SCOPED_RUN_MODE = "scoped"
SCOPED_SCHEMA_NAME = "relatedb_dream_scoped"
SCOPED_KINDS = ("decision", "preference")
SCOPE_MISSING = "scope_missing"
USER_MD_TARGET = "USER.md"
USER_MD_ENTRY_DELIMITER = "§"
_KEYS = frozenset({"scope", "kind", "topic", "text"})

SCOPED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["observations"],
    "properties": {
        "observations": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["scope", "kind", "topic", "text"],
                "properties": {
                    "scope": {"type": ["string", "null"]},
                    "kind": {"type": "string", "enum": list(SCOPED_KINDS)},
                    "topic": {"type": "string"},
                    "text": {"type": "string"},
                },
            },
        }
    },
}

SCOPED_INSTRUCTIONS = (
    "You read a user's captured conversation episodes and note what is worth carrying into later sessions. "
    "Use kind 'decision' for a choice the user made about one project, with the 'scope' of that project (a "
    "short name) and a short 'topic' for what it decides (for example 'database'); a later decision on the "
    "same topic replaces the earlier one. Use kind 'preference' only for a durable personal preference that "
    "holds across projects, with scope null. Never give a project decision the scope null. "
    "Give the 'text' as one plain statement. Answer with JSON of the form {\"observations\": [...]}; an "
    "empty list is fine. You cannot delete or change anything."
)


def normalise_text(text: str) -> str:
    """Unicode NFC, case folding and whitespace collapsing: the equality of ``USER.md`` deduplication."""
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def normalise_topic(topic: str) -> str:
    return " ".join(topic.split()).casefold()


# -- validation ----------------------------------------------------------------


def _reject_reason(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return "observation is not an object"
    extra = set(raw) - _KEYS
    if extra:
        return f"unexpected keys {sorted(extra)}"
    kind = raw.get("kind")
    if kind not in SCOPED_KINDS:
        return f"kind {kind!r} is not allowed; expected one of {list(SCOPED_KINDS)}"
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip():
        return "text is missing"
    scope = raw.get("scope")
    if scope is not None and not isinstance(scope, str):
        return "scope must be a string or null"
    if kind == "preference":
        if scope is not None and scope.strip():
            return "a preference has no scope; a project decision is not a personal preference"
        return None
    if scope is None or not scope.strip():
        return SCOPE_MISSING
    try:
        _config.parse_scope(scope, "scope")
    except ValueError as exc:
        return str(exc)
    topic = raw.get("topic")
    if not isinstance(topic, str) or not normalise_topic(topic):
        return "a decision needs a topic"
    return None


def validate_observations(parsed: Any) -> tuple[list[Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a model answer into ``(all, decisions, preferences, rejected)``.

    Raises ``ValueError`` when the answer is not the closed top-level shape.
    """
    if not isinstance(parsed, Mapping) or set(parsed) != {"observations"} or not isinstance(parsed["observations"], list):
        raise ValueError("model answer is not an object with a single 'observations' list")
    every: list[Any] = []
    decisions: list[dict[str, Any]] = []
    preferences: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for raw in parsed["observations"]:
        every.append(raw if isinstance(raw, dict) else {"value": repr(raw)})
        reason = _reject_reason(raw)
        if reason is not None:
            rejected.append({"reason": reason, "proposal": every[-1]})
        elif raw["kind"] == "decision":
            decisions.append(
                {
                    "scope": _config.parse_scope(raw["scope"], "scope"),
                    "topic": normalise_topic(raw["topic"]),
                    "text": raw["text"].strip(),
                }
            )
        else:
            preferences.append({"text": raw["text"].strip()})
    return every, decisions, preferences, rejected


# -- USER.md -------------------------------------------------------------------


def user_md_path(home: str | os.PathLike[str]) -> Path:
    return Path(home) / "memories" / USER_MD_TARGET


def user_md_entries(home: str | os.PathLike[str]) -> list[str]:
    try:
        content = user_md_path(home).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [entry.strip() for entry in content.split(USER_MD_ENTRY_DELIMITER) if entry.strip()]


class UserMdConflict(RuntimeError):
    """``USER.md`` kept changing under a read-modify-write, so nothing was written."""


try:  # POSIX advisory locks; elsewhere only the compare-and-swap protects the file.
    import fcntl as _fcntl
except ImportError:  # pragma: no cover
    _fcntl = None  # type: ignore[assignment]


@contextmanager
def _user_md_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive advisory lock on ``USER.md.lock``, the sidecar Hermes' memory tool locks too."""
    if _fcntl is None:  # pragma: no cover
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+") as lock:
        _fcntl.flock(lock, _fcntl.LOCK_EX)
        try:
            yield
        finally:
            _fcntl.flock(lock, _fcntl.LOCK_UN)


def _read_user_md(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def append_user_md(home: str | os.PathLike[str], text: str) -> bool:
    """Add ``text`` as a new entry of ``USER.md``; False when an equal entry is already there.

    Equal means equal after ``normalise_text``. Entries are separated as Hermes separates them.
    The read-modify-write runs under an exclusive lock on ``USER.md.lock`` and is a compare-and-swap:
    just before the atomic replace the file is read again, and when it no longer holds what the
    new content was built from (a writer that does not take the lock), the append is redone once on
    the fresh content. If it changed again, ``UserMdConflict`` is raised and nothing is written.
    """
    path = user_md_path(home)
    wanted = normalise_text(text)
    body = text.strip()
    with _user_md_lock(path):
        for _attempt in range(2):
            existing = _read_user_md(path)
            entries = [e.strip() for e in existing.split(USER_MD_ENTRY_DELIMITER) if e.strip()]
            if any(normalise_text(entry) == wanted for entry in entries):
                return False
            content = (
                f"{existing.rstrip()}\n{USER_MD_ENTRY_DELIMITER}\n{body}\n" if existing.strip() else f"{body}\n"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".USER.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(content)
                if _read_user_md(path) != existing:
                    Path(tmp).unlink(missing_ok=True)
                    continue
                if path.exists():
                    os.chmod(tmp, path.stat().st_mode & 0o777)
                os.replace(tmp, path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            return True
    raise UserMdConflict("USER.md changed while it was being updated; nothing was written, try again")


# -- proposals -----------------------------------------------------------------


def list_proposals(store: RelateStore) -> list[dict[str, Any]]:
    """The ``USER.md`` proposals, pending first: ``{"id", "target", "text", "status"}``."""
    rows = store.run(
        "MATCH (p:ProfileProposal) WHERE p.target = $target "
        "RETURN p.id AS id, p.text AS text, p.status AS status, p.createdAt AS created "
        "ORDER BY p.createdAt, p.id",
        target=USER_MD_TARGET,
    )
    ordered = sorted(rows, key=lambda r: (r["status"] != "pending",))
    return [{"id": r["id"], "target": USER_MD_TARGET, "text": r["text"], "status": r["status"]} for r in ordered]


def approve_proposal(provider: Any, proposal_id: str) -> dict[str, Any]:
    """Write an approved proposal to ``USER.md`` and mirror it as an unscoped fact (the only write path).

    Approving an approved proposal changes nothing. Raises ``KeyError`` for an unknown id and
    ``UserMdConflict`` when ``USER.md`` keeps changing; the proposal then stays pending.
    """
    store: RelateStore = provider.store
    rows = store.run(
        "MATCH (p:ProfileProposal {id: $id}) WHERE p.target = $target RETURN p.text AS text, p.status AS status",
        id=proposal_id,
        target=USER_MD_TARGET,
    )
    if not rows:
        raise KeyError(f"no USER.md proposal {proposal_id!r}")
    text, status = rows[0]["text"], rows[0]["status"]
    if status != "pending":
        return {"id": proposal_id, "target": USER_MD_TARGET, "text": text, "status": status}
    append_user_md(provider.config.hermes_home, text)
    # The mirror is how an approved preference reaches ``prefetch`` in every scope (#42).
    provider.on_memory_write("add", "user", text)
    approved_at = _dream._now()
    store.submit(
        lambda conn: conn.execute(
            "MATCH (p:ProfileProposal {id: $id}) SET p.status = 'approved', p.approvedAt = $at",
            {"id": proposal_id, "at": approved_at},
        )
    )
    return {"id": proposal_id, "target": USER_MD_TARGET, "text": text, "status": "approved"}


# -- maintained context --------------------------------------------------------


def maintained_context(store: RelateStore, scope: str | None, budget: int) -> str:
    """The context text for ``scope``: its open decisions and the approved preferences, within ``budget``.

    ``budget`` counts Unicode characters (code points). Over budget, the entries whose newest of
    ``validFrom`` and ``lastRecalledAt`` is oldest are dropped first, so the oldest and least recently
    recalled go; the facts themselves stay in the store.
    """
    entries: list[tuple[str, str, str]] = []  # (recency, text, tiebreak)
    if scope is not None:
        for row in store.run(
            "MATCH (f:Fact) WHERE f.slot STARTS WITH $prefix AND f.closedAt IS NULL "
            "RETURN f.id AS id, f.text AS text, f.validFrom AS valid_from, f.lastRecalledAt AS recalled",
            prefix=f"{DECISION_SLOT_PREFIX}{scope}/",
        ):
            entries.append((max(row["valid_from"] or "", row["recalled"] or ""), row["text"], row["id"]))
    for row in store.run(
        "MATCH (p:ProfileProposal) WHERE p.target = $target AND p.status = 'approved' "
        "RETURN p.id AS id, p.text AS text, p.approvedAt AS approved",
        target=USER_MD_TARGET,
    ):
        entries.append((row["approved"] or "", row["text"], row["id"]))
    entries.sort(key=lambda e: (e[0], e[2]), reverse=True)  # newest first
    kept: list[tuple[str, str, str]] = []
    used = 0
    for entry in entries:
        cost = len(f"- {entry[1]}") + (1 if kept else 0)
        if used + cost <= budget:
            kept.append(entry)
            used += cost
    kept.sort(key=lambda e: (e[0], e[2]))  # read oldest to newest
    return "\n".join(f"- {text}" for _, text, _ in kept)


# -- the pass ------------------------------------------------------------------


def _select_pending(store: RelateStore, limit: int) -> list[dict[str, Any]]:
    """The oldest episodes no completed scoped pass has processed.

    The pass keeps no time checkpoint of its own: an episode counts as consolidated when a completed
    scoped run has a ``PROCESSED`` edge to it. An episode recorded late, with an older time than one
    already consolidated, is therefore still read, and a pass that holds a batch back leaves it pending.
    """
    return store.run(
        "MATCH (ep:Episode) "
        "WHERE NOT EXISTS { MATCH (r:DreamRun)-[:PROCESSED]->(ep) WHERE r.mode = $mode AND r.outcome = 'completed' } "
        "RETURN ep.id AS id, ep.at AS at, ep.text AS text, ep.project AS project "
        "ORDER BY ep.at, ep.id LIMIT $limit",
        mode=SCOPED_RUN_MODE,
        limit=int(limit),
    )


def _stable_id(prefix: str, *parts: str) -> str:
    return prefix + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def _assess_decision(conn: Any, slot: str, text: str, at: str, revision: int) -> tuple[str | None, str | None]:
    """``(rejection reason, id of an equal open fact)`` for one decision, reading the store as it is now."""
    if _dream._slot_changed_since(conn, slot, revision):
        return _dream.STALE_REVISION, None
    open_facts = _dream._rows(
        conn,
        "MATCH (f:Fact) WHERE f.slot = $slot AND f.closedAt IS NULL "
        "RETURN f.id AS id, f.text AS text, f.origin AS origin, f.validFrom AS valid_from",
        slot=slot,
    )
    if any(f["origin"] == "correction" for f in open_facts):
        return _dream.CONTRADICTS_EXPLICIT, None
    if any((f["valid_from"] or "") > at for f in open_facts):
        return "older_than_current", None
    equal = next((f["id"] for f in open_facts if normalise_text(f["text"]) == normalise_text(text)), None)
    return None, equal


def run_scoped_pass(
    ctx: Any, provider: Any, *, timeout: float | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """One scoped Dream Mode pass through ``provider``'s store; never raises for an expected failure.

    With ``dry_run`` the model is called and one ``(:DreamRun)`` with ``dryRun`` true is recorded, but no
    fact, profile proposal or held-back item is written and no episode is marked processed (#122).

    Returns ``{"outcome", "run_id", "applied", "rejected", "message"}`` with outcome ``completed``,
    ``skipped``, ``failed`` or ``refused``.
    """
    config = provider.config
    store: RelateStore = provider.store
    embedder: Embedder = provider.embedder
    _dream._register_auxiliary_task(ctx)
    strict = config.dream_fallback == "refuse"
    if strict:
        _strict.register_hooks(ctx)
    route, refusal = _dream.pass_route(ctx, strict)

    started = _dream._now()
    run_id = f"dr-{uuid.uuid4().hex[:12]}"
    revision = store.revision()
    batch_ids: list[str] = []
    every: list[Any] = []
    rejected: list[dict[str, Any]] = []
    intended: dict[str, Any] = {"slot": _dream.TASK_KEY}
    if route is not None:
        intended.update(provider=route.provider, model=route.model)

    def props_for(outcome: str, **kwargs: Any) -> dict[str, Any]:
        return _dream._run_props(
            run_id=run_id, started=started, mode=SCOPED_RUN_MODE, dry_run=dry_run, outcome=outcome, before=None,
            after=None, episodes=batch_ids, proposals=kwargs.pop("proposals", every),
            applied=kwargs.pop("applied", []), rejected=kwargs.pop("rejected", rejected),
            failures=kwargs.pop("failures", []), extra={**intended, "revision": revision, **kwargs.pop("extra", {})},
        )

    def result(outcome: str, message: str, **extra: Any) -> dict[str, Any]:
        return {"outcome": outcome, "run_id": run_id, "applied": [], "rejected": rejected, "message": message, **extra}

    if refusal is not None:
        reason, message = refusal
        _dream._record_run(
            store, props_for("refused", failures=[message], extra={"error": message, "reason": reason})
        )
        return result("refused", message, **({"reason": reason} if reason else {}))
    assert route is not None
    batch = _select_pending(store, config.dream_batch_size)
    batch_ids = [row["id"] for row in batch]
    if not batch:
        _dream._record_run(store, props_for("skipped"))
        return result("skipped", "No new episodes to process.")

    kwargs: dict[str, Any] = dict(
        instructions=SCOPED_INSTRUCTIONS,
        input=_llm_compat.text_blocks({"id": row["id"], "text": row["text"]} for row in batch),
        json_schema=SCOPED_SCHEMA,
        schema_name=SCOPED_SCHEMA_NAME,
        purpose="relatedb dream scoped decisions",
        task=_dream.TASK_KEY,
    )
    if timeout is not None:
        kwargs["timeout"] = timeout
    answered: dict[str, Any] = {}
    scope: _strict.DreamScope | None = None
    try:
        with _strict.dream_scope(route) if strict else nullcontext(None) as scope:
            answer = _llm_compat.get_llm(ctx).complete_structured(**kwargs)
        provider_name = _dream._text_or(getattr(answer, "provider", None), route.provider)
        model_name = _dream._text_or(getattr(answer, "model", None), route.model)
        answered = {"provider": provider_name, "model": model_name}
        if scope is not None:
            violation = _strict.verify(route, provider_name, model_name, scope.attempts)
            if violation is not None:
                raise _strict.RouteViolation(violation)
        if not _dream.same_route(route.provider, route.model, provider_name, model_name, route.fallback_chain):
            answered.update(fellBack=True, intendedProvider=route.provider, intendedModel=route.model)
        every, decisions, preferences, rejected = validate_observations(getattr(answer, "parsed", None))
        applied, rejected, held_back, held = _publish(
            store, provider, props_for=props_for, batch=batch, revision=revision,
            decisions=decisions, preferences=preferences, rejected=rejected, answered=answered, every=every,
            embedder=embedder, dry_run=dry_run,
        )
    except Exception as exc:  # BaseException (a killed process) must propagate unrecorded
        message = f"{type(exc).__name__}: {exc}"
        reason = _strict.ROUTE_VIOLATED if isinstance(exc, _strict.RouteViolation) else None
        _LOG.warning("relatedb dream scoped pass %s failed: %s", run_id, message)
        try:
            _dream._record_run(
                store, props_for("failed", failures=[message], extra={**answered, "error": message, "reason": reason})
            )
        except Exception:
            _LOG.warning("relatedb dream scoped pass %s: could not record the failure", run_id, exc_info=True)
        return result("failed", message, **({"reason": reason} if reason else {}))
    done = f"Dry run: read {len(batch_ids)} episodes, wrote nothing." if dry_run else f"Processed {len(batch_ids)} episodes."
    if held_back:
        done += " Decisions made stale by a change during the pass leave the batch pending; the next pass re-evaluates them."
    if held:
        done += f" Held back {len(held)} decision(s) for review: their project is not verified."
    return {
        "outcome": "completed", "run_id": run_id, "applied": applied, "rejected": rejected, "held_back": held,
        "message": done, "dry_run": dry_run,
    }


def _publish(
    store: RelateStore,
    provider: Any,
    *,
    props_for: Any,
    batch: Sequence[Mapping[str, Any]],
    revision: int,
    decisions: Sequence[dict[str, Any]],
    preferences: Sequence[dict[str, Any]],
    rejected: list[dict[str, Any]],
    answered: Mapping[str, Any],
    every: Sequence[Any],
    embedder: Embedder,
    dry_run: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, list[dict[str, Any]]]:
    """Write decisions, proposals and the ``DreamRun`` in one transaction.

    With ``dry_run`` only the ``DreamRun`` is written; ``applied`` and ``held_back`` report what would be
    written, with ``result`` ``would_create``, and no episode is marked processed.

    With ``dream_strict_provenance`` on, a decision whose named project differs from the project of the
    episodes read is not written: it becomes a ``(:HeldBack)`` item and is listed in the run's ``heldBack``.
    Returns ``(applied, rejected, stale, held_back)``.

    Every decision is stamped with the time of the newest episode of the batch. A decision refused as
    ``stale_revision`` leaves the whole batch unprocessed, so the next pass reads it again; the
    ids are derived from slot, text and episode, so a re-read adds nothing.
    """
    newest = batch[-1]
    at = newest["at"]
    batch_ids = [row["id"] for row in batch]
    strict_provenance = provider.config.dream_strict_provenance
    episode_projects = [row.get("project") for row in batch]
    to_hold: list[dict[str, Any]] = []
    if strict_provenance:
        trusted: list[dict[str, Any]] = []
        for d in decisions:
            cause = _heldback.classify(d["scope"], episode_projects)
            if cause is None:
                trusted.append(d)
            else:
                to_hold.append({**d, "cause": cause})
        decisions = trusted
    prepared = [
        {
            **d,
            "slot": decision_slot(d["scope"], d["topic"]),
            "id": _stable_id("f-dr-", decision_slot(d["scope"], d["topic"]), normalise_text(d["text"]), newest["id"]),
            "vec": format_vector(embedder.embed_one(d["text"]), expected_dim=embedder.dim),
        }
        for d in decisions
    ]
    in_user_md = {normalise_text(e) for e in user_md_entries(provider.config.hermes_home)}
    applied: list[dict[str, Any]] = []
    final_rejected: list[dict[str, Any]] = []
    held_back: list[bool] = []
    held_items: list[dict[str, Any]] = []
    props: dict[str, Any] = props_for("completed", extra=answered, proposals=list(every))

    def _op(conn: Any) -> None:
        applied.clear()
        final_rejected[:] = rejected
        held_back.clear()
        held_items[:] = _hold_back(conn, to_hold, batch, run_id=props["id"], source=newest, dry_run=dry_run)
        plans: list[tuple[dict[str, Any], str | None]] = []
        for d in prepared:
            reason, equal = _assess_decision(conn, d["slot"], d["text"], at, revision)
            if reason is not None:
                final_rejected.append(
                    {"reason": reason, "proposal": {"scope": d["scope"], "kind": "decision", "topic": d["topic"], "text": d["text"]}}
                )
                if reason == _dream.STALE_REVISION:
                    held_back.append(True)
            else:
                plans.append((d, equal))
        known_proposals = {
            normalise_text(r["text"])
            for r in _dream._rows(
                conn, "MATCH (p:ProfileProposal) WHERE p.target = $t RETURN p.text AS text", t=USER_MD_TARGET
            )
        }
        created: list[str] = []
        written: set[tuple[str, str]] = set()
        for d, equal in plans:
            public = {"scope": d["scope"], "kind": "decision", "topic": d["topic"], "text": d["text"]}
            key = (d["slot"], normalise_text(d["text"]))
            if equal is None:
                # A replay of a decision an earlier read of this batch already wrote, possibly since superseded
                # by a later decision or rolled back: writing it again would close the later one or reopen it.
                # The id carries the newest episode, so a batch that grew since then has new ids; match on
                # slot, text and a source episode that is still in the batch instead.
                equal = next(
                    (
                        r["id"]
                        for r in _dream._rows(
                            conn,
                            "MATCH (f:Fact)-[:FROM]->(ep:Episode) WHERE f.slot = $slot AND f.origin = 'dream' "
                            "AND ep.id IN $eps RETURN f.id AS id, f.text AS text",
                            slot=d["slot"], eps=batch_ids,
                        )
                        if normalise_text(r["text"]) == key[1]
                    ),
                    None,
                )
            if equal is not None or key in written:
                applied.append({**public, "fact_id": equal or d["id"], "result": "unchanged"})
                continue
            if not dry_run:
                store.fact_write_op(
                    fact_id=d["id"], text=d["text"], slot=d["slot"], valid_from=at, recorded_at=at,
                    episode_id=newest["id"], about_keys=(), vec=d["vec"], supersedes_slot=None, origin="dream",
                    run_id=props["id"],
                )(conn)
                created.append(d["id"])
            written.add(key)
            applied.append({**public, "fact_id": d["id"], "result": "would_create" if dry_run else "created"})
        proposal_ids: list[str] = []
        for pref in preferences:
            norm = normalise_text(pref["text"])
            public = {"scope": None, "kind": "preference", "topic": "", "text": pref["text"]}
            if norm in in_user_md or norm in known_proposals:
                applied.append({**public, "result": "unchanged"})
                continue
            proposal_id = _stable_id("up-", norm)
            if dry_run:
                known_proposals.add(norm)
                applied.append({**public, "proposal_id": proposal_id, "result": "would_create"})
                continue
            conn.execute(
                "MERGE (p:ProfileProposal {id: $id}) "
                "ON CREATE SET p.text = $text, p.status = 'pending', p.target = $target, "
                "p.createdAt = $now, p.runId = $run",
                {"id": proposal_id, "text": pref["text"], "target": USER_MD_TARGET, "now": at, "run": props["id"]},
            )
            conn.execute(
                "MATCH (p:ProfileProposal {id: $id}), (ep:Episode {id: $ep}) MERGE (p)-[:FROM]->(ep)",
                {"id": proposal_id, "ep": newest["id"]},
            )
            known_proposals.add(norm)
            proposal_ids.append(proposal_id)
            applied.append({**public, "proposal_id": proposal_id, "result": "created"})
        processed = [] if held_back or dry_run else [row["id"] for row in batch]
        props["applied"] = json.dumps(applied)
        props["rejected"] = json.dumps(final_rejected)
        if strict_provenance:
            props["heldBack"] = json.dumps(held_items)
        props["finishedAt"] = _dream._now()
        _dream._write_run_op(props, processed)(conn)
        for fact_id in created:
            conn.execute(
                "MATCH (f:Fact {id: $fid}), (r:DreamRun {id: $rid}) MERGE (f)-[:PROPOSED_BY]->(r)",
                {"fid": fact_id, "rid": props["id"]},
            )
        for proposal_id in proposal_ids:
            conn.execute(
                "MATCH (p:ProfileProposal {id: $pid}), (r:DreamRun {id: $rid}) MERGE (p)-[:PROPOSED_BY]->(r)",
                {"pid": proposal_id, "rid": props["id"]},
            )

    with store.transaction():
        store.submit(_op)
    return list(applied), list(final_rejected), bool(held_back), list(held_items)


def _hold_back(
    conn: Any, decisions: Sequence[dict[str, Any]], batch: Sequence[Mapping[str, Any]], *, run_id: str,
    source: Mapping[str, Any], dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Create the review items for decisions strict provenance holds back; returns the new ones.

    A proposal is created once: an item for the same slot and text from an episode still in the batch
    (a batch re-read after a stale pass, whatever its newest episode) is not created again.
    """
    batch_ids = [row["id"] for row in batch]
    created: list[dict[str, Any]] = []
    for d in decisions:
        norm = normalise_text(d["text"])
        slot = decision_slot(d["scope"], d["topic"])
        if any(
            r["norm"] == norm
            for r in _dream._rows(
                conn,
                "MATCH (h:HeldBack) WHERE h.slot = $slot AND h.sourceEpisode IN $eps RETURN h.normText AS norm",
                slot=slot, eps=batch_ids,
            )
        ):
            continue
        held_id = _heldback.item_id(d["scope"], d["topic"], norm, source["id"])
        props: dict[str, Any] = {
            "text": d["text"], "normText": norm, "scope": d["scope"], "topic": d["topic"], "slot": slot,
            "reason": _heldback.SCOPE_UNVERIFIED, "cause": d["cause"], "status": _heldback.PENDING,
            "sourceEpisode": source["id"], "at": source["at"], "createdAt": _dream._now(), "runId": run_id,
        }
        if source.get("project") is not None:
            props["sourceProject"] = source["project"]
        if not dry_run:
            conn.execute("MERGE (h:HeldBack {id: $id}) ON CREATE SET h += $props", {"id": held_id, "props": props})
            conn.execute(
                "MATCH (h:HeldBack {id: $id}), (ep:Episode {id: $ep}) MERGE (h)-[:FROM]->(ep)",
                {"id": held_id, "ep": source["id"]},
            )
        created.append(
            {
                "id": held_id, "text": d["text"], "scope": d["scope"], "topic": d["topic"],
                "reason": _heldback.SCOPE_UNVERIFIED, "cause": d["cause"], "source_episode": source["id"],
                "source_project": source.get("project"),
            }
        )
    return created
