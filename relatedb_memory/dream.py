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
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config as _config
from .embedder import Embedder, format_vector, get_embedder
from .store import RelateStore

_LOG = logging.getLogger(__name__)

TASK_KEY = "relatedb_consolidation"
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

    def summary(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "run_id": self.run_id,
            "dry_run": self.dry_run,
            "episodes": self.episodes,
            "proposals": self.proposals,
            "applied": self.applied,
            "rejected": self.rejected,
            "failures": self.failures,
            "message": self.message,
        }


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


def run_dream(
    ctx: Any,
    *,
    mode: str,
    dry_run: bool = False,
    embedder: Embedder | None = None,
    home: str | None = None,
) -> DreamResult:
    """Run the lifecycle once against the profile's store; never raises for an expected failure."""
    config = _config.resolve_config(home or hermes_home())
    embedder = embedder or get_embedder(config.embedding_model)
    _register_auxiliary_task(ctx)  # a manual run may start from a context that never ran register()
    try:
        store = open_store(config, embedder.dim)
    except StoreBusyError as exc:
        return DreamResult("refused", 1, str(exc), dry_run=dry_run, failures=[str(exc)])
    try:
        return _run(store, ctx, config, embedder, mode=mode, dry_run=dry_run)
    finally:
        store.close()


def _run(
    store: RelateStore,
    ctx: Any,
    config: _config.RelateDBConfig,
    embedder: Embedder,
    *,
    mode: str,
    dry_run: bool,
) -> DreamResult:
    started = _now()
    run_id = f"dr-{uuid.uuid4().hex[:12]}"
    before = _read_checkpoint(store.run)
    batch = _select_batch(store.run, before, config.dream_batch_size)
    batch_ids = [row["id"] for row in batch]

    def props_for(outcome: str, **kwargs: Any) -> dict[str, Any]:
        return _run_props(
            run_id=run_id, started=started, mode=mode, dry_run=dry_run, outcome=outcome, before=before,
            episodes=kwargs.pop("episodes", batch_ids), proposals=kwargs.pop("proposals", []),
            applied=kwargs.pop("applied", []), rejected=kwargs.pop("rejected", []),
            failures=kwargs.pop("failures", []), after=kwargs.pop("after", None),
        )

    if not batch:
        _record_run(store, props_for("skipped"))
        return DreamResult("skipped", 0, "No new episodes to process.", run_id, dry_run)

    every: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    try:
        result = ctx.llm.complete_structured(
            instructions=INSTRUCTIONS,
            input=[{"id": row["id"], "text": row["text"]} for row in batch],
            json_schema=PROPOSAL_SCHEMA,
            schema_name=SCHEMA_NAME,
            purpose="relatedb dream consolidation",
            task=TASK_KEY,
        )
        every, valid, rejected = validate_proposals(getattr(result, "parsed", None), batch_ids)
        now = _now()
        facts = [
            {
                **p,
                "id": f"f-dr-{uuid.uuid4().hex[:12]}",
                "vec": format_vector(embedder.embed_one(p["text"]), expected_dim=embedder.dim),
            }
            for p in valid
            if p["kind"] == "fact"
        ]
        profiles = [{**p, "id": f"pp-{uuid.uuid4().hex[:12]}"} for p in valid if p["kind"] == "profile"]
        after = None if dry_run else encode_checkpoint(batch[-1]["at"], batch[-1]["id"])
        props = props_for("completed", proposals=every, rejected=rejected, after=after)
        if dry_run:
            facts, profiles = [], []
        applied = _publish(store, props=props, batch_ids=batch_ids, facts=facts, profiles=profiles, now=now)
    except Exception as exc:  # BaseException (a killed process) must propagate unrecorded
        message = f"{type(exc).__name__}: {exc}"
        _LOG.warning("relatedb dream run %s failed: %s", run_id, message)
        try:
            _record_run(store, props_for("failed", proposals=every, rejected=rejected, failures=[message]))
        except Exception:
            _LOG.warning("relatedb dream run %s: could not record the failure", run_id, exc_info=True)
        return DreamResult("failed", 1, message, run_id, dry_run, len(batch_ids), len(every), 0, len(rejected), [message])

    if config.dedupe and not dry_run:
        created = [a["fact_id"] for a in applied if a["result"] == "created"]
        if created:
            try:
                store.dedupe_facts(config.dedupe_threshold, fact_ids=created)
            except Exception:
                _LOG.warning("relatedb dream: dedupe of new facts failed", exc_info=True)
    done = "Dry run: nothing applied." if dry_run else f"Processed {len(batch_ids)} episodes."
    return DreamResult(
        "completed", 0, done, run_id, dry_run, len(batch_ids), len(every), len(applied), len(rejected), []
    )


# -- inspection ----------------------------------------------------------------


def status(home: str | None = None) -> dict[str, Any]:
    """Read-only view of the last run, pending work and the checkpoint."""
    from .storage import connect_read_only

    empty = {"last_run": None, "pending_episodes": 0, "checkpoint": None, "profile_proposals": 0, "idle_seconds": None}
    config = _config.resolve_config(home or hermes_home())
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
            "r.proposals AS proposals, r.applied AS applied, r.rejected AS rejected, r.failures AS failures "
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
        }
    idle = None
    if newest and newest[0]["at"]:
        idle = max(0.0, (datetime.now(timezone.utc) - _parse_time(newest[0]["at"])).total_seconds())
    return {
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
    """Register the auxiliary task and the idle task when ``dream`` is true; otherwise do nothing."""
    config = _config.resolve_config(hermes_home())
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
