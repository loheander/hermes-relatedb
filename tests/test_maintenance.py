"""The scheduled maintenance task (ADR-0017, #88)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from relatedb_memory import config as cfg
from relatedb_memory import dream, maintenance
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider

DIM = 4
T0 = "2026-03-01T10:00:00Z"
TASK = "relatedb-dream-maintenance"


def _make_provider(home, monkeypatch, **env):
    monkeypatch.setenv("RELATEDB_DREAM", "1")
    for key, value in env.items():
        monkeypatch.setenv(f"RELATEDB_DREAM_MAINTENANCE_{key.upper()}", value)
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(home), embedder=FakeEmbedder(dim=DIM))
    return p


@pytest.fixture
def provider(tmp_path, monkeypatch):
    p = _make_provider(tmp_path, monkeypatch)
    yield p
    p.shutdown()


@pytest.fixture
def provider_no_obs(tmp_path, monkeypatch):
    """Step 1 off, so the corrections tests see the one DreamRun of the proposals step."""
    p = _make_provider(tmp_path, monkeypatch, observations="0")
    yield p
    p.shutdown()


def _new_ctx():
    sys.path.insert(0, str(Path(__file__).parent / "e2e"))
    from dream_support import FakePluginContext

    fake = FakePluginContext()
    fake.host_config["auxiliary"]["relatedb_consolidation"] = {"provider": "dream-cloud", "model": "dream-small"}
    return fake


@pytest.fixture
def ctx():
    return _new_ctx()


ANSWER = {
    "proposals": [
        {"kind": "correction", "text": "Uses neovim", "source_episodes": ["ep-1"], "corrects": ["f0"], "certainty": "clear"},
        {"kind": "profile", "text": "Prefers short answers", "source_episodes": ["ep-1"]},
    ]
}


def _seed(provider):
    store = provider.store
    store.record_episode(episode_id="ep-1", session="s", kind="message", at=T0, text="I switched to neovim")
    store.record_fact(
        fact_id="f0", text="Uses vim", slot="prefs/editor", valid_from=T0, recorded_at=T0, episode_id="ep-1",
        embedding=provider.embedder.embed_one("Uses vim"),
    )


def _open_facts(provider):
    rows = provider.store.run("MATCH (f:Fact) WHERE f.validTo IS NULL RETURN f.text AS text, f.slot AS slot ORDER BY f.text")
    return [(r["text"], r["slot"]) for r in rows]


def _profiles(provider):
    return [r["t"] for r in provider.store.run("MATCH (p:ProfileProposal) RETURN p.text AS t")]


# -- configuration and registration ---------------------------------------------


def test_switches_default_on_and_come_from_env(tmp_path):
    c = cfg.resolve_config(tmp_path, env_get={}.get)
    assert (c.dream_maintenance_observations, c.dream_maintenance_corrections, c.dream_maintenance_apply) == (True, True, True)
    c = cfg.resolve_config(tmp_path, env_get={"RELATEDB_DREAM_MAINTENANCE_APPLY": "off"}.get)
    assert c.dream_maintenance_apply is False and c.dream_maintenance_corrections is True


def test_apply_without_corrections_is_rejected_at_load_time(tmp_path):
    with pytest.raises(ValueError, match="dream_maintenance_apply requires dream_maintenance_corrections"):
        cfg.resolve_config(tmp_path, env_get={"RELATEDB_DREAM_MAINTENANCE_CORRECTIONS": "0"}.get)
    with pytest.raises(ValueError, match="requires"):
        cfg.write_yaml_section(tmp_path, {"dream_maintenance_corrections": False})
    cfg.write_yaml_section(tmp_path, {"dream_maintenance_corrections": False, "dream_maintenance_apply": False})
    assert cfg.resolve_config(tmp_path, env_get={}.get).dream_maintenance_corrections is False


@pytest.mark.parametrize(
    "env, registered",
    [
        ({}, True),
        ({"observations": "0"}, True),
        ({"apply": "0", "corrections": "0"}, True),
        ({"observations": "0", "apply": "0", "corrections": "0"}, False),
    ],
)
def test_task_is_registered_when_dream_is_on_and_a_switch_is_on(tmp_path, monkeypatch, ctx, env, registered):
    p = _make_provider(tmp_path, monkeypatch, **env)
    try:
        dream.register(ctx, p)
        assert (TASK in ctx.idle_tasks) is registered
        assert "relatedb-dream" in ctx.idle_tasks, "the ADR-0013 task is unchanged"
    finally:
        p.shutdown()


def test_task_is_not_registered_with_dream_off(tmp_path, monkeypatch, ctx):
    p = _make_provider(tmp_path, monkeypatch)
    monkeypatch.setenv("RELATEDB_DREAM", "0")
    p.initialize("s2", hermes_home=str(tmp_path), embedder=p.embedder)
    dream.register(ctx, p)
    assert ctx.idle_tasks == {}
    p.shutdown()


# -- the pass --------------------------------------------------------------------


def test_idle_task_applies_a_correction_and_records_a_maintenance_run(provider_no_obs, ctx):
    _seed(provider_no_obs)
    dream.register(ctx, provider_no_obs)
    ctx.llm.script(ANSWER)
    assert ctx.fire_idle_task(TASK).startswith("completed")
    assert _open_facts(provider_no_obs) == [("Uses neovim", "prefs/editor")]
    assert _profiles(provider_no_obs) == ["Prefers short answers"]
    (run,) = provider_no_obs.store.run("MATCH (r:DreamRun) RETURN r.mode AS mode, r.outcome AS outcome")
    assert run == {"mode": "maintenance", "outcome": "completed"}
    (tagged,) = provider_no_obs.store.run("MATCH (r:DreamRun) RETURN r.task AS task, r.observationsStale AS stale")
    assert tagged == {"task": TASK, "stale": None}


def test_a_stale_correction_is_not_applied(provider_no_obs, ctx):
    _seed(provider_no_obs)
    real = dream._call_model

    def meddle(*args, **kwargs):
        out = real(*args, **kwargs)
        provider_no_obs.store.record_fact(  # a change after the run read the store
            fact_id="f1", text="Uses emacs", slot="prefs/editor", valid_from=T0, recorded_at=T0,
            episode_id="ep-1", embedding=provider_no_obs.embedder.embed_one("Uses emacs"),
        )
        return out

    ctx.llm.script(ANSWER)
    from unittest import mock

    with mock.patch.object(dream, "_call_model", meddle):
        out = maintenance.run_maintenance_pass(ctx, provider_no_obs)
    assert out["applied"] == 0 and out["rejected"] >= 1
    assert ("Uses neovim", "prefs/editor") not in _open_facts(provider_no_obs)


def test_apply_off_records_proposals_but_changes_nothing(tmp_path, monkeypatch, ctx):
    p = _make_provider(tmp_path, monkeypatch, apply="0", observations="0")
    try:
        _seed(p)
        ctx.llm.script(ANSWER)
        out = maintenance.run_maintenance_pass(ctx, p)
        assert out["outcome"] == "completed" and out["applied"] == 0
        assert _open_facts(p) == [("Uses vim", "prefs/editor")]
        assert _profiles(p) == []
        (run,) = p.store.run("MATCH (r:DreamRun) RETURN r.dryRun AS dry, r.proposals AS n")
        assert run["dry"] is True and "Uses neovim" in run["n"]
    finally:
        p.shutdown()


def test_corrections_off_makes_no_model_call(tmp_path, monkeypatch, ctx):
    p = _make_provider(tmp_path, monkeypatch, observations="0", corrections="0", apply="0")
    try:
        _seed(p)
        out = maintenance.run_maintenance_pass(ctx, p)
        assert ctx.llm.calls == []
        assert [s["status"] for s in out["steps"]] == ["skipped", "skipped"]
        assert out["outcome"] == "skipped"
    finally:
        p.shutdown()


def test_a_failed_observation_step_is_recorded_and_the_later_steps_run(provider, ctx):
    _seed(provider)
    ctx.llm.script(ANSWER)

    def boom(_ctx, _provider):
        raise RuntimeError("derivation broke")

    out = maintenance.run_maintenance_pass(ctx, provider, observations=boom)
    observations, proposals = out["steps"]
    assert observations["status"] == "failed" and "derivation broke" in observations["reason"]
    assert proposals["status"] == "completed" and proposals["observations_stale"] is True
    assert out["outcome"] == "failed"
    assert _open_facts(provider) == [("Uses neovim", "prefs/editor")]
    failed = provider.store.run(
        "MATCH (r:DreamRun) WHERE r.outcome = 'failed' RETURN r.step AS step, r.observationsStale AS stale, r.failures AS f"
    )
    assert len(failed) == 1 and failed[0]["step"] == "observations" and failed[0]["stale"] is True
    (step2,) = provider.store.run(
        "MATCH (r:DreamRun) WHERE r.outcome = 'completed' RETURN r.task AS task, r.observationsStale AS stale"
    )
    assert step2 == {"task": TASK, "stale": True}


def test_the_observation_step_is_a_seam_that_a_later_step_can_replace(provider, ctx):
    _seed(provider)
    ctx.llm.script(ANSWER)
    seen = []

    def derive(_ctx, _provider):
        seen.append("derived")
        return {"step": "observations", "status": "completed"}

    out = maintenance.run_maintenance_pass(ctx, provider, observations=derive)
    assert seen == ["derived"] and out["steps"][0]["status"] == "completed"


def test_route_refusal_applies_to_the_maintenance_task(provider):
    ctx = _new_ctx()
    ctx.host_config["auxiliary"].pop("relatedb_consolidation")  # unset slot: the chat model would answer
    _seed(provider)
    out = maintenance.run_maintenance_pass(ctx, provider)
    assert out["outcome"] == "refused" and ctx.llm.calls == []
    assert _open_facts(provider) == [("Uses vim", "prefs/editor")]


def test_rollback_reverts_what_a_maintenance_run_applied(provider_no_obs, ctx):
    _seed(provider_no_obs)
    ctx.llm.script(ANSWER)
    out = maintenance.run_maintenance_pass(ctx, provider_no_obs)
    dream.rollback_run(provider_no_obs.store, out["run_id"])
    assert ("Uses neovim", "prefs/editor") not in _open_facts(provider_no_obs)


# -- the scheduled path and the manual command agree ------------------------------


def test_scheduled_maintenance_and_manual_dream_agree_on_a_shared_fixture(tmp_path, monkeypatch):
    results = {}
    for name in ("manual", "scheduled"):
        p = _make_provider(tmp_path / name, monkeypatch, **({"observations": "0"} if name == "scheduled" else {}))
        ctx = _new_ctx()
        try:
            _seed(p)
            ctx.llm.script(ANSWER)
            if name == "manual":
                dream.run_dream(ctx, mode="manual", embedder=p.embedder, store=p.store)
            else:
                dream.register(ctx, p)
                assert ctx.fire_idle_task(TASK).startswith("completed")
            (run,) = p.store.run("MATCH (r:DreamRun) RETURN r.applied AS applied, r.proposals AS proposals, r.rejected AS rejected")
            results[name] = (_open_facts(p), _profiles(p), run["proposals"], run["rejected"],
                             [a["result"] for a in __import__("json").loads(run["applied"])])
        finally:
            p.shutdown()
    assert results["manual"] == results["scheduled"]
    assert results["manual"][0] == [("Uses neovim", "prefs/editor")]


# -- step 1: observation derivation (#101) --------------------------------------

OBS = {"observations": [{"kind": "statement", "speaker": "user", "text": "Switched to neovim", "derived_from": ["ep-1"]}]}


def test_the_default_step_derives_observations_through_the_provider_store(provider, ctx):
    _seed(provider)
    ctx.llm.script(OBS)
    out = maintenance.run_maintenance_pass(ctx, provider, observations=None)
    step = out["steps"][0]
    assert step["status"] == "completed" and step["created"] == 1 and step["run_id"]
    rows = provider.store.run("MATCH (o:Observation) RETURN o.text AS t, o.origin AS origin")
    assert rows == [{"t": "Switched to neovim", "origin": "dream"}]
    (run,) = provider.store.run("MATCH (r:DreamRun {id: $id}) RETURN r.task AS task, r.mode AS mode", id=step["run_id"])
    assert run["task"] == TASK and run["mode"] == dream.OBSERVATION_RUN_MODE


def test_rollback_reverts_the_observations_a_maintenance_run_derived(provider, ctx):
    _seed(provider)
    ctx.llm.script(OBS)
    step = maintenance.run_maintenance_pass(ctx, provider, observations=None)["steps"][0]
    (row,) = provider.store.run("MATCH (o:Observation) RETURN o.runId AS run")
    assert row["run"] == step["run_id"], "an observation carries the run that derived it"
    out = dream.rollback_run(provider.store, step["run_id"])
    assert len(out["closed"]) == 1
    assert provider.store.run("MATCH (o:Observation) WHERE o.closedAt IS NULL RETURN o.id AS id") == []
    assert provider.store.run("MATCH (r:DreamRun {id: $id}) RETURN r.rolledBackAt AS at", id=step["run_id"])[0]["at"]


def test_the_step_refuses_on_an_unset_slot_before_any_call_and_marks_observations_stale(provider):
    ctx = _new_ctx()
    ctx.host_config["auxiliary"].pop("relatedb_consolidation")
    _seed(provider)
    out = maintenance.run_maintenance_pass(ctx, provider)
    assert out["steps"][0]["status"] == "refused" and ctx.llm.calls == []
    assert provider.store.run("MATCH (o:Observation) RETURN o.id AS id") == []
    assert out["steps"][1]["observations_stale"] is True


def test_strict_mode_refuses_the_step_when_a_fallback_chain_is_configured(tmp_path, monkeypatch):
    p = _make_provider(tmp_path, monkeypatch)
    monkeypatch.setenv("RELATEDB_DREAM_FALLBACK", "refuse")
    p.shutdown()
    p = _make_provider(tmp_path, monkeypatch)
    try:
        ctx = _new_ctx()
        ctx.host_config["auxiliary"]["relatedb_consolidation"]["fallback_chain"] = [
            {"provider": "other", "model": "m"}
        ]
        _seed(p)
        step = maintenance.derive_observations_step(ctx, p)
        assert step["status"] == "refused" and step["reason"] == "fallback_configured" and ctx.llm.calls == []
    finally:
        p.shutdown()


def test_a_failed_derivation_is_recorded_once_and_marks_observations_stale(provider, ctx):
    _seed(provider)
    ctx.llm.script({"observations": "not a list"})
    ctx.llm.script(ANSWER)
    out = maintenance.run_maintenance_pass(ctx, provider)
    assert out["steps"][0]["status"] == "failed" and out["steps"][1]["observations_stale"] is True
    failed = provider.store.run("MATCH (r:DreamRun) WHERE r.outcome = 'failed' RETURN r.id AS id")
    assert len(failed) == 1


def test_observation_step_off_makes_no_derivation_call(tmp_path, monkeypatch, ctx):
    p = _make_provider(tmp_path, monkeypatch, observations="0")
    try:
        _seed(p)
        ctx.llm.script(ANSWER)
        out = maintenance.run_maintenance_pass(ctx, p)
        assert out["steps"][0]["status"] == "skipped" and len(ctx.llm.calls) == 1
    finally:
        p.shutdown()


def test_the_scheduled_step_moves_past_episodes_it_already_read(tmp_path, monkeypatch, ctx):
    monkeypatch.setenv("RELATEDB_DREAM_BATCH_SIZE", "1")
    p = _make_provider(tmp_path, monkeypatch, corrections="0", apply="0")
    try:
        _seed(p)
        p.store.record_episode(episode_id="ep-2", session="s", kind="message", at="2026-03-01T11:00:00Z", text="I like tea")
        for cited, text in (("ep-1", "Switched to neovim"), ("ep-2", "Likes tea")):
            ctx.llm.script({"observations": [{"kind": "statement", "speaker": "user", "text": text, "derived_from": [cited]}]})
            assert maintenance.run_maintenance_pass(ctx, p)["steps"][0]["created"] == 1
        assert [__import__("json").loads(c.input[0]["text"])["id"] for c in ctx.llm.calls if c.input][:2] == ["ep-1", "ep-2"]
        assert maintenance.run_maintenance_pass(ctx, p)["steps"][0]["status"] == "skipped"
        assert len(ctx.llm.calls) == 2
    finally:
        p.shutdown()


# -- the model sees the stored facts a correction may cite (#163) -------------------


def _input_items(call):
    import json

    return [json.loads(b["text"]) for b in call.input]


def test_a_correction_names_a_stored_fact_it_read_in_the_input_and_supersedes_it(provider_no_obs, ctx):
    import json

    _seed(provider_no_obs)
    provider_no_obs.store.record_fact(  # another open fact, in another slot, that the correction must not touch
        fact_id="f-other", text="Lives in Lund", slot="prefs/city", valid_from=T0, recorded_at=T0, episode_id="ep-1",
        embedding=provider_no_obs.embedder.embed_one("Lives in Lund"),
    )
    dream.register(ctx, provider_no_obs)
    real = ctx.llm.complete_structured

    def model(**kwargs):
        items = [json.loads(b["text"]) for b in kwargs["input"]]
        target = next(i for i in items if i["type"] == "stored_fact" and "vim" in i["text"])
        episode = next(i for i in items if i["type"] == "episode")
        ctx.llm.script({"proposals": [{
            "kind": "correction", "text": "Uses neovim", "source_episodes": [episode["id"]],
            "corrects": [target["id"]], "certainty": "clear",
        }]})
        return real(**kwargs)

    ctx.llm.complete_structured = model
    assert ctx.fire_idle_task(TASK).startswith("completed")
    assert _open_facts(provider_no_obs) == [("Lives in Lund", "prefs/city"), ("Uses neovim", "prefs/editor")]
    closed = provider_no_obs.store.run("MATCH (f:Fact {id: 'f0'}) RETURN f.closedAt AS c, f.text AS t")
    assert closed[0]["c"] is not None and closed[0]["t"] == "Uses vim", "the old version is kept and closed"


def test_the_input_holds_the_episodes_then_only_the_open_stored_facts(provider_no_obs, ctx):
    _seed(provider_no_obs)
    store = provider_no_obs.store
    store.record_fact(
        fact_id="f-old", text="Uses nano", slot="prefs/old", valid_from=T0, recorded_at=T0, episode_id="ep-1",
        embedding=provider_no_obs.embedder.embed_one("Uses nano"),
    )
    store.close_fact(fact_id="f-old", valid_to=T0, closed_at=T0)
    dream.register(ctx, provider_no_obs)
    ctx.llm.script({"proposals": []})
    ctx.fire_idle_task(TASK)
    items = _input_items(ctx.llm.calls[0])
    assert [(i["type"], i["id"]) for i in items] == [("episode", "ep-1"), ("stored_fact", "f0")]
    assert items[1] == {"id": "f0", "type": "stored_fact", "slot": "prefs/editor", "text": "Uses vim"}


def test_a_correction_that_cites_an_episode_id_is_still_rejected_as_source_missing(provider_no_obs, ctx):
    _seed(provider_no_obs)
    dream.register(ctx, provider_no_obs)
    ctx.llm.script({"proposals": [{
        "kind": "correction", "text": "Uses neovim", "source_episodes": ["ep-1"], "corrects": ["ep-1"], "certainty": "clear",
    }]})
    ctx.fire_idle_task(TASK)
    assert _open_facts(provider_no_obs) == [("Uses vim", "prefs/editor")]
    (rejected,) = provider_no_obs.store.run("MATCH (r:DreamRun) RETURN r.rejected AS r")
    assert "source_missing" in rejected["r"]


def test_the_stored_facts_in_the_input_are_capped_and_masked(provider_no_obs, ctx, monkeypatch):
    _seed(provider_no_obs)
    store = provider_no_obs.store
    key = "sk-" + "a1b2c3d4" * 4  # built here so no key-shaped literal sits in the source
    store.record_fact(
        fact_id="f-key", text=f"The key is {key}", slot="secrets/key", valid_from=T0,
        recorded_at="2026-03-02T00:00:00Z", episode_id="ep-1", embedding=provider_no_obs.embedder.embed_one("key"),
    )
    monkeypatch.setattr(dream, "STORED_FACT_LIMIT", 1)
    dream.register(ctx, provider_no_obs)
    ctx.llm.script({"proposals": []})
    ctx.fire_idle_task(TASK)
    facts = [i for i in _input_items(ctx.llm.calls[0]) if i["type"] == "stored_fact"]
    assert [f["id"] for f in facts] == ["f-key"], "the newest open fact only"
    assert key not in facts[0]["text"] and "[MASKED]" in facts[0]["text"]
