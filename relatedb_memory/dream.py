"""Dream Mode run lifecycle, apply checkpoint and ``(:DreamRun)`` record (ADR-0009).

``register(ctx, *, embedder=None)`` is a general-plugin entry point, independent of
the memory provider. With ``dream`` false it registers nothing. With ``dream`` true it
registers the auxiliary task and one idle task. The idle task and the manual
``dream`` command share ``run_dream``:

1. read the apply checkpoint, 2. select the next batch of episodes after it,
3. call the model once, 4. validate the proposals against a closed schema,
5. publish applied facts, the advanced checkpoint and the ``DreamRun`` in one
store transaction.

Each run opens its own store handle. The store admits one writer, so a second run
against a store that another run holds is refused at once ("store is busy") and
writes nothing.

Model routing (ADR-0010): every call goes through the auxiliary task
``relatedb_consolidation``. Before any call the run reads that route without
sending anything (``relatedb_memory.route``) and refuses, recording a ``refused``
run, when no provider or model is chosen. A configured fallback does not stop a
run; it is shown in the run report and ``--status``, and a run that Hermes answered
through a fallback records the answering provider and model, ``fellBack`` and the
``intendedModel``.

Strict route mode (ADR-0016, ``dream_fallback: refuse``): the run refuses before any
call when the slot has a ``fallback_chain`` or when nothing prevents the implicit
main-model fallback (``relatedb_memory.strict``). The call runs inside a Dream scope
that the fallback guard and the request observer recognise. A result from another
model or base URL is discarded and recorded as ``failed`` with reason
``route_violated``. With ``allow`` none of this runs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config as _config
from . import strict as _strict
from .embedder import Embedder, format_vector, get_embedder
from .route import HOW_TO_SET, RouteUnavailable, SlotRoute, resolve_route
from .store import RelateStore

_LOG = logging.getLogger(__name__)

TASK_KEY = "relatedb_consolidation"  # the same key as ``route.TASK_KEY``
IDLE_TASK_NAME = "relatedb-dream"
SCHEMA_NAME = "relatedb_dream_proposals"
PROPOSAL_KINDS = ("fact", "profile")
_PROPOSAL_KEYS = frozenset({"kind", "text", "slot", "source_episodes"})

#: Closed schema the model must answer with (ADR-0009). Anything else is rejected.
PROPOSAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["proposals"],
    "properties": {
        "proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "text", "source_episodes"],
                "properties": {
                    "kind": {"type": "string", "enum": list(PROPOSAL_KINDS)},
                    "text": {"type": "string"},
                    "slot": {"type": "string"},
                    "source_episodes": {"type": "array", "items": {"type": "string"}},
                },
            },
        }
    },
}

INSTRUCTIONS = (
    "You consolidate a user's captured conversation episodes into durable memory. "
    "Read the episodes and propose at most a few statements worth remembering. "
    "Use kind 'fact' for a stable statement about the user or their world and give it a "
    "short slash-separated 'slot' that names what it is about (for example 'prefs/drink'); "
    "a new fact in a slot replaces the old one. Use kind 'profile' for a change to the "
    "user's profile that a person should review; it is never applied automatically. "
    "Every proposal must cite the ids of the episodes it comes from in 'source_episodes', "
    "using only the ids given. You cannot delete or retract anything. "
    "Answer with JSON of the form {\"proposals\": [...]}; an empty list is fine."
)


class StoreBusyError(RuntimeError):
    """Another run holds the store's single writer."""


@dataclass
class DreamResult:
    """What one run did, for the CLI and the idle task."""

    outcome: str  # completed, skipped, failed, refused
    exit_code: int
    message: str
    run_id: str | None = None
    dry_run: bool = False
    episodes: int = 0
    proposals: int = 0
    applied: int = 0
    rejected: int = 0
    failures: list[str] = field(default_factory=list)
    provider: str | None = None  # the provider that answered, else the intended one
    model: str | None = None
    fell_back: bool = False
    intended_model: str | None = None
    report: list[str] = field(default_factory=list)  # route and fallback lines for the user
    reason: str | None = None  # why a strict run refused or failed, e.g. ``route_violated``

    def summary(self) -> dict[str, Any]:
        summary = {
            "outcome": self.outcome,
            "run_id": self.run_id,
            "dry_run": self.dry_run,
            "episodes": self.episodes,
            "proposals": self.proposals,
            "applied": self.applied,
            "rejected": self.rejected,
            "failures": self.failures,
            "message": self.message,
            "provider": self.provider,
            "model": self.model,
        }
        if self.fell_back:
            summary.update(fell_back=True, intended_model=self.intended_model)
        if self.reason:
            summary["reason"] = self.reason
        return summary


