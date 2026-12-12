"""Filter and prune automatic capture (#132, ADR-0024, amending ADR-0007).

Automatic capture stores what was said, not what was learned. Two things keep it bounded.

Filter at capture (``should_capture``, ``is_repeat``): a trivial turn, a slash command and a turn whose
user text is shorter than ``capture_min_chars`` create neither an episode nor a captured fact; an exact
repeat of an open captured fact of the same session creates an episode but no fact.

Prune (``plan_prune``, ``prune``, ``prune_daily``): a captured fact (origin ``turn`` or
``pre_compress``) is closed, never deleted, when it is older than ``capture_ttl_days``, when Dream has
derived a fact from it (``capture_close_on_promotion``), or when more than ``capture_max_open`` are
open (the oldest go first). Closing sets ``validTo`` and ``closedAt``, so history and ``relatedb_as_of``
keep working (ADR-0001). The planner reads through a ``query`` callable, so a dry run can use a
read-only connection and write nothing.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .schema import CAPTURED_ORIGINS, origin_for_episode_kind

_LOG = logging.getLogger(__name__)

#: A read-only query runner: ``query(cypher, **params)`` returns rows as dicts.
Query = Callable[..., list[dict[str, Any]]]

REASON_AGE = "age"
REASON_PROMOTED = "promoted"
REASON_CAP = "cap"

#: The daily pass at session start runs at most once per this many hours.
PRUNE_INTERVAL_HOURS = 24
META_LAST_PRUNE = "capturePrunedAt"

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_SPACE_RE = re.compile(r"\s+")


def normalise(text: str) -> str:
    """The form in which two captured texts count as equal: case folded, whitespace collapsed."""
    return _SPACE_RE.sub(" ", (text or "").strip()).casefold()


def should_capture(user_text: str, min_chars: int, is_trivial: Callable[[str], bool]) -> bool:
    """Whether a turn is worth an episode and a captured fact (rule 1).

    ``is_trivial`` is the rule recall uses to skip a query; it also covers slash commands. A user text
    shorter than ``min_chars`` (after stripping) is skipped; ``min_chars`` 0 switches that rule off.
    """
    text = (user_text or "").strip()
    if is_trivial(text):
        return False
    return len(text) >= min_chars


def is_repeat(text: str, open_texts: list[str]) -> bool:
    """Whether ``text`` equals, once normalised, one of the open captured texts of the session (rule 2)."""
    key = normalise(text)
    return any(normalise(other) == key for other in open_texts)


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _captured_facts(query: Query) -> list[dict[str, Any]]:
    """Open captured facts, oldest first. A fact without an origin is classified by its episode kind."""
    rows = query(
        "MATCH (f:Fact) WHERE f.closedAt IS NULL AND f.kind IS NULL "
        "OPTIONAL MATCH (f)-[:FROM]->(ep:Episode) "
        "RETURN f.id AS id, f.text AS text, f.slot AS slot, f.recordedAt AS recorded_at, "
        "f.origin AS origin, ep.id AS episode_id, ep.kind AS kind ORDER BY f.recordedAt, f.id"
    )
    return [
        {k: row[k] for k in ("id", "text", "slot", "recorded_at", "episode_id")}
        for row in rows
        if (row["origin"] or origin_for_episode_kind(row["kind"])) in CAPTURED_ORIGINS
    ]


def _promoted(query: Query) -> tuple[set[str], set[str]]:
    """What open Dream-derived facts cite: ``(episode ids, fact ids)``.

    A derived fact (origin ``dream``) cites its episodes through ``FROM`` and ``DERIVED_FROM``, and an
    observation may cite a captured fact through ``DERIVED_FROM``.
    """
    episodes: set[str] = set()
    for edge in ("FROM", "DERIVED_FROM"):
        episodes.update(
            r["id"]
            for r in query(
                f"MATCH (d:Fact)-[:{edge}]->(ep:Episode) WHERE d.origin = 'dream' AND d.closedAt IS NULL "
                "RETURN DISTINCT ep.id AS id"
            )
        )
    facts = {
        r["id"]
        for r in query(
            "MATCH (d:Fact)-[:DERIVED_FROM]->(f:Fact) WHERE d.origin = 'dream' AND d.closedAt IS NULL "
            "RETURN DISTINCT f.id AS id"
        )
    }
    return episodes, facts


def plan_prune(query: Query, config: Any, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """The captured facts to close and why, oldest first. Reads only.

    Each entry is ``{"id", "reason", "recorded_at", "text"}``. A fact that meets several rules gets the
    first of age, promoted, cap. The cap counts the facts left after the other two rules.
    """
    now = now or datetime.now(timezone.utc)
    facts = _captured_facts(query)
    if not facts:
        return []
    cutoff = now - timedelta(days=config.capture_ttl_days) if config.capture_ttl_days > 0 else None
    promo_episodes: set[str] = set()
    promo_facts: set[str] = set()
    if config.capture_close_on_promotion and config.dream:
        promo_episodes, promo_facts = _promoted(query)

    planned: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    for fact in facts:
        recorded = _parse_time(fact["recorded_at"])
        reason: str | None = None
        if cutoff is not None and recorded is not None and recorded < cutoff:
            reason = REASON_AGE
        elif fact["id"] in promo_facts or fact["episode_id"] in promo_episodes:
            reason = REASON_PROMOTED
        if reason is None:
            kept.append(fact)
        else:
            planned.append({**fact, "reason": reason})
    limit = config.capture_max_open
    if limit > 0 and len(kept) > limit:
        planned.extend({**fact, "reason": REASON_CAP} for fact in kept[: len(kept) - limit])
    planned.sort(key=lambda f: (f["recorded_at"] or "", f["id"]))
    return [
        {"id": f["id"], "reason": f["reason"], "recorded_at": f["recorded_at"], "text": f["text"]} for f in planned
    ]


def summarise(plan: list[dict[str, Any]]) -> dict[str, int]:
    """Counts per reason, with zero for a reason that matched nothing."""
    counts = Counter(entry["reason"] for entry in plan)
    return {reason: counts.get(reason, 0) for reason in (REASON_AGE, REASON_PROMOTED, REASON_CAP)}


def prune(store: Any, config: Any, *, now: datetime | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Close the captured facts ``plan_prune`` selects; with ``dry_run`` list them and write nothing.

    Returns ``{"dry_run", "facts": [...], "counts": {...}, "closed": n}``. Closing never deletes. A
    near-duplicate cluster whose canonical was closed is re-linked among its remaining members.
    """
    now = now or datetime.now(timezone.utc)
    plan = plan_prune(store.run, config, now=now)
    result: dict[str, Any] = {"dry_run": dry_run, "facts": plan, "counts": summarise(plan), "closed": 0}
    if dry_run or not plan:
        return result
    stamp = now.strftime(_TIME_FORMAT)
    ids = [entry["id"] for entry in plan]
    orphans = [
        r["id"]
        for r in store.run(
            "MATCH (s:Fact)-[:DUPLICATE_OF]->(t:Fact) WHERE t.id IN $ids AND s.closedAt IS NULL "
            "RETURN DISTINCT s.id AS id",
            ids=ids,
        )
    ]
    closed = store.close_facts(ids, valid_to=stamp, closed_at=stamp)
    result["closed"] = len(closed)
    orphans = sorted(set(orphans) - set(closed))
    if orphans and config.dedupe:
        try:
            store.dedupe_facts(config.dedupe_threshold, fact_ids=orphans)
        except Exception:
            _LOG.warning("relatedb: re-linking duplicates after pruning failed", exc_info=True)
    return result


def prune_daily(store: Any, config: Any, *, now: datetime | None = None) -> dict[str, Any] | None:
    """The cheap pass at session start: prune unless one ran in the last day. Returns None when skipped.

    Needs no Dream Mode. The time of the last run is kept on the store node.
    """
    now = now or datetime.now(timezone.utc)
    last = _parse_time(store.meta_get(META_LAST_PRUNE))
    if last is not None and now - last < timedelta(hours=PRUNE_INTERVAL_HOURS):
        return None
    result = prune(store, config, now=now)
    store.meta_set(META_LAST_PRUNE, now.strftime(_TIME_FORMAT))
    return result
