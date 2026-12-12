"""Unit tests for scoped decisions, USER.md proposals and the context budget (ADR-0013)."""

from __future__ import annotations

import pytest

from relatedb_memory import config as cfg
from relatedb_memory import scoped
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider
from relatedb_memory.store import decision_slot, visible_in_scope

DIM = 4
T0 = "2026-03-01T10:00:00Z"


@pytest.fixture
def provider(tmp_path):
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM))
    yield p
    p.shutdown()


def _decide(provider, scope, topic, text, at=T0, fid=None):
    emb = provider.embedder
    ep = f"ep-{fid or text}"
    provider.store.record_episode(episode_id=ep, session="s", kind="message", at=at, text=text)
    provider.store.record_fact(
        fact_id=fid or f"f-{text}", text=text, slot=decision_slot(scope, topic), valid_from=at, recorded_at=at,
        episode_id=ep, embedding=emb.embed_one(text), origin="dream",
    )


def _resolve(home, env):
    return cfg.resolve_config(home, env_get=env.get)


def test_visible_in_scope_rules():
    assert visible_in_scope("billing/db", None) and visible_in_scope(None, "a")
    assert visible_in_scope("dream/a/db", "a")
    assert not visible_in_scope("dream/a/db", "b") and not visible_in_scope("dream/a/db", None)
    assert not visible_in_scope("dream/ab/db", "a")  # a prefix of the name is not the scope


def test_normalise_text_nfc_casefold_whitespace():
    assert scoped.normalise_text("  Café   Au  Lait ") == scoped.normalise_text("CAFÉ au lait")
    assert scoped.normalise_text("Straße") == scoped.normalise_text("STRASSE")
    assert scoped.normalise_text("a b") != scoped.normalise_text("ab")


def test_validate_observations_rejects_scope_missing_and_scoped_preference():
    parsed = {
        "observations": [
            {"scope": None, "kind": "decision", "topic": "db", "text": "x"},
            {"scope": "  ", "kind": "decision", "topic": "db", "text": "x"},
            {"kind": "decision", "topic": "db", "text": "x"},
            {"scope": "a/b", "kind": "decision", "topic": "db", "text": "x"},
            {"scope": "a", "kind": "decision", "topic": " ", "text": "x"},
            {"scope": "a", "kind": "preference", "topic": "s", "text": "x"},
            {"scope": "a", "kind": "decision", "topic": "db", "text": "x", "extra": 1},
            {"scope": "a", "kind": "decision", "topic": " The  DB ", "text": " use pg "},
            {"scope": None, "kind": "preference", "topic": "s", "text": " concise "},
        ]
    }
    every, decisions, preferences, rejected = scoped.validate_observations(parsed)
    assert len(every) == 9 and len(rejected) == 7
    assert [r["reason"] for r in rejected][:3] == [scoped.SCOPE_MISSING] * 3
    assert decisions == [{"scope": "a", "topic": "the db", "text": "use pg"}]
    assert preferences == [{"text": "concise"}]


def test_validate_observations_rejects_open_shape():
    with pytest.raises(ValueError):
        scoped.validate_observations({"observations": [], "x": 1})


def test_scope_config_and_provider_resolution(tmp_path):
    assert _resolve(tmp_path, {}).project is None
    assert _resolve(tmp_path, {"RELATEDB_PROJECT": " project-a "}).project == "project-a"
    for bad in ("a/b", "a\nb"):
        with pytest.raises(ValueError, match="project"):
            _resolve(tmp_path, {"RELATEDB_PROJECT": bad})
    assert _resolve(tmp_path, {}).dream_context_chars == 2000
    assert _resolve(tmp_path, {"RELATEDB_DREAM_CONTEXT_CHARS": "400"}).dream_context_chars == 400
    with pytest.raises(ValueError, match="dream_context_chars"):
        _resolve(tmp_path, {"RELATEDB_DREAM_CONTEXT_CHARS": "0"})


def test_explicit_project_beats_env_and_workspace_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("RELATEDB_PROJECT", "from-env")
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM), agent_workspace="/work/x")
    assert p.scope == "from-env"
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM), project="explicit")
    assert p.scope == "explicit"
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM), project="bad/scope")
    assert p.scope is None  # an invalid explicit value never falls back to another scope
    p.shutdown()