# -- small helpers -------------------------------------------------------------


def hermes_home() -> str:
    return os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def encode_checkpoint(at: str, episode_id: str) -> str:
    return f"{at}#{episode_id}"


def decode_checkpoint(checkpoint: str | None) -> tuple[str, str] | None:
    if not checkpoint:
        return None
    at, _, episode_id = checkpoint.partition("#")
    return at, episode_id


def _decode_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return []
        return decoded if isinstance(decoded, list) else []
    return list(value or [])


Query = Callable[..., list[dict[str, Any]]]


def _read_checkpoint(query: Query) -> str | None:
    rows = query(
        "MATCH (r:DreamRun) "
        "WHERE r.outcome = 'completed' AND r.dryRun = false AND r.checkpointAfter IS NOT NULL "
        "RETURN r.checkpointAfter AS checkpoint ORDER BY r.startedAt DESC, r.finishedAt DESC LIMIT 1"
    )
    return rows[0]["checkpoint"] if rows else None


_AFTER_CHECKPOINT = "WHERE ($at IS NULL OR ep.at > $at OR (ep.at = $at AND ep.id > $id)) "


def _checkpoint_params(checkpoint: str | None) -> dict[str, Any]:
    position = decode_checkpoint(checkpoint)
    return {"at": position[0], "id": position[1]} if position else {"at": None, "id": None}


def _pending_count(query: Query, checkpoint: str | None) -> int:
    rows = query(
        "MATCH (ep:Episode) " + _AFTER_CHECKPOINT + "RETURN count(ep) AS c",
        **_checkpoint_params(checkpoint),
    )
    return int(rows[0]["c"]) if rows else 0


def _select_batch(query: Query, checkpoint: str | None, limit: int) -> list[dict[str, Any]]:
    return query(
        "MATCH (ep:Episode) " + _AFTER_CHECKPOINT +
        "RETURN ep.id AS id, ep.at AS at, ep.text AS text ORDER BY ep.at, ep.id LIMIT $limit",
        limit=int(limit),
        **_checkpoint_params(checkpoint),
    )


# -- proposal validation -------------------------------------------------------


