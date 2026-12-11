"""Unit tests for pattern inference (ADR-0014, #74)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from relatedb_memory import config as cfg
from relatedb_memory import dream, patterns
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider, _format_recall_block
from relatedb_memory.store import PATTERN_KIND, pattern_scope, pattern_slot, visible_in_scope

DIM = 4
T0 = "2026-03-01T10:00:00Z"
TEXT = "Tends to want the migration plan before code"


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.setenv("RELATEDB_DREAM", "1")
    monkeypatch.setenv("RELATEDB_DREAM_PATTERNS", "1")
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


def _episode(provider, name, at=T0, **kwargs):
    provider.store.record_episode(episode_id=name, session="s", kind="message", at=at, text=f"chat {name}", **kwargs)


def _observe(provider, oid, episode, text=None, sources=None):
    text = text or f"observation {oid}"
    provider.store.record_observation(
        observation_id=oid, text=text, kind="statement", speaker="user", sources=sources or [episode],
        episodes=[episode], recorded_at=T0, embedding=provider.embedder.embed_one(text),
    )


def _seed(provider, n):
    ids = []
    for i in range(1, n + 1):
        _episode(provider, f"ep-{i}")
        _observe(provider, f"o{i}", f"ep-{i}")
        ids.append(f"o{i}")
    return ids


def _pass(provider, ctx, patterns_=(), retire=()):
    ctx.llm.script({"patterns": list(patterns_), "retire": list(retire)})
    return patterns.run_pattern_pass(ctx, provider)


def _p(evidence, text=TEXT, scope=None, topic="answer-order"):
    return {"scope": scope, "topic": topic, "text": text, "evidence": list(evidence)}


# -- configuration and registration --------------------------------------------


def test_pattern_settings_defaults_env_and_validation(tmp_path):
    resolve = lambda env: cfg.resolve_config(tmp_path, env_get=env.get)
    c = resolve({})
    assert c.dream_patterns is cfg.DEFAULT_DREAM_PATTERNS is False
    assert c.dream_pattern_min_episodes == cfg.DEFAULT_DREAM_PATTERN_MIN_EPISODES == 3
    assert c.dream_pattern_share == cfg.DEFAULT_DREAM_PATTERN_SHARE == 0.15
    c = resolve({"RELATEDB_DREAM_PATTERNS": "on", "RELATEDB_DREAM_PATTERN_MIN_EPISODES": "5", "RELATEDB_DREAM_PATTERN_SHARE": "0.3"})
    assert (c.dream_patterns, c.dream_pattern_min_episodes, c.dream_pattern_share) == (True, 5, 0.3)
    for key, bad in (("MIN_EPISODES", "0"), ("MIN_EPISODES", "x"), ("SHARE", "2"), ("SHARE", "-1")):
        with pytest.raises(ValueError, match="dream_pattern"):
            resolve({f"RELATEDB_DREAM_PATTERN_{key}": bad})
    with pytest.raises(ValueError, match="dream_patterns"):
        resolve({"RELATEDB_DREAM_PATTERNS": "maybe"})


@pytest.mark.parametrize(
    "dream_on, patterns_on, expected",
    [(True, True, {"relatedb-dream", "relatedb-dream-patterns", "relatedb-dream-maintenance"}), (True, False, {"relatedb-dream", "relatedb-dream-maintenance"}), (False, True, set())],
)
def test_pattern_task_is_registered_only_when_both_are_on(provider, ctx, monkeypatch, dream_on, patterns_on, expected):
    monkeypatch.setenv("RELATEDB_DREAM", "1" if dream_on else "0")
    monkeypatch.setenv("RELATEDB_DREAM_PATTERNS", "1" if patterns_on else "0")
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    dream.register(ctx, provider)
    assert set(ctx.idle_tasks) == expected


def test_idle_task_runs_the_pass_and_reports_the_outcome(provider, ctx):
    ids = _seed(provider, 3)
    dream.register(ctx, provider)
    ctx.llm.script({"patterns": [_p(ids)], "retire": []})
    assert ctx.fire_idle_task("relatedb-dream-patterns").startswith("completed")
    assert [p["support"] for p in provider.dream_patterns()] == [3]


# -- text check ----------------------------------------------------------------


@pytest.mark.parametrize(
    "text, instruction",
    [
        (TEXT, False),
        ("Asks for the plan first", False),
        ("Reads the plan before the code", False),
        ("Show the plan before the code", True),
        ("use the plan first", True),
        ("Don't write code before the plan", True),
        ("Prefers plans, and always wants them first", True),
        ("Never asks for code first", True),
        ("Please ask for the plan", True),
    ],
)
def test_reads_as_instruction(text, instruction):
    assert patterns.reads_as_instruction(text) is instruction


def test_imperative_pattern_is_rejected_and_recorded_with_its_reason(provider, ctx):
    ids = _seed(provider, 3)
    out = _pass(provider, ctx, [_p(ids, text="Always show the plan before code"), _p(ids, text="Use the plan first", topic="t2")])
    assert [r["reason"] for r in out["rejected"]] == [patterns.IMPERATIVE_TEXT] * 2
    assert provider.dream_patterns(include_closed=True) == []
    run = provider.store.run("MATCH (r:DreamRun) WHERE r.mode = 'patterns' RETURN r.rejected AS rejected")[0]
    assert [r["reason"] for r in json.loads(run["rejected"])] == [patterns.IMPERATIVE_TEXT] * 2


def test_each_pattern_is_judged_alone_and_the_closed_shape_is_enforced(provider, ctx):
    ids = _seed(provider, 3)
    bad = [
        {"topic": "x", "text": "t", "evidence": ids},  # scope missing
        {"scope": None, "topic": "a/b", "text": "t", "evidence": ids},
        {"scope": "p/q", "topic": "x", "text": "t", "evidence": ids},
        {"scope": None, "topic": "x", "text": " ", "evidence": ids},
        {"scope": None, "topic": "x", "text": "t", "evidence": []},
        {"scope": None, "topic": "x", "text": "t", "evidence": ids, "extra": 1},
    ]
    out = _pass(provider, ctx, [*bad, _p(ids)])
    assert len(out["rejected"]) == len(bad) and [p["support"] for p in provider.dream_patterns()] == [3]
    ctx.llm.script({"patterns": []})
    out = patterns.run_pattern_pass(ctx, provider)
    assert out["outcome"] == "failed"


# -- support -------------------------------------------------------------------


def test_support_counts_distinct_original_episodes_through_summaries(provider):
    for name in ("ep-1", "ep-2", "ep-3"):
        _episode(provider, name)
    _episode(provider, "sum-a", summarises=["ep-1", "ep-2"])
    _episode(provider, "sum-b", summarises=["sum-a", "ep-3"])  # a summary of a summary
    for oid, ep in (("o1", "ep-1"), ("o2", "sum-a"), ("o3", "sum-b"), ("o4", "ep-1")):
        _observe(provider, oid, ep)
    run = provider.store.run
    assert patterns.support_of(run, ["o2"]) == {"ep-1", "ep-2"}
    assert patterns.support_of(run, ["o1", "o4"]) == {"ep-1"}
    assert patterns.support_of(run, ["o1", "o2", "o3", "o4"]) == {"ep-1", "ep-2", "ep-3"}
    assert patterns.support_of(run, []) == set()


def test_support_resolves_an_observation_derived_from_a_fact(provider):
    _episode(provider, "ep-1")
    _episode(provider, "ep-2")
    provider.store.record_fact(fact_id="f1", text="x", slot=None, valid_from=T0, recorded_at=T0, episode_id="ep-2", origin="turn")
    provider.store.record_observation(
        observation_id="o1", text="from a fact", kind="statement", speaker="user", sources=["ep-1", "f1"],
        episodes=["ep-1", "ep-2"], recorded_at=T0,
    )
    assert patterns.support_of(provider.store.run, ["o1"]) == {"ep-1", "ep-2"}


def test_summaries_alone_never_reach_the_minimum(provider, ctx):
    for name in ("ep-1", "ep-2"):
        _episode(provider, name)
        _observe(provider, f"o-{name}", name)
    _episode(provider, "sum", summarises=["ep-1", "ep-2"])
    for i in range(5):
        _observe(provider, f"s{i}", "sum")
    out = _pass(provider, ctx, [_p(["o-ep-1", "o-ep-2", "s0", "s1", "s2", "s3", "s4"])])
    assert [r["reason"] for r in out["rejected"]] == [patterns.SUPPORT_BELOW_MINIMUM]
    assert provider.dream_patterns(include_closed=True) == []


def test_minimum_is_configurable(provider, ctx, monkeypatch):
    monkeypatch.setenv("RELATEDB_DREAM_PATTERN_MIN_EPISODES", "2")
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    ids = _seed(provider, 2)
    _pass(provider, ctx, [_p(ids)])
    assert [p["support"] for p in provider.dream_patterns()] == [2]


def test_evidence_must_be_open_observations(provider, ctx):
    ids = _seed(provider, 3)
    _episode(provider, "ep-x")
    out = _pass(provider, ctx, [_p([*ids, "ep-x"]), _p([*ids, "missing"], topic="t2")])
    assert [r["reason"] for r in out["rejected"]] == [patterns.EVIDENCE_NOT_OPEN] * 2
    provider.store.close_fact(fact_id="o3", valid_to=T0, closed_at=T0)
    out = _pass(provider, ctx, [_p(ids)])
    assert [r["reason"] for r in out["rejected"]] == [patterns.EVIDENCE_NOT_OPEN]


# -- the node ------------------------------------------------------------------


def test_a_pattern_is_a_fact_of_kind_pattern_with_links_and_no_user_md_entry(provider, ctx, tmp_path):
    ids = _seed(provider, 3)
    out = _pass(provider, ctx, [_p(ids, scope="project-a")])
    (pattern,) = provider.dream_patterns()
    assert out["outcome"] == "completed" and pattern["type"] == "pattern" and pattern["status"] == "open"
    assert pattern["scope"] == "project-a" and pattern["topic"] == "answer-order"
    assert pattern["sources"] == ["o1", "o2", "o3", "ep-1", "ep-2", "ep-3"]
    row = provider.store.run(
        "MATCH (p:Fact {kind: 'pattern'}) RETURN p.slot AS slot, p.origin AS origin, p.runId AS run, labels(p) AS labels"
    )[0]
    assert row["slot"] == "pattern/project-a/answer-order" and row["origin"] == "dream" and row["run"] == out["run_id"]
    assert row["labels"] == ["Fact"]
    assert provider.dream_proposals() == [] and not (tmp_path / "memories" / "USER.md").exists()
    assert provider.store.run("MATCH (p:Fact {kind: 'pattern'})-[:PROPOSED_BY]->(r:DreamRun) RETURN r.id AS id") == [{"id": out["run_id"]}]


def test_a_later_pass_raises_support_in_place_without_a_version_row(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    _episode(provider, "ep-4")
    _observe(provider, "o4", "ep-4")
    before = provider.store.revision()
    out = _pass(provider, ctx, [_p([*ids, "o4"])])
    (pattern,) = provider.dream_patterns(include_closed=True)
    assert pattern["support"] == 4 and pattern["status"] == "open" and pattern["sources"][:4] == ["o1", "o2", "o3", "o4"]
    assert provider.store.revision() == before and [a["result"] for a in out["applied"]] == ["updated"]
    again = _pass(provider, ctx, [_p(ids)])  # citing less never lowers the support of the stored evidence
    assert provider.dream_patterns()[0]["support"] == 4 and again["rejected"] == []


def test_kind_is_never_rewritten(provider):
    provider.store.record_fact(
        fact_id="f1", text="a statement", slot="s/a", valid_from=T0, recorded_at=T0, episode_id=_ep(provider), origin="remember"
    )
    provider.store.submit(provider.store.pattern_update_op(pattern_id="f1", support=9, kind=PATTERN_KIND))
    row = provider.store.run("MATCH (f:Fact {id: 'f1'}) RETURN f.kind AS kind, f.support AS support")[0]
    assert row["kind"] == PATTERN_KIND and row["support"] == 9  # a fact with no kind may be created as a pattern once
    provider.store.submit(provider.store.pattern_update_op(pattern_id="f1", support=2, kind="statement"))
    assert provider.store.run("MATCH (f:Fact {id: 'f1'}) RETURN f.kind AS kind")[0]["kind"] == PATTERN_KIND


def _ep(provider):
    _episode(provider, "ep-0")
    return "ep-0"


def test_a_pattern_never_takes_the_slot_of_a_statement(provider, ctx):
    ids = _seed(provider, 3)
    # relatedb_remember rejects the reserved pattern/ prefix (#97), so seed the statement through the store.
    provider.store.record_episode(episode_id="ep-stmt", session="s", kind="tool_call", at="2026-03-01T10:00:00Z", text="s")
    provider.store.record_fact(
        fact_id="f-stmt", text="a statement", slot="pattern/answer-order", valid_from="2026-03-01T10:00:00Z",
        recorded_at="2026-03-01T10:00:00Z", episode_id="ep-stmt",
        embedding=provider.embedder.embed_one("a statement"), origin="remember",
    )
    out = _pass(provider, ctx, [_p(ids)])
    assert [r["reason"] for r in out["rejected"]] == [patterns.SLOT_NOT_PATTERN]
    assert provider.dream_patterns(include_closed=True) == []


def test_two_patterns_for_one_slot_in_an_answer_write_only_the_first(provider, ctx):
    ids = _seed(provider, 3)
    out = _pass(provider, ctx, [_p(ids), _p(ids, text="Reads the plan first")])
    assert [r["reason"] for r in out["rejected"]] == [patterns.DUPLICATE_SLOT]
    assert [p["text"] for p in provider.dream_patterns()] == [TEXT]


def test_a_new_text_in_the_slot_supersedes_the_old_pattern(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    _pass(provider, ctx, [_p(ids, text="Reads the plan before any code")])
    assert [p["text"] for p in provider.dream_patterns()] == ["Reads the plan before any code"]
    assert [p["status"] for p in provider.dream_patterns(include_closed=True)] == ["closed", "open"]


# -- retirement ----------------------------------------------------------------


def _pattern_id(provider):
    return provider.dream_patterns()[0]["id"]


def test_retirement_needs_an_explicit_user_statement(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    pid = _pattern_id(provider)
    _episode(provider, "ep-c")
    provider.store.record_fact(fact_id="t1", text="captured turn", slot=None, valid_from=T0, recorded_at=T0, episode_id="ep-c", origin="turn")
    for statement in ("o1", pid, "t1", "missing"):  # an observation, a pattern, a captured turn, nothing
        out = _pass(provider, ctx, retire=[{"pattern": pid, "statement": statement}])
        assert [r["reason"] for r in out["rejected"]] == [patterns.STATEMENT_NOT_EXPLICIT]
    out = _pass(provider, ctx, retire=[{"pattern": "missing", "statement": "o1"}])
    assert [r["reason"] for r in out["rejected"]] == [patterns.PATTERN_NOT_OPEN]
    assert [p["status"] for p in provider.dream_patterns(include_closed=True)] == ["open"]


@pytest.mark.parametrize("tool, args", [("relatedb_remember", {"text": "Code first", "slot": "prefs/order"}), ("relatedb_correct", {"text": "Code first", "slot": "prefs/order"})])
def test_a_deliberate_statement_retires_the_pattern_and_keeps_its_links(provider, ctx, tool, args):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    pid = _pattern_id(provider)
    statement = json.loads(provider.handle_tool_call(tool, args))
    statement_id = statement.get("fact_id") or statement.get("new_fact_id") or statement.get("id")
    out = _pass(provider, ctx, retire=[{"pattern": pid, "statement": statement_id}])
    assert out["rejected"] == [] and provider.dream_patterns() == []
    (closed,) = provider.dream_patterns(include_closed=True)
    assert closed["status"] == "closed" and closed["sources"]
    assert provider.store.run("MATCH (p:Fact {id: $id}) RETURN p.closedAt AS c", id=pid)[0]["c"] is not None


def test_a_retired_pattern_is_not_proposed_again(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    pid = _pattern_id(provider)
    sid = json.loads(provider.handle_tool_call("relatedb_remember", {"text": "Code first", "slot": "prefs/order"}))["fact_id"]
    _pass(provider, ctx, retire=[{"pattern": pid, "statement": sid}])
    out = _pass(provider, ctx, [_p(ids)])
    assert [r["reason"] for r in out["rejected"]] == [patterns.PREVIOUSLY_CLOSED]
    assert provider.dream_patterns() == []


def test_a_slot_changed_during_the_run_is_stale(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    pid = _pattern_id(provider)
    sid = json.loads(provider.handle_tool_call("relatedb_remember", {"text": "Code first", "slot": "prefs/order"}))["fact_id"]
    real = ctx.llm.complete_structured

    def interleaved(**kwargs):
        answer = real(**kwargs)
        provider.store.close_fact(fact_id=pid, valid_to=T0, closed_at=T0)  # the slot changes after the read
        return answer

    ctx.llm.complete_structured = interleaved
    ctx.llm.script({"patterns": [_p(ids, text="Reads the plan before any code")], "retire": [{"pattern": pid, "statement": sid}]})
    out = patterns.run_pattern_pass(ctx, provider)
    assert sorted(r["reason"] for r in out["rejected"]) == sorted([dream.STALE_REVISION, patterns.PATTERN_NOT_OPEN])
    assert provider.dream_patterns() == []


def test_losing_evidence_closes_the_pattern_at_the_start_of_the_next_pass_without_a_call(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    provider.store.close_fact(fact_id="o1", valid_to=T0, closed_at=T0)
    provider.store.close_fact(fact_id="o2", valid_to=T0, closed_at=T0)
    ctx.host_config["auxiliary"].pop("relatedb_consolidation")  # no model: the recomputation still runs
    calls = len(ctx.llm.calls)
    out = patterns.run_pattern_pass(ctx, provider)
    assert out["outcome"] == "refused" and len(ctx.llm.calls) == calls
    (closed,) = provider.dream_patterns(include_closed=True)
    assert closed["status"] == "closed" and closed["sources"]
    assert out["applied"] == [{"pattern_id": closed["id"], "result": "closed", "reason": patterns.SUPPORT_BELOW_MINIMUM, "support": 1}]


def test_support_above_the_minimum_is_updated_not_closed(provider, ctx):
    for i in range(1, 5):
        _episode(provider, f"ep-{i}")
        _observe(provider, f"o{i}", f"ep-{i}")
    _pass(provider, ctx, [_p(["o1", "o2", "o3", "o4"])])
    provider.store.close_fact(fact_id="o4", valid_to=T0, closed_at=T0)
    _pass(provider, ctx)
    assert [(p["status"], p["support"]) for p in provider.dream_patterns(include_closed=True)] == [("open", 3)]


# -- route, record and model input ---------------------------------------------


def test_pass_refuses_without_a_chosen_model_and_calls_nothing(provider, ctx):
    ids = _seed(provider, 3)
    ctx.host_config["auxiliary"].pop("relatedb_consolidation")
    out = _pass(provider, ctx, [_p(ids)])
    assert out["outcome"] == "refused" and ctx.llm.calls == []
    assert provider.store.run("MATCH (r:DreamRun) RETURN r.outcome AS o, r.mode AS m") == [{"o": "refused", "m": "patterns"}]


def test_strict_mode_refuses_before_any_call_when_a_fallback_is_configured(provider, ctx, monkeypatch):
    monkeypatch.setenv("RELATEDB_DREAM_FALLBACK", "refuse")
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    ids = _seed(provider, 3)
    ctx.host_config["auxiliary"]["relatedb_consolidation"]["fallback_chain"] = [
        {"provider": "other", "model": "m"}
    ]
    out = _pass(provider, ctx, [_p(ids)])
    assert out["outcome"] == "refused" and out["reason"] == "fallback_configured" and ctx.llm.calls == []


def test_nothing_to_look_at_is_skipped_without_a_call(provider, ctx):
    out = patterns.run_pattern_pass(ctx, provider)
    assert out["outcome"] == "skipped" and ctx.llm.calls == []


def test_the_model_sees_observations_patterns_and_statements_only_when_it_may_retire(provider, ctx):
    ids = _seed(provider, 3)
    provider.handle_tool_call("relatedb_remember", {"text": "Likes tea", "slot": "prefs/tea"})
    _pass(provider, ctx, [_p(ids)])
    assert {json.loads(i["text"])["type"] for i in ctx.llm.calls[0].input} == {"observation"}
    _pass(provider, ctx)
    assert {json.loads(i["text"])["type"] for i in ctx.llm.calls[1].input} == {"observation", "pattern", "statement"}


def test_a_malformed_answer_is_recorded_as_failed_and_writes_nothing(provider, ctx):
    _seed(provider, 3)
    ctx.llm.script({"nope": []})
    out = patterns.run_pattern_pass(ctx, provider)
    assert out["outcome"] == "failed"
    assert provider.store.run("MATCH (r:DreamRun) RETURN r.outcome AS o") == [{"o": "failed"}]


# -- recall --------------------------------------------------------------------


def test_slot_scope_and_visibility():
    assert pattern_slot(None, "t") == "pattern/t" and pattern_slot("a", "t") == "pattern/a/t"
    assert pattern_scope("pattern/t") is None and pattern_scope("pattern/a/t") == "a"
    assert visible_in_scope("pattern/t", None) and visible_in_scope("pattern/t", "b")
    assert visible_in_scope("pattern/a/t", "a")
    assert not visible_in_scope("pattern/a/t", "b") and not visible_in_scope("pattern/a/t", None)
    assert not visible_in_scope("pattern/ab/t", "a")


def test_recall_line_is_a_labelled_inference_and_a_personal_pattern_is_seen_everywhere(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    for project in (None, "project-b"):
        kwargs = {"project": project} if project else {}
        provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder, **kwargs)
        assert f"- Inference (not confirmed, 3 sources): {TEXT}" in provider.prefetch(TEXT).splitlines()
    assert provider.system_prompt_block().count("migration") == 0


def test_pattern_share_caps_patterns_and_zero_or_off_excludes_them(provider, ctx, monkeypatch):
    ids = _seed(provider, 3)
    for i in range(6):
        _pass(provider, ctx, [_p(ids, text=f"Tends to want the migration plan before code, variant {i}", topic=f"t{i}")])
    vec = provider.embedder.embed_one(TEXT)
    count = lambda **kw: sum(h.get("kind") == PATTERN_KIND for h in provider.store.vector_recall(vec, k=8, **kw))
    assert count() == 1  # max(1, floor(8 * 0.15))
    assert count(pattern_share=0.5) == 4 and count(pattern_share=0) == 0
    with pytest.raises(ValueError):
        provider.store.vector_recall(vec, k=8, pattern_share=2)
    monkeypatch.setenv("RELATEDB_DREAM_PATTERNS", "0")
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    assert "Inference" not in provider.prefetch(TEXT)  # off means off, also for patterns already stored


def test_pattern_never_displaces_a_deliberate_fact(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    for i in range(8):
        provider.handle_tool_call("relatedb_remember", {"text": f"{TEXT} note {i}", "slot": f"prefs/n{i}"})
    texts = [h["text"] for h in provider.store.vector_recall(provider.embedder.embed_one(TEXT), k=8)]
    assert len(texts) == 8 and TEXT not in texts


def test_format_recall_block_never_reads_as_an_instruction_or_a_fact():
    block = _format_recall_block([{"id": "p", "text": TEXT, "kind": "pattern", "support": 4, "slot": "pattern/t", "origin": "dream"}])
    assert block.splitlines()[1] == f"- Inference (not confirmed, 4 sources): {TEXT}"


def test_a_rolled_back_pattern_run_never_prints_no_confirmed_decision(provider, ctx):
    ids = _seed(provider, 3)
    out = _pass(provider, ctx, [_p(ids)])
    dream.rollback_run(provider.store, out["run_id"])
    assert provider.dream_patterns() == []
    assert "No confirmed decision" not in provider.prefetch(TEXT)


def test_a_failing_support_refresh_is_recorded_as_a_failed_run_and_changes_nothing(provider, ctx, monkeypatch):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    before = provider.store.run("MATCH (f:Fact) RETURN f.id AS id, f.support AS s, f.closedAt AS c ORDER BY id")
    runs = provider.store.run("MATCH (r:DreamRun) RETURN count(r) AS n")[0]["n"]

    def boom(*args, **kwargs):
        raise RuntimeError("refresh broke")

    monkeypatch.setattr(patterns, "_refresh_support", boom)
    ctx.llm.script({"patterns": [], "retire": []})
    calls = len(ctx.llm.calls)
    out = patterns.run_pattern_pass(ctx, provider)
    assert out["outcome"] == "failed" and "refresh broke" in out["message"] and out["applied"] == []
    assert len(ctx.llm.calls) == calls
    rows = provider.store.run(
        "MATCH (r:DreamRun {id: $id}) RETURN r.outcome AS o, r.mode AS m, r.failures AS f", id=out["run_id"]
    )
    assert rows and rows[0]["o"] == "failed" and rows[0]["m"] == "patterns" and "refresh broke" in str(rows[0]["f"])
    assert provider.store.run("MATCH (r:DreamRun) RETURN count(r) AS n")[0]["n"] == runs + 1
    assert provider.store.run("MATCH (f:Fact) RETURN f.id AS id, f.support AS s, f.closedAt AS c ORDER BY id") == before


def test_a_pattern_is_not_derived_from_again_by_the_observation_pass(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    pid = _pattern_id(provider)
    assert patterns.support_of(provider.store.run, [pid]) == set()  # only observations are evidence
    out = _pass(provider, ctx, [_p([pid])])
    assert [r["reason"] for r in out["rejected"]] == [patterns.EVIDENCE_NOT_OPEN]


def test_summary_links_are_idempotent_and_refuse_self(provider):
    _episode(provider, "a")
    _episode(provider, "b")
    provider.store.link_summary(summary_id="b", summarises=["a"])
    provider.store.link_summary(summary_id="b", summarises=["a"])
    assert provider.store.run("MATCH (:Episode {id: 'b'})-[r:SUMMARISES]->(:Episode {id: 'a'}) RETURN count(r) AS n") == [{"n": 1}]
    with pytest.raises(ValueError):
        provider.store.link_summary(summary_id="b", summarises=["b"])
    with pytest.raises(ValueError):
        provider.store.record_episode(episode_id="c", session="s", kind="message", at=T0, text="x", summarises=["c"])


def test_a_pattern_closed_for_lost_support_can_be_inferred_again_from_fresh_evidence(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    for oid in ids[:2]:
        provider.store.close_fact(fact_id=oid, valid_to=T0, closed_at=T0)
    _pass(provider, ctx)  # closes it: support 1
    assert provider.dream_patterns() == []
    fresh = _seed_more(provider, 4, 6)
    out = _pass(provider, ctx, [_p([ids[2], *fresh])])
    assert out["rejected"] == [] and [p["support"] for p in provider.dream_patterns()] == [4]
    assert [p["status"] for p in provider.dream_patterns(include_closed=True)].count("closed") == 1


def _seed_more(provider, first, last):
    ids = []
    for i in range(first, last + 1):
        _episode(provider, f"ep-{i}")
        _observe(provider, f"o{i}", f"ep-{i}")
        ids.append(f"o{i}")
    return ids


def test_more_imperatives_are_rejected():
    for text in ("Run tests before commit", "Check the plan first", "Update the plan", "Remove old notes"):
        assert patterns.reads_as_instruction(text)


def test_a_pattern_the_user_forgot_is_not_proposed_again(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    pid = _pattern_id(provider)
    provider.handle_tool_call("relatedb_forget", {"fact_id": pid})
    out = _pass(provider, ctx, [_p(ids)])
    assert [r["reason"] for r in out["rejected"]] == [patterns.PREVIOUSLY_CLOSED]
    assert provider.dream_patterns() == []


_LATER = "2999-01-01T00:00:00Z"


def test_a_pattern_forgotten_by_slot_is_not_proposed_again(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    slot = provider.store.run("MATCH (f:Fact {kind: 'pattern'}) WHERE f.closedAt IS NULL RETURN f.slot AS slot")[0]["slot"]
    # the tool refuses the reserved pattern/ prefix (#97), so the store path the tool wraps is driven directly
    provider.store.retract_slot(slot=slot, valid_to=_LATER, closed_at=_LATER)
    out = _pass(provider, ctx, [_p(ids)])
    assert [r["reason"] for r in out["rejected"]] == [patterns.PREVIOUSLY_CLOSED]


def test_a_pattern_the_user_replaced_with_remember_is_not_proposed_again(provider, ctx):
    ids = _seed(provider, 3)
    _pass(provider, ctx, [_p(ids)])
    slot = provider.store.run("MATCH (f:Fact {kind: 'pattern'}) WHERE f.closedAt IS NULL RETURN f.slot AS slot")[0]["slot"]
    # the tool refuses the reserved pattern/ prefix (#97), so the store path the tool wraps is driven directly
    provider.store.record_fact(
        fact_id="user-1", text="Code first", slot=slot, valid_from=_LATER, recorded_at=_LATER, episode_id="ep-0", origin="remember"
    )
    assert provider.dream_patterns() == []
    assert provider.store.run("MATCH (f:Fact {kind: 'pattern'}) RETURN f.closedByUser AS u")[0]["u"] is True
    out = _pass(provider, ctx, [_p(ids)])
    assert [r["reason"] for r in out["rejected"]] == [patterns.SLOT_NOT_PATTERN]  # the user's fact holds the slot
    assert provider.dream_patterns() == []


def test_a_rolled_back_pattern_run_closes_what_it_created_and_leaves_updates_alone(provider, ctx):
    ids = _seed(provider, 3)
    first = _pass(provider, ctx, [_p(ids)])
    more = _seed_more(provider, 4, 5)
    second = _pass(provider, ctx, [_p([*ids, *more])])
    assert [p["support"] for p in provider.dream_patterns()] == [5]
    run_id = provider.store.run("MATCH (r:DreamRun) RETURN r.id AS id ORDER BY r.startedAt DESC LIMIT 1")[0]["id"]
    dream.rollback_run(provider.store, run_id)
    # the rolled-back run only updated support: ADR-0014 records that rollback closes created patterns only
    assert [p["support"] for p in provider.dream_patterns()] == [5]
    assert first and second


# -- strict provenance: pattern scope comes from the source episodes (#98, ADR-0018) --------


def _seed_projects(provider, projects):
    ids = []
    for i, project in enumerate(projects, start=1):
        _episode(provider, f"ep-{i}", **({"project": project} if project else {}))
        _observe(provider, f"o{i}", f"ep-{i}")
        ids.append(f"o{i}")
    return ids


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setenv("RELATEDB_DREAM_STRICT_PROVENANCE", "1")


def test_strict_scope_is_derived_from_the_source_episodes_not_the_model(provider, ctx, strict):
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    ids = _seed_projects(provider, ["alpha"] * 3)
    out = _pass(provider, ctx, [_p(ids, scope="beta"), _p(ids, scope=None, topic="other")])
    assert [r["scope"] for r in out["applied"]] == ["alpha", "alpha"]
    assert {p["scope"] for p in provider.dream_patterns()} == {"alpha"}
    slots = {r["slot"] for r in provider.store.run("MATCH (p:Fact) WHERE p.kind = 'pattern' RETURN p.slot AS slot")}
    assert slots == {"pattern/alpha/answer-order", "pattern/alpha/other"}


def test_strict_episodes_without_a_project_give_a_personal_pattern_even_if_the_model_names_one(provider, ctx, strict):
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    ids = _seed_projects(provider, [None] * 3)
    out = _pass(provider, ctx, [_p(ids, scope="alpha")])
    assert out["rejected"] == [] and [p["scope"] for p in provider.dream_patterns()] == [None]


@pytest.mark.parametrize("projects", [["alpha", "alpha", "beta"], ["alpha", "alpha", None]])
def test_strict_cross_project_or_missing_metadata_evidence_is_held_back_not_stored(provider, ctx, strict, projects):
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    ids = _seed_projects(provider, projects)
    out = _pass(provider, ctx, [_p(ids, scope="alpha")])
    assert [r["reason"] for r in out["rejected"]] == [patterns.SCOPE_UNVERIFIED]
    assert out["applied"] == [] and provider.dream_patterns(include_closed=True) == []


def test_strict_scope_resolves_through_summaries_to_the_original_episodes(provider, ctx, strict):
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    ids = _seed_projects(provider, ["alpha", "alpha", "alpha"])
    _episode(provider, "sum", summarises=["ep-1", "ep-2", "ep-3"])  # a summary without a project adds no scope
    _observe(provider, "os", "sum")
    out = _pass(provider, ctx, [_p([*ids, "os"], scope=None)])
    assert out["rejected"] == [] and [p["scope"] for p in provider.dream_patterns()] == ["alpha"]


def test_without_strict_provenance_the_model_scope_is_trusted_as_in_adr_0014(provider, ctx):
    ids = _seed_projects(provider, ["alpha", "alpha", "beta"])
    out = _pass(provider, ctx, [_p(ids, scope="gamma")])
    assert out["rejected"] == [] and [p["scope"] for p in provider.dream_patterns()] == ["gamma"]


def _statement(provider, project, text="Code first"):
    provider.initialize("s3", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder, **({"project": project} if project else {}))
    out = json.loads(provider.handle_tool_call("relatedb_remember", {"text": text, "slot": f"prefs/{project or 'none'}"}))
    return out.get("fact_id") or out.get("id")


@pytest.mark.parametrize("statement_project, retired", [("alpha", True), ("beta", False), (None, False)])
def test_strict_scoped_pattern_is_retired_only_by_a_statement_from_the_same_scope(provider, ctx, strict, statement_project, retired):
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    ids = _seed_projects(provider, ["alpha"] * 3)
    _pass(provider, ctx, [_p(ids)])
    pid = _pattern_id(provider)
    statement_id = _statement(provider, statement_project)
    out = _pass(provider, ctx, retire=[{"pattern": pid, "statement": statement_id}])
    if retired:
        assert out["rejected"] == [] and provider.dream_patterns() == []
    else:
        assert [r["reason"] for r in out["rejected"]] == [patterns.STATEMENT_OUT_OF_SCOPE]
        assert [p["status"] for p in provider.dream_patterns(include_closed=True)] == ["open"]


def test_without_strict_provenance_a_statement_from_another_scope_still_retires(provider, ctx):
    ids = _seed_projects(provider, ["alpha"] * 3)
    _pass(provider, ctx, [_p(ids, scope="alpha")])
    pid = _pattern_id(provider)
    out = _pass(provider, ctx, retire=[{"pattern": pid, "statement": _statement(provider, "beta")}])
    assert out["rejected"] == [] and provider.dream_patterns() == []