def test_recall_hides_other_scopes_and_unscoped_sees_no_decision(provider):
    _decide(provider, "a", "db", "Billing uses PostgreSQL 16")
    _decide(provider, "b", "db", "Billing uses MySQL")
    vec = provider.embedder.embed_one("Which database does billing use?")
    texts = lambda scope: {h["text"] for h in provider.store.vector_recall(vec, k=8, scope=scope)}
    assert texts("a") == {"Billing uses PostgreSQL 16"}
    assert texts("b") == {"Billing uses MySQL"}
    assert texts(None) == set()


def _tool_texts(provider, query, k=8):
    import json

    out = json.loads(provider.handle_tool_call("relatedb_recall", {"query": query, "k": k}))
    return {h["text"] for h in out["results"]}


def test_recall_tool_applies_the_session_scope_like_prefetch(tmp_path):
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM), project="a")
    try:
        _decide(p, "a", "db", "Billing uses PostgreSQL 16")
        _decide(p, "b", "db", "Billing uses MySQL")
        query = "Billing uses PostgreSQL 16"
        assert _tool_texts(p, query) == {"Billing uses PostgreSQL 16"}
        prefetched = p.prefetch(query)
        assert "PostgreSQL 16" in prefetched and "MySQL" not in prefetched
    finally:
        p.shutdown()


def test_recall_tool_returns_the_same_hits_as_prefetch_and_stamps_decisions(tmp_path):
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM), project="a")
    try:
        _decide(p, "a", "db", "Billing uses PostgreSQL 16")
        _decide(p, "a", "queue", "Jobs run on Redis streams")
        _decide(p, "b", "db", "Billing uses MySQL")
        query = "Billing uses PostgreSQL 16"
        assert p.store.run("MATCH (f:Fact) WHERE f.lastRecalledAt IS NOT NULL RETURN f.id AS id") == []
        tool_texts = _tool_texts(p, query)
        stamped = {r["id"] for r in p.store.run("MATCH (f:Fact) WHERE f.lastRecalledAt IS NOT NULL RETURN f.id AS id")}
        assert stamped, "the tool stamps the decisions it recalls, as prefetch does"
        prefetched = p.prefetch(query)
        assert tool_texts and all(t in prefetched for t in tool_texts)
        assert "MySQL" not in prefetched and "MySQL" not in tool_texts
    finally:
        p.shutdown()


def test_recall_tool_in_an_unscoped_session_sees_no_decision(provider):
    _decide(provider, "a", "db", "Billing uses PostgreSQL 16")
    assert _tool_texts(provider, "Billing uses PostgreSQL 16") == set()


def test_other_scope_decisions_beyond_the_pool_do_not_crowd_out_the_sessions_own(provider):
    """ADR-0013: the scope filter runs before the pool size cap, not after it."""
    from relatedb_memory.store import RECALL_POOL_FACTOR, RECALL_POOL_MIN

    k = 8
    pool = max(k * RECALL_POOL_FACTOR, RECALL_POOL_MIN)
    query = "Which database does billing use?"
    for i in range(pool + 10):
        _decide(provider, "b", f"db{i}", query, fid=f"other-{i}")  # every one ties the query exactly
    _decide(provider, "a", "db", "Billing uses PostgreSQL 16")
    vec = provider.embedder.embed_one(query)
    assert {h["text"] for h in provider.store.vector_recall(vec, k=k, scope="a")} == {"Billing uses PostgreSQL 16"}
    assert {h["text"] for h in provider.store.vector_recall(vec, k=k, scope="a", dedupe=True)} == {
        "Billing uses PostgreSQL 16"
    }


def _count_searches(provider, monkeypatch):
    """Record the LIMIT of every vector search the store runs."""
    limits = []
    real = provider.store.run

    def spy(query, **params):
        if "VECTOR INDEX" in query:
            limits.append(params["pool"])
        return real(query, **params)

    monkeypatch.setattr(provider.store, "run", spy)
    return limits


