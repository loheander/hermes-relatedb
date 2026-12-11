"""Held-back project decisions of strict provenance and their review (ADR-0018).

With ``dream_strict_provenance`` on, the scoped pass (``relatedb_memory.scoped``) stores a ``decision``
only when the project the model names equals the project of its source episode. Any other decision is
not stored as a fact: it becomes a ``(:HeldBack)`` review item, so no session recalls it, it is never
proposed for ``USER.md`` and ``dream_context()`` never counts it. A user resolves a pending item with one
of three actions, each a provider call and never an agent tool, so the model cannot release its own
proposals:

- ``approve`` stores the decision in the project the model named;
- ``reassign`` stores it in any valid scope the user chooses;
- ``reject`` discards it.

Approving or reassigning writes the fact in ``dream/<project>/<topic>``, stamped from the source episode as
in ADR-0013, so a later decision in the slot closes the earlier one. Confirming an item also resolves every
older pending item of the same slot as ``superseded``. Every action is recorded as a ``(:DreamRun)`` of mode
``review``, so ``dream --rollback`` reverts the fact it wrote like any other run.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from . import config as _config
from . import dream as _dream
from .embedder import Embedder, format_vector
from .store import RelateStore, decision_slot

REVIEW_RUN_MODE = "review"
SCOPE_UNVERIFIED = "scope_unverified"
#: Why a decision is held back: the episode records no project, or its project (or the batch's) differs.
CAUSE_NO_PROJECT = "no_project"
CAUSE_PROJECT_MISMATCH = "project_mismatch"

PENDING = "pending"
APPROVED = "approved"
REASSIGNED = "reassigned"
REJECTED = "rejected"
SUPERSEDED = "superseded"


def classify(named: str, episode_projects: Sequence[str | None]) -> str | None:
    """``None`` when the decision is trusted, else the cause for holding it back.

    ``episode_projects`` are the projects of every episode the pass read: the model cites no single
    episode, so the decision is trusted only when all of them equal the project the model named.
    """
    projects = set(episode_projects)
    if projects == {named}:
        return None
    if projects == {None}:
        return CAUSE_NO_PROJECT
    return CAUSE_PROJECT_MISMATCH


def item_id(scope: str, topic: str, norm_text: str, episode_id: str) -> str:
    from .scoped import _stable_id

    return _stable_id("hb-", decision_slot(scope, topic), norm_text, episode_id)


def _public(row: Mapping[str, Any]) -> dict[str, Any]:
    out = {
        "id": row["id"], "text": row["text"], "scope": row["scope"], "reason": row["reason"],
        "status": row["status"], "topic": row["topic"], "cause": row["cause"],
        "source_episode": row["episode"], "source_project": row["source_project"],
    }
    if row.get("resolution"):
        out["resolution"] = row["resolution"]
    if row.get("target"):
        out["target_scope"] = row["target"]
    return out


_RETURN = (
    "RETURN h.id AS id, h.text AS text, h.scope AS scope, h.topic AS topic, h.reason AS reason, "
    "h.status AS status, h.cause AS cause, h.sourceEpisode AS episode, h.sourceProject AS source_project, "
    "h.at AS at, h.slot AS slot, h.resolution AS resolution, h.targetScope AS target "
)


def list_held_back(store: RelateStore) -> list[dict[str, Any]]:
    """The review items, pending first then by time: ``{"id", "text", "scope", "reason", "status", ...}``."""
    rows = store.run("MATCH (h:HeldBack) " + _RETURN + "ORDER BY h.at, h.id")
    rows.sort(key=lambda r: r["status"] != PENDING)
    return [_public(r) for r in rows]


def as_proposals(store: RelateStore) -> list[dict[str, Any]]:
    """The review items shaped for ``dream_proposals()``, beside the ``USER.md`` proposals (ADR-0018).

    ``text`` is a label that never repeats the decision, so nothing that reads ``text`` as ``USER.md``
    content can pick a project decision up; the proposed text is in ``decision``.
    """
    out = []
    for item in list_held_back(store):
        where = item["scope"] or "no project named"
        out.append({
            "id": item["id"], "type": "decision", "target": None,
            "text": f"Project decision held back ({item['cause']}): {where}",
            "decision": item["text"], "status": item["status"], "reason": item["reason"],
            "scope": item["scope"], "cause": item["cause"],
            "source_episode": item["source_episode"], "source_project": item["source_project"],
        })
    return out


def _read(conn: Any, held_id: str) -> dict[str, Any]:
    rows = _dream._rows(conn, "MATCH (h:HeldBack {id: $id}) " + _RETURN, id=held_id)
    if not rows:
        raise KeyError(f"no held back decision {held_id!r}")
    return rows[0]


def _record(conn: Any, run_id: str, started: str, action: str, applied: list[dict[str, Any]]) -> None:
    props = _dream._run_props(
        run_id=run_id, started=started, mode=REVIEW_RUN_MODE, dry_run=False, outcome="completed", before=None,
        after=None, episodes=[], proposals=[], applied=applied, rejected=[], failures=[], extra={"action": action},
    )
    _dream._write_run_op(props, [])(conn)


def _resolve_op(
    store: RelateStore, run_id: str, held_id: str, action: str, scope: str | None, vec: str | None
) -> Any:
    """The worker-thread step that resolves one item; returns its public record (never writes a run)."""

    def _op(conn: Any) -> dict[str, Any]:
        from .scoped import _assess_decision, _stable_id

        row = _read(conn, held_id)
        if row["status"] != PENDING:
            raise ValueError(f"held back decision {held_id!r} is already {row['status']}")
        now = _dream._now()
        entry: dict[str, Any] = {"held_back_id": held_id, "action": action, "text": row["text"]}
        status, resolution, fact_id = REJECTED, None, None
        if action != REJECTED:
            target = scope or row["scope"]
            if not target:
                raise ValueError("this decision names no project; reassign it to one")
            slot = decision_slot(target, row["topic"])
            reason, equal = _assess_decision(conn, slot, row["text"], row["at"], store_revision(conn))
            if reason == "older_than_current":
                status, resolution = SUPERSEDED, reason
            elif reason is not None:
                raise ValueError(f"cannot store {held_id!r} in {slot}: {reason}")
            else:
                status = APPROVED if action == APPROVED else REASSIGNED
                if equal is None:
                    fact_id = _stable_id("f-hb-", held_id, target)
                    store.fact_write_op(
                        fact_id=fact_id, text=row["text"], slot=slot, valid_from=row["at"],
                        recorded_at=row["at"], episode_id=row["episode"], about_keys=(), vec=vec,
                        supersedes_slot=None, origin="dream", run_id=run_id,
                    )(conn)
                    entry["written"] = True
                else:
                    fact_id = equal
            entry.update(slot=slot, fact_id=fact_id)
            if status in (APPROVED, REASSIGNED):
                _supersede_older(conn, slot, row, now, run_id)
        conn.execute(
            "MATCH (h:HeldBack {id: $id}) SET h.status = $status, h.resolvedAt = $now, h.resolvedBy = $run"
            + (", h.resolution = $resolution" if resolution else "")
            + (", h.targetScope = $target" if action == REASSIGNED else ""),
            {"id": held_id, "status": status, "now": now, "run": run_id, "resolution": resolution, "target": scope},
        )
        entry["status"] = status
        return entry

    return _op


def store_revision(conn: Any) -> int:
    from .store import read_revision

    return read_revision(conn)


def _supersede_older(conn: Any, slot: str, row: Mapping[str, Any], now: str, run_id: str) -> None:
    """Resolve every older pending item of ``slot`` as superseded (ADR-0018, aging out)."""
    conn.execute(
        "MATCH (h:HeldBack) WHERE h.status = $pending AND h.slot = $slot AND h.id <> $id AND h.at < $at "
        "SET h.status = $superseded, h.resolution = 'superseded_by:' + $id, h.resolvedAt = $now, h.resolvedBy = $run",
        {"pending": PENDING, "slot": slot, "id": row["id"], "at": row["at"], "superseded": SUPERSEDED,
         "now": now, "run": run_id},
    )


def _act(provider: Any, held_ids: Sequence[str], action: str, scope: str | None) -> list[dict[str, Any]]:
    store: RelateStore = provider.store
    if scope is not None:
        scope = _config.parse_scope(scope, "project")
    embedder: Embedder = provider.embedder
    run_id = f"dr-{uuid.uuid4().hex[:12]}"
    started = _dream._now()
    results: list[dict[str, Any]] = []
    vectors: dict[str, str | None] = {}
    if action != REJECTED:
        for row in store.run("MATCH (h:HeldBack) WHERE h.id IN $ids RETURN h.id AS id, h.text AS text", ids=list(held_ids)):
            vectors[row["id"]] = format_vector(embedder.embed_one(row["text"]), expected_dim=embedder.dim)

    def _op(conn: Any) -> None:
        results.clear()
        for held_id in held_ids:
            results.append(_resolve_op(store, run_id, held_id, action, scope, vectors.get(held_id))(conn))
        written = [e["fact_id"] for e in results if e.pop("written", False)]
        _record(conn, run_id, started, action, results)
        for fact_id in written:
            conn.execute(
                "MATCH (f:Fact {id: $fid}), (r:DreamRun {id: $rid}) MERGE (f)-[:PROPOSED_BY]->(r)",
                {"fid": fact_id, "rid": run_id},
            )

    with store.transaction():
        store.submit(_op)
    by_id = {r["id"]: r for r in store.run("MATCH (h:HeldBack) WHERE h.id IN $ids " + _RETURN, ids=list(held_ids))}
    return [{**_public(by_id[i]), "run_id": run_id} for i in held_ids]


def approve(provider: Any, held_id: str) -> dict[str, Any]:
    """Store the decision in the project the model named. Raises ``KeyError`` or ``ValueError``."""
    return _act(provider, [held_id], APPROVED, None)[0]


def reassign(provider: Any, held_id: str, project: str) -> dict[str, Any]:
    """Store the decision in ``project``, any valid scope. Raises ``KeyError`` or ``ValueError``."""
    return _act(provider, [held_id], REASSIGNED, project)[0]


def reject(provider: Any, held_id: str) -> dict[str, Any]:
    """Discard the decision; it is never recalled. Raises ``KeyError`` or ``ValueError``."""
    return _act(provider, [held_id], REJECTED, None)[0]


def approve_episode(provider: Any, episode_id: str) -> list[dict[str, Any]]:
    """Approve every pending item of one source episode in the project the model named, oldest first.

    Only items where the model named a project qualify, and each one is approved as ``approve`` does, in
    the order of the slot rule, so a later item in a slot supersedes an earlier one.
    """
    rows = provider.store.run(
        "MATCH (h:HeldBack) WHERE h.sourceEpisode = $ep AND h.status = $pending AND h.scope IS NOT NULL "
        "RETURN h.id AS id ORDER BY h.at, h.id",
        ep=episode_id, pending=PENDING,
    )
    ids = [r["id"] for r in rows]
    return _act(provider, ids, APPROVED, None) if ids else []
