"""Unit tests for strict provenance hold-back and its review actions (ADR-0018, #92)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from relatedb_memory import config as cfg
from relatedb_memory import dream, heldback, scoped
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider

DIM = 4
PG = "Billing uses PostgreSQL 16"


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setenv("RELATEDB_DREAM_STRICT_PROVENANCE", "1")


@pytest.fixture
def provider(tmp_path):
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM))
    yield p
    p.shutdown()


@pytest.fixture
def ctx():
    sys.path.insert(0, str(Path(__file__).parent / "e2e"))
    from dream_support import FakePluginContext

    fake = FakePluginContext()
    fake.host_config["auxiliary"]["relatedb_consolidation"] = {"provider": "dream-cloud", "model": "dream-small"}
    return fake


def _episode(provider, n, project=None, at=None):
    provider.store.record_episode(
        episode_id=f"ep-{n}", session="s", kind="message", at=at or f"2026-03-0{n}T10:00:00Z", text="chat",
        project=project,
    )


def _run(ctx, provider, *decisions):
    ctx.llm.script(
        {"observations": [{"scope": s, "kind": "decision", "topic": t, "text": x} for s, t, x in decisions]}
    )
    return scoped.run_scoped_pass(ctx, provider)


def _open(provider, slot):
    return [r["t"] for r in provider.store.run(
        "MATCH (f:Fact) WHERE f.slot = $s AND f.closedAt IS NULL RETURN f.text AS t", s=slot)]


def test_setting_is_off_by_default_and_parsed(tmp_path):
    assert cfg.resolve_config(tmp_path, env_get={}.get).dream_strict_provenance is False
    on = cfg.resolve_config(tmp_path, env_get={"RELATEDB_DREAM_STRICT_PROVENANCE": "on"}.get)
    assert on.dream_strict_provenance is True
    with pytest.raises(ValueError, match="dream_strict_provenance"):
        cfg.resolve_config(tmp_path, env_get={"RELATEDB_DREAM_STRICT_PROVENANCE": "maybe"}.get)


def test_setup_offers_the_setting_off_by_default(provider):
    fields = {f["key"]: f for f in provider.get_config_schema()}
    assert fields["dream_strict_provenance"]["default"] is False


def test_off_trusts_the_model_exactly_as_adr_0013(provider, ctx):
    _episode(provider, 1, project="project-b")
    out = _run(ctx, provider, ("project-a", "database", PG))
    assert _open(provider, "dream/project-a/database") == [PG]
    assert out["held_back"] == [] and provider.dream_held_back() == []
    run = provider.store.run("MATCH (r:DreamRun) RETURN r.heldBack AS h")[0]
    assert run["h"] is None


def test_on_stores_a_matching_decision_and_holds_the_rest(strict, provider, ctx):
    _episode(provider, 1, project="project-a")
    out = _run(ctx, provider, ("project-a", "database", PG), ("project-a", "cache", "Use Redis"))
    assert out["held_back"] == [] and len(_open(provider, "dream/project-a/database")) == 1
    _episode(provider, 2, project=None)
    out = _run(ctx, provider, ("project-a", "queue", "Use SQS"))
    (item,) = out["held_back"]
    assert (item["reason"], item["cause"], item["source_project"]) == ("scope_unverified", "no_project", None)
    assert _open(provider, "dream/project-a/queue") == []
    assert provider.store.run("MATCH (f:Fact) WHERE f.text = 'Use SQS' RETURN f.id AS id") == []
    # the pass's run lists it in heldBack, apart from rejected
    run = provider.store.run("MATCH (r:DreamRun) WHERE r.startedAt IS NOT NULL RETURN r.heldBack AS h, r.rejected AS x ORDER BY r.startedAt DESC LIMIT 1")[0]
    assert "Use SQS" in run["h"] and run["x"] == "[]"
    assert provider.dream_context() == "" or "Use SQS" not in provider.dream_context()


def test_mismatch_and_mixed_batch_are_held_back_with_the_mismatch_cause(strict, provider, ctx):
    _episode(provider, 1, project="project-b")
    (item,) = _run(ctx, provider, ("project-a", "database", PG))["held_back"]
    assert item["cause"] == "project_mismatch" and item["source_project"] == "project-b"
    # one batch with two projects: the model cites no episode, so the conflict holds the decision back
    _episode(provider, 2, project="project-a")
    _episode(provider, 3, project=None)
    (mixed,) = _run(ctx, provider, ("project-a", "cache", "Use Redis"))["held_back"]
    assert mixed["cause"] == "project_mismatch" and _open(provider, "dream/project-a/cache") == []


def test_scope_missing_is_rejected_before_the_strict_check_and_preferences_are_unaffected(strict, provider, ctx):
    _episode(provider, 1, project=None)
    ctx.llm.script({"observations": [
        {"scope": None, "kind": "decision", "topic": "db", "text": PG},
        {"scope": None, "kind": "preference", "topic": "s", "text": "Prefers concise answers"},
    ]})
    out = scoped.run_scoped_pass(ctx, provider)
    assert [r["reason"] for r in out["rejected"]] == ["scope_missing"] and out["held_back"] == []
    assert [p["text"] for p in provider.dream_proposals()] == ["Prefers concise answers"]


def test_held_text_is_never_proposed_for_user_md(strict, provider, ctx):
    _episode(provider, 1, project=None)
    _run(ctx, provider, ("project-a", "database", PG))
    assert [p for p in provider.dream_proposals() if p["target"] == "USER.md"] == []
    assert not (Path(provider.config.hermes_home) / "memories" / "USER.md").exists()


def test_rereading_a_stale_batch_that_grew_creates_no_second_item(strict, provider, ctx):
    _episode(provider, 1, project=None)
    _run(ctx, provider, ("project-a", "database", PG))
    (item,) = provider.dream_held_back()
    # the same proposal read again from a batch that still holds its source episode adds nothing
    batch = [{"id": "ep-1", "at": "2026-03-01T10:00:00Z", "project": None}, {"id": "ep-9", "at": "2026-03-09T10:00:00Z", "project": None}]
    created = provider.store.submit(lambda conn: scoped._hold_back(
        conn, [{"scope": "project-a", "topic": "database", "text": PG.lower(), "cause": "no_project"}], batch,
        run_id="dr-x", source=batch[-1]))
    assert created == [] and [i["id"] for i in provider.dream_held_back()] == [item["id"]]


def test_approve_reassign_reject_write_run_history_and_are_not_agent_tools(strict, provider, ctx):
    _episode(provider, 1, project=None)
    _run(ctx, provider, ("project-a", "database", PG))
    (item,) = provider.dream_held_back()
    out = provider.reassign_held_back(item["id"], "project-z")  # any valid scope
    assert out["status"] == "reassigned" and _open(provider, "dream/project-z/database") == [PG]
    assert _open(provider, "dream/project-a/database") == []
    runs = provider.store.run("MATCH (r:DreamRun {mode: 'review'}) RETURN r.action AS a, r.applied AS ap")
    assert runs[0]["a"] == "reassigned" and item["id"] in runs[0]["ap"]
    with pytest.raises(ValueError, match="already reassigned"):
        provider.reject_held_back(item["id"])
    with pytest.raises(KeyError):
        provider.approve_held_back("hb-nope")
    with pytest.raises(ValueError, match="project"):
        _episode(provider, 2)
        _run(ctx, provider, ("project-a", "cache", "Use Redis"))
        provider.reassign_held_back(provider.dream_held_back()[0]["id"], "a/b")
    names = {str(t) for t in provider.get_tool_schemas()}
    assert not any("held_back" in n for n in names)


def test_a_review_run_can_be_rolled_back(strict, provider, ctx):
    _episode(provider, 1, project=None)
    _run(ctx, provider, ("project-a", "database", PG))
    out = provider.approve_held_back(provider.dream_held_back()[0]["id"])
    assert _open(provider, "dream/project-a/database") == [PG]
    result = dream.rollback_run(provider.store, out["run_id"])
    assert len(result["closed"]) == 1 and _open(provider, "dream/project-a/database") == []


def test_confirming_a_newer_item_resolves_the_older_pending_one_as_superseded(strict, provider, ctx):
    _episode(provider, 1, project=None)
    _run(ctx, provider, ("project-a", "database", "Billing uses MySQL"))
    _episode(provider, 2, project=None)
    _run(ctx, provider, ("project-a", "database", PG))
    _episode(provider, 3, project=None)
    _run(ctx, provider, ("project-a", "cache", "Use Redis"))
    items = {i["text"]: i for i in provider.dream_held_back()}
    provider.approve_held_back(items[PG]["id"])
    after = {i["text"]: i["status"] for i in provider.dream_held_back()}
    assert after == {"Billing uses MySQL": "superseded", PG: "approved", "Use Redis": "pending"}
    assert _open(provider, "dream/project-a/database") == [PG]
    with pytest.raises(ValueError, match="already superseded"):
        provider.approve_held_back(items["Billing uses MySQL"]["id"])


def test_approving_an_item_older_than_the_current_decision_does_not_replace_it(strict, provider, ctx):
    _episode(provider, 1, project=None)
    _run(ctx, provider, ("project-a", "database", "Billing uses MySQL"))
    _episode(provider, 2, project="project-a")
    _run(ctx, provider, ("project-a", "database", PG))
    out = provider.approve_held_back(provider.dream_held_back()[0]["id"])
    assert out["status"] == "superseded" and _open(provider, "dream/project-a/database") == [PG]


def test_bulk_approve_takes_one_episode_in_order_and_leaves_others_pending(strict, provider, ctx):
    _episode(provider, 1, project=None)
    _run(ctx, provider, ("project-a", "database", PG), ("project-a", "cache", "Use Redis"), ("project-a", "database", "Billing uses MySQL"))
    _episode(provider, 2, project=None)
    _run(ctx, provider, ("project-b", "queue", "Use SQS"))
    items = provider.dream_held_back()
    first = next(i for i in items if i["text"] == PG)["source_episode"]
    done = provider.approve_held_back_episode(first)
    assert len(done) == 3 and all(d["status"] == "approved" for d in done)
    statuses = {i["text"]: i["status"] for i in provider.dream_held_back()}
    assert statuses["Use SQS"] == "pending"
    assert _open(provider, "dream/project-a/cache") == ["Use Redis"]
    assert len(_open(provider, "dream/project-a/database")) == 1
    assert provider.approve_held_back_episode(first) == []


def test_pending_items_survive_turning_strict_off(strict, provider, ctx, monkeypatch):
    _episode(provider, 1, project=None)
    _run(ctx, provider, ("project-a", "database", PG))
    monkeypatch.setenv("RELATEDB_DREAM_STRICT_PROVENANCE", "0")
    provider.initialize("s2", hermes_home=provider.config.hermes_home, embedder=FakeEmbedder(dim=DIM))
    assert [i["status"] for i in provider.dream_held_back()] == ["pending"]
    assert heldback.classify("a", ["a", "a"]) is None


def test_held_back_items_are_listed_in_dream_proposals_with_the_reason(strict, provider, ctx):
    _episode(provider, 1, project=None)
    ctx.llm.script({"observations": [
        {"scope": "project-a", "kind": "decision", "topic": "database", "text": PG},
        {"scope": None, "kind": "preference", "topic": "s", "text": "Prefers concise answers"},
    ]})
    scoped.run_scoped_pass(ctx, provider)
    listed = provider.dream_proposals()
    assert {p["target"] for p in listed} == {"USER.md", None}
    (held,) = [p for p in listed if p["target"] is None]
    assert held["reason"] == "scope_unverified" and held["decision"] == PG and held["status"] == "pending"
    assert held["type"] == "decision" and held["scope"] == "project-a" and PG not in held["text"]
    assert held["id"] == provider.dream_held_back()[0]["id"]
    provider.reject_held_back(held["id"])
    after = {p["id"]: p["status"] for p in provider.dream_proposals()}
    assert after[held["id"]] == "rejected"