def test_widening_runs_several_rounds_for_scope_none_and_stays_bounded(provider, monkeypatch):
    from relatedb_memory.store import RECALL_POOL_FACTOR, RECALL_POOL_GROWTH, RECALL_POOL_MIN

    k = 8
    pool = max(k * RECALL_POOL_FACTOR, RECALL_POOL_MIN)
    query = "Which database does billing use?"
    n = pool * RECALL_POOL_GROWTH**2 + 5
    for i in range(n):
        _decide(provider, "b", f"db{i}", query, fid=f"other-{i}")
    vec = provider.embedder.embed_one(query)
    limits = _count_searches(provider, monkeypatch)
    hits = provider.store.vector_recall(vec, k=k, scope=None)
    assert hits == []  # scope=None sees no decision, so the index is walked to exhaustion
    assert len(limits) >= 3
    assert limits == [pool * RECALL_POOL_GROWTH**i for i in range(len(limits))]
    assert limits[-1] < n * RECALL_POOL_GROWTH  # growth stops once the index is exhausted


def test_exhausted_index_with_fewer_visible_facts_than_the_pool(provider, monkeypatch):
    for i in range(3):
        _decide(provider, "b", f"x{i}", "other scope text", fid=f"o-{i}")
    _decide(provider, "a", "db", "Billing uses PostgreSQL 16")
    vec = provider.embedder.embed_one("Billing uses PostgreSQL 16")
    limits = _count_searches(provider, monkeypatch)
    hits = provider.store.vector_recall(vec, k=8, scope="a")
    assert {h["text"] for h in hits} == {"Billing uses PostgreSQL 16"}
    assert limits == [80]  # k=8 -> pool 80; index smaller than the pool: one search, no widening


def test_common_case_is_one_search_and_heavy_rows_fetched_once(provider, monkeypatch):
    for i in range(5):
        _decide(provider, "a", f"t{i}", f"Billing fact {i}")
    vec = provider.embedder.embed_one("Billing fact 1")
    heavy = []
    real = provider.store.run

    def spy(query, **params):
        if "ep.text" in query:
            heavy.append(len(params["ids"]))
        return real(query, **params)

    monkeypatch.setattr(provider.store, "run", spy)
    limits = _count_searches(provider, monkeypatch)
    hits = provider.store.vector_recall(vec, k=8, scope="a")
    assert len(hits) == 5 and len(limits) == 1
    assert heavy == [5]


def _link_duplicate(provider, dup, canon):
    provider.store.run(f"MATCH (d:Fact {{id:'{dup}'}}), (c:Fact {{id:'{canon}'}}) CREATE (d)-[:DUPLICATE_OF]->(c)")


def test_dedupe_collapses_onto_a_canonical_fact_in_the_same_scope(provider):
    text = "Billing uses PostgreSQL 16"
    _decide(provider, "a", "db", text, fid="dup")
    _decide(provider, "a", "db2", text, fid="canon")
    _link_duplicate(provider, "dup", "canon")
    hits = provider.store.vector_recall(provider.embedder.embed_one(text), k=8, scope="a", dedupe=True)
    assert [(h["id"], h["seen"]) for h in hits] == [("canon", 2)]


def test_dedupe_never_leaks_a_canonical_fact_from_another_scope(provider):
    text = "Billing uses PostgreSQL 16"
    _decide(provider, "a", "db", text, fid="dup")
    _decide(provider, "b", "db", text, fid="canon")  # canonical lives in a scope hidden from "a"
    _link_duplicate(provider, "dup", "canon")
    vec = provider.embedder.embed_one(text)
    assert provider.store.vector_recall(vec, k=8, scope="a", dedupe=True) == []
    assert [h["id"] for h in provider.store.vector_recall(vec, k=8, scope="b", dedupe=True)] == ["canon"]