def validate_proposals(
    parsed: Any, batch_ids: Sequence[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a model answer into ``(all, valid, rejected)`` proposals.

    Raises ``ValueError`` when the answer is not the closed top-level shape.
    ``rejected`` entries carry the proposal and the reason.
    """
    if not isinstance(parsed, Mapping) or set(parsed) != {"proposals"} or not isinstance(parsed["proposals"], list):
        raise ValueError("model answer is not an object with a single 'proposals' list")
    allowed = set(batch_ids)
    every: list[dict[str, Any]] = []
    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for raw in parsed["proposals"]:
        every.append(raw if isinstance(raw, dict) else {"value": repr(raw)})
        reason = _reject_reason(raw, allowed)
        if reason is None:
            valid.append(raw)
        else:
            rejected.append({"proposal": every[-1], "reason": reason})
    return every, valid, rejected


def _reject_reason(raw: Any, allowed: set[str]) -> str | None:
    if not isinstance(raw, dict):
        return "proposal is not an object"
    extra = set(raw) - _PROPOSAL_KEYS
    if extra:
        return f"unexpected keys {sorted(extra)}"
    kind = raw.get("kind")
    if kind not in PROPOSAL_KINDS:
        return f"kind {kind!r} is not allowed; expected one of {list(PROPOSAL_KINDS)}"
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip():
        return "text is missing"
    if kind == "fact":
        slot = raw.get("slot")
        if not isinstance(slot, str) or not slot.strip():
            return "a fact needs a slot"
    sources = raw.get("source_episodes")
    if not isinstance(sources, list) or not sources or not all(isinstance(s, str) for s in sources):
        return "source_episodes is missing"
    outside = [s for s in sources if s not in allowed]
    if outside:
        return f"source episodes outside the batch: {outside}"
    return None


# -- persistence ---------------------------------------------------------------


def _run_props(
    *,
    run_id: str,
    started: str,
    mode: str,
    dry_run: bool,
    outcome: str,
    before: str | None,
    after: str | None,
    episodes: Sequence[str],
    proposals: Sequence[Any],
    applied: Sequence[Any],
    rejected: Sequence[Any],
    failures: Sequence[str],
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    props: dict[str, Any] = {
        "id": run_id,
        "startedAt": started,
        "finishedAt": _now(),
        "mode": mode,
        "dryRun": bool(dry_run),
        "outcome": outcome,
        "episodes": json.dumps(list(episodes)),
        "proposals": json.dumps(list(proposals)),
        "applied": json.dumps(list(applied)),
        "rejected": json.dumps(list(rejected)),
        "failures": json.dumps(list(failures)),
    }
    if before is not None:
        props["checkpointBefore"] = before
    if after is not None:
        props["checkpointAfter"] = after
    for key, value in (extra or {}).items():
        if value is not None:
            props[key] = value
    return props


def _write_run_op(props: Mapping[str, Any], episode_ids: Sequence[str]) -> Callable[[Any], None]:
    def _op(conn: Any) -> None:
        conn.execute("MERGE (r:DreamRun {id: $id}) SET r += $props", {"id": props["id"], "props": dict(props)})
        for episode_id in episode_ids:
            conn.execute(
                "MATCH (r:DreamRun {id: $id}), (ep:Episode {id: $ep}) MERGE (r)-[:PROCESSED]->(ep)",
                {"id": props["id"], "ep": episode_id},
            )

    return _op


def _record_run(store: RelateStore, props: Mapping[str, Any]) -> None:
    """Write a run that carries no applied changes (skipped, failed) in its own write."""
    store.submit(_write_run_op(props, []))


def _publish(
    store: RelateStore,
    *,
    props: dict[str, Any],
    batch_ids: Sequence[str],
    facts: Sequence[dict[str, Any]],
    profiles: Sequence[dict[str, Any]],
    now: str,
) -> list[dict[str, Any]]:
    """Publish facts, profile proposals, the checkpoint and the DreamRun in one transaction.

    ``props`` is completed with ``applied`` once each fact is known to be created or
    unchanged, so the record always matches what was written.
    """
    applied: list[dict[str, Any]] = []

    def _op(conn: Any) -> None:
        write_run = _write_run_op(props, batch_ids)
        created: list[str] = []
        for fact in facts:
            existing = list(
                conn.execute(
                    "MATCH (f:Fact) WHERE f.slot = $slot AND f.closedAt IS NULL RETURN f.id AS id, f.text AS text",
                    {"slot": fact["slot"]},
                )
            )
            entry = {
                "kind": "fact",
                "slot": fact["slot"],
                "text": fact["text"],
                "source_episodes": fact["source_episodes"],
            }
            if any(row["text"] == fact["text"] for row in existing):
                applied.append({**entry, "fact_id": existing[0]["id"], "result": "unchanged"})
                continue
            store.fact_write_op(
                fact_id=fact["id"],
                text=fact["text"],
                slot=fact["slot"],
                valid_from=now,
                recorded_at=now,
                episode_id=fact["source_episodes"][0],
                about_keys=(),
                vec=fact["vec"],
                supersedes_slot=None,
                origin=None,
            )(conn)
            for episode_id in fact["source_episodes"][1:]:
                conn.execute(
                    "MATCH (f:Fact {id: $id}), (ep:Episode {id: $ep}) MERGE (f)-[:FROM]->(ep)",
                    {"id": fact["id"], "ep": episode_id},
                )
            created.append(fact["id"])
            applied.append({**entry, "fact_id": fact["id"], "result": "created"})
        for profile in profiles:
            conn.execute(
                "MERGE (p:ProfileProposal {id: $id}) "
                "ON CREATE SET p.text = $text, p.status = 'pending', p.createdAt = $now, p.runId = $run",
                {"id": profile["id"], "text": profile["text"], "now": now, "run": props["id"]},
            )
            for episode_id in profile["source_episodes"]:
                conn.execute(
                    "MATCH (p:ProfileProposal {id: $id}), (ep:Episode {id: $ep}) MERGE (p)-[:FROM]->(ep)",
                    {"id": profile["id"], "ep": episode_id},
                )
        props["applied"] = json.dumps(applied)
        props["finishedAt"] = _now()
        write_run(conn)
        for fact_id in created:
            conn.execute(
                "MATCH (f:Fact {id: $fid}), (r:DreamRun {id: $rid}) MERGE (f)-[:PROPOSED_BY]->(r)",
                {"fid": fact_id, "rid": props["id"]},
            )
        for profile in profiles:
            conn.execute(
                "MATCH (p:ProfileProposal {id: $pid}), (r:DreamRun {id: $rid}) MERGE (p)-[:PROPOSED_BY]->(r)",
                {"pid": profile["id"], "rid": props["id"]},
            )

    with store.transaction():
        store.submit(_op)
    return applied


# -- the run -------------------------------------------------------------------


def open_store(config: _config.RelateDBConfig, embedding_dim: int) -> RelateStore:
    """Open the store for one run; raise ``StoreBusyError`` when another run holds it."""
    try:
        return RelateStore.open(config, embedding_dim=embedding_dim)
    except Exception as exc:
        if "locked" in str(exc).lower():
            raise StoreBusyError("store is busy: another Dream run holds it; try again when it has finished") from exc
        raise


def _store_dim(db_path: Path) -> int | None:
    """The embedding dimension of an existing store, read without loading an embedding model."""
    if not db_path.exists():
        return None
    from .schema import get_vector_index_dim
    from .storage import connect_read_only

    try:
        conn = connect_read_only(db_path)
    except Exception:
        return None  # busy or unreadable: the writable open reports it
    try:
        return get_vector_index_dim(conn)
    finally:
        conn.close()


def _profile_config(home: str | None, db_path: str | os.PathLike[str] | None) -> _config.RelateDBConfig:
    config = _config.resolve_config(home or hermes_home())
    if db_path is not None:
        config = replace(config, db_path=Path(db_path).expanduser().resolve())
    return config


def is_transient(exc: BaseException) -> bool:
    """A timeout, connection error or 5xx: worth another attempt on the same model."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status >= 500
    name = type(exc).__name__.lower()
    return "timeout" in name or "connection" in name


def run_dream(
    ctx: Any,
    *,
    mode: str,
    dry_run: bool = False,
    embedder: Embedder | None = None,
    home: str | None = None,
    db_path: str | os.PathLike[str] | None = None,
    limit: int | None = None,
    timeout: float | None = None,
    retries: int = 0,
) -> DreamResult:
    """Run the lifecycle once against the profile's store; never raises for an expected failure.

    ``db_path`` overrides the profile's store, ``limit`` its ``dream_batch_size``.
    ``timeout`` (seconds) is passed to Hermes, which applies it per attempt; ``retries``
    adds plugin retries of a transient failure on top of the Hermes ones (ADR-0010).
    """
    config = _profile_config(home, db_path)
    if limit is not None:
        config = replace(config, dream_batch_size=int(limit))
    _register_auxiliary_task(ctx)  # a manual run may start from a context that never ran register()
    if config.dream_fallback == "refuse":
        _strict.register_hooks(ctx)  # likewise for the strict route hooks
    try:
        route: SlotRoute | None = resolve_route(ctx, TASK_KEY)
        route_error = None
    except RouteUnavailable as exc:
        route, route_error = None, f"cannot resolve the route of auxiliary task {TASK_KEY!r}: {exc}"
    dim = embedder.dim if embedder is not None else (_store_dim(config.db_path) or get_embedder(config.embedding_model).dim)
    try:
        store = open_store(config, dim)
    except StoreBusyError as exc:
        return DreamResult("refused", 1, str(exc), dry_run=dry_run, failures=[str(exc)])
    try:
        return _run(
            store, ctx, config, embedder, route=route, route_error=route_error, mode=mode, dry_run=dry_run,
            timeout=timeout, retries=max(0, int(retries)),
        )
    finally:
        store.close()


def _call_model(ctx: Any, batch: Sequence[Mapping[str, Any]], *, timeout: float | None, retries: int) -> Any:
    """One logical model call through the consolidation slot, with ``retries`` extra attempts on transient errors."""
    kwargs: dict[str, Any] = dict(
        instructions=INSTRUCTIONS,
        input=[{"id": row["id"], "text": row["text"]} for row in batch],
        json_schema=PROPOSAL_SCHEMA,
        schema_name=SCHEMA_NAME,
        purpose="relatedb dream consolidation",
        task=TASK_KEY,
    )
    if timeout is not None:
        kwargs["timeout"] = timeout
    for attempt in range(retries + 1):
        try:
            return ctx.llm.complete_structured(**kwargs)
        except Exception as exc:
            if attempt >= retries or not is_transient(exc):
                raise
            _LOG.info("relatedb dream: transient model failure, retrying (%d/%d): %s", attempt + 1, retries, exc)
    raise AssertionError("unreachable")


def _run(
    store: RelateStore,
    ctx: Any,
    config: _config.RelateDBConfig,
    embedder: Embedder | None,
    *,
    route: SlotRoute | None,
    route_error: str | None,
    mode: str,
    dry_run: bool,
    timeout: float | None = None,
    retries: int = 0,
) -> DreamResult:
    started = _now()
    run_id = f"dr-{uuid.uuid4().hex[:12]}"
    before = _read_checkpoint(store.run)
    intended = {"slot": TASK_KEY}
    if route is not None:
        intended.update(provider=route.provider, model=route.model)
    report = route.report_lines() if route is not None else []

    def props_for(outcome: str, **kwargs: Any) -> dict[str, Any]:
        return _run_props(
            run_id=run_id, started=started, mode=mode, dry_run=dry_run, outcome=outcome, before=before,
            episodes=kwargs.pop("episodes", batch_ids), proposals=kwargs.pop("proposals", []),
            applied=kwargs.pop("applied", []), rejected=kwargs.pop("rejected", []),
            failures=kwargs.pop("failures", []), after=kwargs.pop("after", None),
            extra={**intended, **kwargs.pop("extra", {})},
        )

    refusal = route_error or (route.refusal() if route is not None else None)
    if refusal is not None:
        batch_ids: list[str] = []
        message = f"Dream Mode refused: {refusal}. {HOW_TO_SET}"
        _record_run(store, props_for("refused", failures=[message], extra={"error": message}))
        return DreamResult(
            "refused", 1, message, run_id, dry_run, failures=[message],
            provider=intended.get("provider"), model=intended.get("model"),
        )
    assert route is not None
    strict = config.dream_fallback == "refuse"
    if strict:
        refused = _strict_refusal(route)
        if refused is not None:
            reason, message = refused
            batch_ids = []
            _record_run(store, props_for("refused", failures=[message], extra={"error": message, "reason": reason}))
            return DreamResult(
                "refused", 1, message, run_id, dry_run, failures=[message],
                provider=route.provider, model=route.model, report=report, reason=reason,
            )

    batch = _select_batch(store.run, before, config.dream_batch_size)
    batch_ids = [row["id"] for row in batch]
    if not batch:
        _record_run(store, props_for("skipped"))
        return DreamResult(
            "skipped", 0, "No new episodes to process.", run_id, dry_run,
            provider=route.provider, model=route.model, report=report,
        )

    every: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    answered: dict[str, Any] = {}
    scope: _strict.DreamScope | None = None
    try:
        with _strict.dream_scope(route) if strict else nullcontext(None) as scope:
            result = _call_model(ctx, batch, timeout=timeout, retries=retries)
        provider = _text_or(getattr(result, "provider", None), route.provider)
        model = _text_or(getattr(result, "model", None), route.model)
        answered = {"provider": provider, "model": model}
        if scope is not None:
            violation = _strict.verify(route, provider, model, scope.attempts)
            if violation is not None:
                if not same_route(route.provider, route.model, provider, model):
                    answered.update(fellBack=True, intendedProvider=route.provider, intendedModel=route.model)
                raise _strict.RouteViolation(violation)
        if not same_route(route.provider, route.model, provider, model, route.fallback_chain):
            answered.update(fellBack=True, intendedProvider=route.provider, intendedModel=route.model)
            report.append(
                f"Warning: the chosen model {route.model} ({route.provider}) failed and Hermes used the fallback "
                f"model {model} from provider {provider}, which received the excerpts."
            )
        every, valid, rejected = validate_proposals(getattr(result, "parsed", None), batch_ids)
        now = _now()
        if any(p["kind"] == "fact" for p in valid) and embedder is None:
            embedder = get_embedder(config.embedding_model)
        facts = [
            {
                **p,
                "id": f"f-dr-{uuid.uuid4().hex[:12]}",
                "vec": format_vector(embedder.embed_one(p["text"]), expected_dim=embedder.dim),
            }
            for p in valid
            if p["kind"] == "fact" and embedder is not None
        ]
        profiles = [{**p, "id": f"pp-{uuid.uuid4().hex[:12]}"} for p in valid if p["kind"] == "profile"]
        after = None if dry_run else encode_checkpoint(batch[-1]["at"], batch[-1]["id"])
        props = props_for("completed", proposals=every, rejected=rejected, after=after, extra=answered)
        if dry_run:
            facts, profiles = [], []
        applied = _publish(store, props=props, batch_ids=batch_ids, facts=facts, profiles=profiles, now=now)
    except Exception as exc:  # BaseException (a killed process) must propagate unrecorded
        message = f"{type(exc).__name__}: {exc}"
        reason = None
        violation = str(exc) if isinstance(exc, _strict.RouteViolation) else None
        if violation is None and scope is not None:  # a failed strict call may still have reached another model
            violation = _strict.verify(route, "", "", scope.attempts)
        if violation is not None:
            reason = _strict.ROUTE_VIOLATED
            message = (
                f"Possible leak: {violation}. Dream Mode is in strict route mode (dream_fallback: refuse), "
                "so the result was discarded and nothing was applied."
            )
            report.append(f"Warning: {message}")
        _LOG.warning("relatedb dream run %s failed: %s", run_id, message)
        try:
            _record_run(
                store,
                props_for(
                    "failed", proposals=every, rejected=rejected, failures=[message],
                    extra={**answered, "error": message, "reason": reason},
                ),
            )
        except Exception:
            _LOG.warning("relatedb dream run %s: could not record the failure", run_id, exc_info=True)
        return DreamResult(
            "failed", 1, message, run_id, dry_run, len(batch_ids), len(every), 0, len(rejected), [message],
            provider=answered.get("provider", route.provider), model=answered.get("model", route.model),
            fell_back=bool(answered.get("fellBack")), intended_model=route.model, report=report, reason=reason,
        )

    if config.dedupe and not dry_run:
        created = [a["fact_id"] for a in applied if a["result"] == "created"]
        if created:
            try:
                store.dedupe_facts(config.dedupe_threshold, fact_ids=created)
            except Exception:
                _LOG.warning("relatedb dream: dedupe of new facts failed", exc_info=True)
    done = "Dry run: nothing applied." if dry_run else f"Processed {len(batch_ids)} episodes."
    fell_back = bool(answered.get("fellBack"))
    if fell_back:
        done += f" Hermes fell back from {route.model} to {answered['model']}."
    return DreamResult(
        "completed", 0, done, run_id, dry_run, len(batch_ids), len(every), len(applied), len(rejected), [],
        provider=answered["provider"], model=answered["model"], fell_back=fell_back,
        intended_model=route.model, report=report,
    )


def _strict_refusal(route: SlotRoute) -> tuple[str, str] | None:
    """Why a strict run must not start on ``route`` (reason, message), or None (ADR-0016)."""
    if route.fallback_chain:
        chain = ", ".join(f"provider {p}, model {m}" for p, m in route.fallback_chain)
        return "fallback_configured", (
            f"Dream Mode refused: dream_fallback is refuse, but auxiliary task {TASK_KEY!r} has a fallback_chain "
            f"({chain}) that would receive the excerpts if the chosen model fails. Remove "
            f"auxiliary.{TASK_KEY}.fallback_chain from the Hermes config.yaml, or set dream_fallback to allow."
        )
    guarantee = _strict.guarantee(route)
    if guarantee.kind == _strict.NONE:
        return "no_guarantee", (
            f"Dream Mode refused: dream_fallback is refuse, but nothing prevents Hermes from falling back from "
            f"auxiliary task {TASK_KEY!r} to the chat model: {guarantee.detail}. Set dream_fallback to allow to run "
            "with fallback, or fix the cause above."
        )
    return None


def _bare_model(model: str) -> str:
    return model.strip().lower().rsplit("/", 1)[-1]


#: A provider's canonical id may add a release date or a tag to the requested model, nothing else.
_CANONICAL_SUFFIX = re.compile(r"^(?:[-@](?:\d{4}-\d{2}-\d{2}|\d{8})|:[a-z0-9._-]+)$")


def same_route(
    intended_provider: str, intended_model: str, provider: str, model: str,
    fallback_chain: Sequence[tuple[str, str]] = (),
) -> bool:
    """Whether the answer came from the chosen route rather than a Hermes fallback.

    Hermes reports the provider of the route it used, but the model as the provider's
    canonical id, which may add a vendor prefix, a release date or a tag
    (``gpt-4o-mini`` answers as ``gpt-4o-mini-2024-07-18``). Such a variant of the
    intended model on the intended provider is not a fallback, unless it is exactly a
    configured fallback entry. Any other name, such as ``gpt-4o-mini`` for ``gpt-4o``,
    is a fallback.
    """
    provider_key = provider.strip().lower()
    if provider_key != intended_provider.strip().lower():
        return False
    want, got = _bare_model(intended_model), _bare_model(model)
    if got == want:
        return True
    if any(p.strip().lower() == provider_key and _bare_model(m) == got for p, m in fallback_chain):
        return False
    return got.startswith(want) and bool(_CANONICAL_SUFFIX.match(got[len(want):]))


def _text_or(value: Any, default: str) -> str:
    text = "" if value is None else str(value).strip()
    return text or default


# -- inspection ----------------------------------------------------------------


def describe_route(ctx: Any = None) -> dict[str, Any]:
    """The Dream Mode route as ``--status`` shows it; reads configuration only, sends nothing."""
    try:
        return resolve_route(ctx, TASK_KEY).describe()
    except RouteUnavailable as exc:
        return {
            "slot": TASK_KEY,
            "chosen": False,
            "message": f"Cannot resolve the route of auxiliary task {TASK_KEY}: {exc}. Dream Mode refuses to run. {HOW_TO_SET}",
        }


def _fallback_status(ctx: Any, config: _config.RelateDBConfig) -> dict[str, Any]:
    """``fallback_mode`` and, in strict mode, how the implicit fallback is prevented (ADR-0016)."""
    view: dict[str, Any] = {"fallback_mode": config.dream_fallback}
    if config.dream_fallback != "refuse":
        return view
    if ctx is not None:
        _strict.register_hooks(ctx)
    try:
        route = resolve_route(ctx, TASK_KEY)
    except RouteUnavailable as exc:
        view.update(guarantee=_strict.NONE, guarantee_detail=f"cannot resolve the route of auxiliary task {TASK_KEY!r}: {exc}")
        return view
    guarantee = _strict.guarantee(route)
    view["guarantee"] = guarantee.kind
    if guarantee.detail:
        view["guarantee_detail"] = guarantee.detail
    if route.fallback_chain:
        view["strict_refusal"] = f"auxiliary task {TASK_KEY!r} has a fallback_chain, so strict runs refuse"
    return view


def status(home: str | None = None, *, ctx: Any = None, db_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Read-only view of the route, the fallback mode, the last run, pending work and the checkpoint."""
    from .storage import connect_read_only

    route = describe_route(ctx)
    config = _profile_config(home, db_path)
    mode = _fallback_status(ctx, config)
    empty = {
        "route": route, **mode, "last_run": None, "pending_episodes": 0, "checkpoint": None,
        "profile_proposals": 0, "idle_seconds": None,
    }
    if not config.db_path.exists():
        return empty
    conn = connect_read_only(config.db_path)

    def query(cypher: str, /, **params: Any) -> list[dict[str, Any]]:
        return list(conn.execute(cypher, params or None))

    try:
        checkpoint = _read_checkpoint(query)
        last = query(
            "MATCH (r:DreamRun) RETURN r.outcome AS outcome, r.dryRun AS dry_run, r.mode AS mode, "
            "r.startedAt AS started_at, r.finishedAt AS finished_at, r.episodes AS episodes, "
            "r.proposals AS proposals, r.applied AS applied, r.rejected AS rejected, r.failures AS failures, "
            "r.provider AS provider, r.model AS model, r.error AS error, r.fellBack AS fell_back, "
            "r.intendedModel AS intended_model, r.reason AS reason "
            "ORDER BY r.startedAt DESC LIMIT 1"
        )
        newest = query("MATCH (ep:Episode) RETURN max(ep.at) AS at")
        profiles = query("MATCH (p:ProfileProposal) WHERE p.status = 'pending' RETURN count(p) AS c")
        pending = _pending_count(query, checkpoint)
    finally:
        conn.close()

    last_run = None
    if last:
        row = last[0]
        last_run = {
            "outcome": row["outcome"],
            "dry_run": bool(row["dry_run"]),
            "mode": row["mode"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            **{key: len(_decode_list(row[key])) for key in ("episodes", "proposals", "applied", "rejected", "failures")},
            "provider": row.get("provider"),
            "model": row.get("model"),
        }
        if row.get("error"):
            last_run["error"] = row["error"]
        if row.get("fell_back"):
            last_run.update(fell_back=True, intended_model=row.get("intended_model"))
        if row.get("reason"):
            last_run["reason"] = row["reason"]
    idle = None
    if newest and newest[0]["at"]:
        idle = max(0.0, (datetime.now(timezone.utc) - _parse_time(newest[0]["at"])).total_seconds())
    return {
        "route": route,
        **mode,
        "last_run": last_run,
        "pending_episodes": pending,
        "checkpoint": checkpoint,
        "profile_proposals": int(profiles[0]["c"]) if profiles else 0,
        "idle_seconds": idle,
    }


# -- plugin entry point --------------------------------------------------------


def _register_auxiliary_task(ctx: Any) -> None:
    """Declare the model slot so ``ctx.llm`` may route the call; harmless to repeat."""
    register_aux = getattr(ctx, "register_auxiliary_task", None)
    if not callable(register_aux):
        return
    try:
        register_aux(
            TASK_KEY,
            display_name="RelateDB Dream Mode",
            description="Consolidates captured episodes into reviewed facts and profile proposals.",
        )
    except Exception:
        _LOG.debug("relatedb: auxiliary task %s already registered", TASK_KEY, exc_info=True)


def register(ctx: Any, *, embedder: Embedder | None = None) -> None:
    """Register the auxiliary task and the idle task when ``dream`` is true.

    With ``dream_fallback: refuse`` the strict route hooks are registered whatever ``dream``
    says, so a manual run from this context has them (ADR-0016). With the defaults
    (``dream`` false, ``dream_fallback`` allow) nothing is registered.
    """
    config = _config.resolve_config(hermes_home())
    if config.dream_fallback == "refuse":
        _strict.register_hooks(ctx)
    if not config.dream:
        return
    _register_auxiliary_task(ctx)

    def _idle(_run: Any) -> str:
        if not _config.resolve_config(hermes_home()).dream:
            return "Dream Mode is off."
        result = run_dream(ctx, mode="scheduled", embedder=embedder)
        return f"{result.outcome}: {result.message}"

    ctx.register_idle_task(
        IDLE_TASK_NAME,
        _idle,
        interval_hours=config.dream_interval_hours,
        min_idle_hours=config.dream_min_idle_hours,
    )