def test_other_scope_patterns_beyond_the_pool_do_not_crowd_out_own_or_personal_patterns(provider):
    from relatedb_memory.store import PATTERN_KIND, RECALL_POOL_FACTOR, RECALL_POOL_MIN, pattern_slot

    k = 8
    pool = max(k * RECALL_POOL_FACTOR, RECALL_POOL_MIN)
    query = "How does this team migrate?"
    emb = provider.embedder

    def _pattern(fid, slot, text):
        provider.store.record_episode(episode_id=f"ep-{fid}", session="s", kind="message", at=T0, text=text)
        provider.store.record_fact(
            fact_id=fid, text=text, slot=slot, valid_from=T0, recorded_at=T0, episode_id=f"ep-{fid}",
            embedding=emb.embed_one(text), origin="dream",
        )
        provider.store.submit(provider.store.pattern_update_op(pattern_id=fid, support=3, kind=PATTERN_KIND))

    for i in range(pool + 10):
        _pattern(f"other-{i}", pattern_slot("b", f"t{i}"), query)
    _pattern("own", pattern_slot("a", "mig"), "Migrations in a run in two steps")
    _pattern("personal", pattern_slot(None, "style"), "Prefers small steps")
    vec = emb.embed_one(query)
    both = {"Migrations in a run in two steps", "Prefers small steps"}
    texts = {h["text"] for h in provider.store.vector_recall(vec, k=k, scope="a", pattern_share=0.5)}
    assert texts == both
    assert {h["text"] for h in provider.store.vector_recall(vec, k=k, scope="c", pattern_share=0.5)} == {
        "Prefers small steps"
    }


def test_superseded_decision_has_no_replaces_annotation(provider):
    _decide(provider, "a", "db", "Billing uses MySQL", at="2026-03-01T10:00:00Z")
    _decide(provider, "a", "db", "Billing uses PostgreSQL 16", at="2026-03-08T10:00:00Z")
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder, project="a")
    out = provider.prefetch("Which database does billing use?")
    assert "PostgreSQL 16" in out and "MySQL" not in out and "replaces" not in out


def test_append_user_md_entries_and_dedupe(tmp_path):
    assert scoped.append_user_md(tmp_path, "Name: Lo") is True
    assert scoped.append_user_md(tmp_path, "Prefers concise answers") is True
    assert scoped.append_user_md(tmp_path, "  PREFERS   concise answers ") is False
    assert scoped.user_md_entries(tmp_path) == ["Name: Lo", "Prefers concise answers"]


def test_approve_unknown_proposal_raises_and_approve_is_idempotent(provider, tmp_path):
    with pytest.raises(KeyError):
        provider.approve_dream_proposal("nope")
    provider.store.submit(
        lambda conn: conn.execute(
            "MERGE (p:ProfileProposal {id: 'up-1'}) SET p.text = 'Likes tea', p.status = 'pending', "
            "p.target = 'USER.md', p.createdAt = '2026-03-01T10:00:00Z'"
        )
    )
    assert [p["status"] for p in provider.dream_proposals()] == ["pending"]
    provider.approve_dream_proposal("up-1")
    provider.approve_dream_proposal("up-1")
    assert scoped.user_md_entries(tmp_path) == ["Likes tea"]
    assert provider.dream_proposals()[0]["status"] == "approved"


def test_context_budget_drops_least_recent_first_and_counts_code_points(provider):
    provider.initialize(
        "s", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder, project="a"
    )
    _decide(provider, "a", "t1", "old ééé decision", at="2026-03-01T10:00:00Z")
    _decide(provider, "a", "t2", "new decision", at="2026-03-08T10:00:00Z")
    _decide(provider, "b", "t3", "other project decision", at="2026-03-09T10:00:00Z")
    full = scoped.maintained_context(provider.store, "a", 1000)
    assert full == "- old ééé decision\n- new decision"
    assert "other project" not in full
    assert scoped.maintained_context(provider.store, "a", len(full)) == full
    assert scoped.maintained_context(provider.store, "a", len(full) - 1) == "- new decision"
    assert scoped.maintained_context(provider.store, "a", 3) == ""
    assert scoped.maintained_context(provider.store, None, 1000) == ""


# -- the pass ------------------------------------------------------------------


@pytest.fixture
def ctx():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent / "e2e"))
    from dream_support import FakePluginContext

    fake = FakePluginContext()
    fake.host_config["auxiliary"]["relatedb_consolidation"] = {"provider": "dream-cloud", "model": "dream-small"}
    return fake


def _episode(provider, n, at=T0):
    provider.store.record_episode(episode_id=f"ep-{n}", session="s", kind="message", at=at, text="chat")


def test_pass_refuses_without_a_chosen_model_and_calls_nothing(provider, ctx):
    ctx.host_config["auxiliary"].pop("relatedb_consolidation")
    _episode(provider, 1)
    out = scoped.run_scoped_pass(ctx, provider)
    assert out["outcome"] == "refused" and ctx.llm.calls == []
    assert provider.store.run("MATCH (r:DreamRun) RETURN r.outcome AS o") == [{"o": "refused"}]


def test_preference_already_in_user_md_or_proposed_is_not_proposed_again(provider, ctx, tmp_path):
    scoped.append_user_md(tmp_path, "Prefers concise answers")
    for n, text in enumerate(["  prefers CONCISE answers", "Likes tea", "likes   tea"], start=1):
        _episode(provider, n, at=f"2026-03-0{n}T10:00:00Z")
        ctx.llm.script({"observations": [{"scope": None, "kind": "preference", "topic": "s", "text": text}]})
        assert scoped.run_scoped_pass(ctx, provider)["outcome"] == "completed"
    assert [p["text"] for p in provider.dream_proposals()] == ["Likes tea"]


def test_episodes_are_processed_once_and_decision_is_stamped_from_the_episode(provider, ctx):
    _episode(provider, 1, at="2026-03-05T08:00:00Z")
    ctx.llm.script({"observations": [{"scope": "a", "kind": "decision", "topic": "db", "text": "Use PG"}]})
    assert scoped.run_scoped_pass(ctx, provider)["outcome"] == "completed"
    assert scoped.run_scoped_pass(ctx, provider)["outcome"] == "skipped"
    assert len(ctx.llm.calls) == 1
    rows = provider.store.run("MATCH (f:Fact) WHERE f.slot = 'dream/a/db' RETURN f.validFrom AS v, f.recordedAt AS r")
    assert rows == [{"v": "2026-03-05T08:00:00Z", "r": "2026-03-05T08:00:00Z"}]


def test_decision_over_an_explicit_correction_is_rejected(provider, ctx):
    _episode(provider, 1)
    # relatedb_correct rejects the reserved dream/ prefix (#97), so seed the correction through the store.
    provider.store.record_episode(episode_id="ep-corr", session="s", kind="tool_call", at=T0, text="c")
    provider.store.record_fact(
        fact_id="f-corr", text="Billing uses Oracle", slot="dream/a/db", valid_from=T0, recorded_at=T0,
        episode_id="ep-corr", embedding=provider.embedder.embed_one("Billing uses Oracle"), origin="correction",
    )
    _episode(provider, 2, at="2026-03-09T10:00:00Z")
    ctx.llm.script({"observations": [{"scope": "a", "kind": "decision", "topic": "db", "text": "Use PG"}]})
    out = scoped.run_scoped_pass(ctx, provider)
    assert [r["reason"] for r in out["rejected"]] == ["contradicts_explicit_correction"]
    open_texts = provider.store.run("MATCH (f:Fact) WHERE f.slot = 'dream/a/db' AND f.closedAt IS NULL RETURN f.text AS t")
    assert open_texts == [{"t": "Billing uses Oracle"}]


def test_rereading_a_held_back_batch_with_two_decisions_for_one_slot_keeps_the_later_open(provider, ctx):
    _episode(provider, 1, at="2026-03-05T08:00:00Z")
    ctx.llm.script({"observations": [
        {"scope": "a", "kind": "decision", "topic": "db", "text": "Use MySQL"},
        {"scope": "a", "kind": "decision", "topic": "db", "text": "Use PG"},
        {"scope": "a", "kind": "decision", "topic": "cache", "text": "Use Redis"},
    ]})
    real = ctx.llm.complete_structured

    def concurrent_write(**kwargs):
        # a write to the cache slot after the pass read the revision makes that decision stale
        _decide(provider, "a", "cache", "Use Memcached", at="2026-03-04T08:00:00Z", fid="f-concurrent")
        return real(**kwargs)

    ctx.llm.complete_structured = concurrent_write
    first = scoped.run_scoped_pass(ctx, provider)
    assert "stale_revision" in [r["reason"] for r in first["rejected"]]
    ctx.llm.complete_structured = real

    open_db = "MATCH (f:Fact) WHERE f.slot = 'dream/a/db' AND f.closedAt IS NULL RETURN f.text AS t"
    assert provider.store.run(open_db) == [{"t": "Use PG"}]
    for _ in range(3):
        ctx.llm.script({"observations": [
            {"scope": "a", "kind": "decision", "topic": "db", "text": "Use MySQL"},
            {"scope": "a", "kind": "decision", "topic": "db", "text": "Use PG"},
        ]})
        scoped.run_scoped_pass(ctx, provider)
        assert provider.store.run(open_db) == [{"t": "Use PG"}]
        assert provider.store.run("MATCH (f:Fact) WHERE f.slot = 'dream/a/db' RETURN count(f) AS c") == [{"c": 2}]


# -- USER.md read-modify-write (#87) ---------------------------------------------


def _foreign_writer(tmp_path, monkeypatch, *, times):
    """Make Hermes' own writer (no lock) append an entry between our read and our replace."""
    path = scoped.user_md_path(tmp_path)
    real = scoped.tempfile.mkstemp
    calls = {"n": 0}

    def mkstemp(*args, **kwargs):
        if calls["n"] < times:
            calls["n"] += 1
            existing = path.read_text(encoding="utf-8") if path.exists() else ""
            path.write_text(f"{existing.rstrip()}\n§\nHermes entry {calls['n']}\n".lstrip("\n§\n"), encoding="utf-8")
        return real(*args, **kwargs)

    monkeypatch.setattr(scoped.tempfile, "mkstemp", mkstemp)


def test_append_user_md_keeps_a_concurrent_write(tmp_path, monkeypatch):
    scoped.append_user_md(tmp_path, "Name: Lo")
    _foreign_writer(tmp_path, monkeypatch, times=1)
    assert scoped.append_user_md(tmp_path, "Likes tea") is True
    entries = scoped.user_md_entries(tmp_path)
    assert "Hermes entry 1" in entries and "Likes tea" in entries and "Name: Lo" in entries


def test_append_user_md_fails_clearly_after_one_retry(tmp_path, monkeypatch):
    scoped.append_user_md(tmp_path, "Name: Lo")
    _foreign_writer(tmp_path, monkeypatch, times=5)
    with pytest.raises(scoped.UserMdConflict, match="USER.md changed"):
        scoped.append_user_md(tmp_path, "Likes tea")
    entries = scoped.user_md_entries(tmp_path)
    assert "Likes tea" not in entries and "Hermes entry 1" in entries and "Hermes entry 2" in entries


def test_approval_leaves_proposal_pending_when_user_md_keeps_changing(provider, tmp_path, monkeypatch):
    provider.store.submit(
        lambda conn: conn.execute(
            "MERGE (p:ProfileProposal {id: 'up-2'}) SET p.text = 'Likes tea', p.status = 'pending', "
            "p.target = 'USER.md', p.createdAt = '2026-03-01T10:00:00Z'"
        )
    )
    _foreign_writer(tmp_path, monkeypatch, times=5)
    with pytest.raises(scoped.UserMdConflict):
        provider.approve_dream_proposal("up-2")
    assert [p["status"] for p in provider.dream_proposals()] == ["pending"]
    assert "Likes tea" not in scoped.user_md_entries(tmp_path)
    monkeypatch.undo()
    provider.approve_dream_proposal("up-2")
    assert "Likes tea" in scoped.user_md_entries(tmp_path)


def test_concurrent_appends_from_threads_lose_nothing(tmp_path):
    import threading

    texts = [f"Entry {i}" for i in range(12)]
    errors: list[BaseException] = []

    def run(t):
        try:
            scoped.append_user_md(tmp_path, t)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(t,)) for t in texts]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert sorted(scoped.user_md_entries(tmp_path)) == sorted(texts)


def _capture_every_kind(p):
    p.sync_turn("what is my editor please?", "dunno")
    p.flush_sync()
    p.on_memory_write("add", "user", "editor is helix")
    p.handle_tool_call("relatedb_remember", {"text": "editor is helix", "slot": "pref/editor"})
    p.handle_tool_call("relatedb_correct", {"slot": "pref/editor", "text": "editor is vim"})
    p.on_pre_compress([{"role": "user", "content": "compress me because it is long"}])
    p.on_delegation("task", "result", child_session_id="child")


def _episode_projects(p):
    rows = p.store.run("MATCH (ep:Episode) RETURN ep.kind AS kind, ep.project AS project")
    assert {r["kind"] for r in rows} == {"message", "memory_write", "tool_call", "pre_compress", "delegation"}
    return [r["project"] for r in rows]


def test_every_captured_episode_records_the_session_project(tmp_path):
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM), project="project-a")
    try:
        _capture_every_kind(p)
        assert set(_episode_projects(p)) == {"project-a"}
    finally:
        p.shutdown()


def test_project_comes_from_env_and_never_from_agent_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("RELATEDB_PROJECT", "from-env")
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM), agent_workspace="/work/x")
    try:
        _capture_every_kind(p)
        assert set(_episode_projects(p)) == {"from-env"}
    finally:
        p.shutdown()
    monkeypatch.delenv("RELATEDB_PROJECT")
    q = RelateDBMemoryProvider()
    q.initialize("s", hermes_home=str(tmp_path / "other"), embedder=FakeEmbedder(dim=DIM), agent_workspace="/work/x")
    try:
        _capture_every_kind(q)
        assert set(_episode_projects(q)) == {None}
    finally:
        q.shutdown()


def test_unscoped_episode_has_no_project_property_and_legacy_episode_reads_none(tmp_path):
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM))
    try:
        p.store.record_episode(episode_id="ep-legacy", session="s", kind="message", at=T0, text="old")
        p.store.record_episode(episode_id="ep-new", session="s", kind="message", at=T0, text="new", project="a")
        keys = {r["k"] for r in p.store.run("MATCH (ep:Episode {id: 'ep-legacy'}) UNWIND keys(ep) AS k RETURN k")}
        assert keys == {"id", "session", "kind", "at", "text"}
        rows = {r["id"]: r["project"] for r in p.store.run("MATCH (ep:Episode) RETURN ep.id AS id, ep.project AS project")}
        assert rows == {"ep-legacy": None, "ep-new": "a"}
    finally:
        p.shutdown()


_OPEN_DB = "MATCH (f:Fact) WHERE f.slot = 'dream/a/db' AND f.closedAt IS NULL RETURN f.text AS t"
_ALL_DB = "MATCH (f:Fact) WHERE f.slot = 'dream/a/db' RETURN count(f) AS c"


def _held_back_first_read(provider, ctx):
    _episode(provider, 1, at="2026-03-05T08:00:00Z")
    ctx.llm.script({"observations": [
        {"scope": "a", "kind": "decision", "topic": "db", "text": "Use PG"},
        {"scope": "a", "kind": "decision", "topic": "db", "text": "Use MySQL"},
        {"scope": "a", "kind": "decision", "topic": "cache", "text": "Use Redis"},
    ]})
    real = ctx.llm.complete_structured

    def concurrent_write(**kwargs):
        _decide(provider, "a", "cache", "Use Memcached", at="2026-03-04T08:00:00Z", fid="f-concurrent")
        return real(**kwargs)

    ctx.llm.complete_structured = concurrent_write
    first = scoped.run_scoped_pass(ctx, provider)
    ctx.llm.complete_structured = real
    assert "stale_revision" in [r["reason"] for r in first["rejected"]]
    assert provider.store.run(_OPEN_DB) == [{"t": "Use MySQL"}]
    return first


@pytest.mark.parametrize("order", [("Use PG", "Use MySQL"), ("Use MySQL", "Use PG")])
def test_rereading_a_held_back_batch_that_grew_keeps_the_later_decision_open(provider, ctx, order):
    _held_back_first_read(provider, ctx)
    _episode(provider, 2, at="2026-03-06T08:00:00Z")
    for _ in range(3):
        ctx.llm.script({"observations": [
            {"scope": "a", "kind": "decision", "topic": "db", "text": t} for t in order
        ]})
        scoped.run_scoped_pass(ctx, provider)
        assert provider.store.run(_OPEN_DB) == [{"t": "Use MySQL"}]
        assert provider.store.run(_ALL_DB) == [{"c": 2}]


def test_rereading_a_grown_batch_after_a_rollback_leaves_the_rolled_back_fact_closed(provider, ctx):
    from relatedb_memory import dream

    first = _held_back_first_read(provider, ctx)
    dream.rollback_run(provider.store, first["run_id"])
    assert provider.store.run(_OPEN_DB) == []
    _episode(provider, 2, at="2026-03-06T08:00:00Z")
    for _ in range(2):
        ctx.llm.script({"observations": [
            {"scope": "a", "kind": "decision", "topic": "db", "text": "Use PG"},
            {"scope": "a", "kind": "decision", "topic": "db", "text": "Use MySQL"},
        ]})
        scoped.run_scoped_pass(ctx, provider)
        assert provider.store.run(_OPEN_DB) == []
        assert provider.store.run(_ALL_DB) == [{"c": 2}]


# -- scope visibility of the audit tools and reserved slots (#97, ADR-0019) --


def _scoped_session(tmp_path, project):
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM), project=project)
    return p


def _call(p, name, **args):
    import json

    return json.loads(p.handle_tool_call(name, args))


def test_as_of_and_provenance_hide_other_scopes(tmp_path):
    p = _scoped_session(tmp_path, None)
    _decide(p, "a", "db", "use postgres")
    slot = decision_slot("a", "db")
    assert _call(p, "relatedb_as_of", slot=slot, on="2030-01-01T00:00:00Z")["timeline"] == []
    assert _call(p, "relatedb_provenance", slot=slot)["lineage"] == []
    assert _call(p, "relatedb_provenance", fact_id="f-use postgres")["lineage"] == []
    p.shutdown()
    for project, expected in (("a", 1), ("b", 0)):
        q = _scoped_session(tmp_path, project)
        assert len(_call(q, "relatedb_as_of", slot=slot, on="2030-01-01T00:00:00Z")["timeline"]) == expected
        assert len(_call(q, "relatedb_provenance", slot=slot)["lineage"]) == expected
        q.shutdown()


def test_as_of_and_provenance_hide_scoped_patterns_but_not_unscoped_facts(provider):
    emb = provider.embedder
    provider.store.record_episode(episode_id="e", session="s", kind="message", at=T0, text="t")
    for fid, slot in (("f-p", "pattern/a/style"), ("f-u", "prefs/editor")):
        provider.store.record_fact(
            fact_id=fid, text=fid, slot=slot, valid_from=T0, recorded_at=T0, episode_id="e",
            embedding=emb.embed_one(fid), origin="dream" if fid == "f-p" else "remember",
        )
    assert _call(provider, "relatedb_as_of", slot="pattern/a/style", on="2030-01-01T00:00:00Z")["timeline"] == []
    assert _call(provider, "relatedb_provenance", slot="pattern/a/style")["lineage"] == []
    assert len(_call(provider, "relatedb_as_of", slot="prefs/editor", on="2030-01-01T00:00:00Z")["timeline"]) == 1
    assert len(_call(provider, "relatedb_provenance", slot="prefs/editor")["lineage"]) == 1


def test_cypher_is_documented_as_an_unscoped_admin_tool(provider):
    desc = next(t for t in provider.get_tool_schemas() if t["function"]["name"] == "relatedb_cypher")
    assert "unscoped admin tool" in desc["function"]["description"]


@pytest.mark.parametrize("slot", ["pattern/style", "pattern/a/style", "dream/a/db"])
def test_reserved_slots_are_rejected_for_user_writes(provider, slot):
    for name, args in (
        ("relatedb_remember", {"text": "x", "slot": slot}),
        ("relatedb_correct", {"text": "x", "slot": slot}),
        ("relatedb_forget", {"slot": slot}),
    ):
        out = _call(provider, name, **args)
        assert "reserved" in out["error"], name
    assert provider.store.run("MATCH (f:Fact) RETURN count(f) AS n")[0]["n"] == 0
    provider.on_memory_write("add", slot, "x")
    assert provider.store.run("MATCH (f:Fact) RETURN count(f) AS n")[0]["n"] == 0


def test_ordinary_slots_still_writable(provider):
    assert _call(provider, "relatedb_remember", text="x", slot="prefs/editor")["status"] == "ok"
