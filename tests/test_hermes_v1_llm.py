"""The idle tasks on a Hermes v1.0.0 context (#121): no ``ctx.llm``, text-only input blocks."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from relatedb_memory import llm_compat, maintenance, patterns, scoped
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider

sys.path.insert(0, str(Path(__file__).parent / "e2e"))
from dream_support import FakePluginContext  # noqa: E402

T0 = "2026-03-01T10:00:00Z"


class StrictLlm:
    """``PluginLlm._normalize_input_block``: only dict ``text`` (str) and ``image`` blocks."""

    def __init__(self, inner):
        self.inner = inner
        self.blocks: list = []

    def complete_structured(self, **kwargs):
        inputs = kwargs.get("input")
        assert isinstance(inputs, (list, tuple)), "input must be a sequence of blocks"
        for block in inputs:
            if not isinstance(block, dict):
                raise ValueError(f"Unsupported input block: {type(block).__name__}")
            kind = block.get("type")
            if kind == "text":
                if not isinstance(block.get("text"), str):
                    raise ValueError("text input block requires 'text' string")
            elif kind != "image":
                raise ValueError(f"Unknown input block type: {kind!r}")
            self.blocks.append(block)
        return self.inner.complete_structured(**kwargs)


class _RealContext:
    def __init__(self, llm):
        self.llm = llm


class HermesV1Collector:
    """``plugins.memory._ProviderCollector``: ``register_*`` forwarded, no ``llm``, ``_plugin_context()``."""

    def __init__(self):
        self.real = FakePluginContext()
        self.real.host_config["auxiliary"]["relatedb_consolidation"] = {"provider": "dream-cloud", "model": "dream-small"}
        self.strict = StrictLlm(self.real.llm)
        self._context = _RealContext(self.strict)

    def _plugin_context(self):
        return self._context

    def script(self, answer):
        self.real.llm.script(answer)

    def __getattr__(self, attr):
        if attr.startswith("register_") or attr in {"host_config", "resolve_task", "effective_task_config"}:
            return getattr(self.real, attr)
        raise AttributeError(attr)


@pytest.fixture
def ctx():
    return HermesV1Collector()


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.setenv("RELATEDB_DREAM", "1")
    monkeypatch.setenv("RELATEDB_DREAM_PATTERNS", "1")
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=4))
    yield p
    p.shutdown()


def _episode(provider, name, text=None):
    provider.store.record_episode(episode_id=name, session="s", kind="message", at=T0, text=text or f"chat {name}")


def _ids(ctx):
    return [json.loads(b["text"])["id"] for b in ctx.strict.blocks]


def test_the_collector_has_no_llm_attribute(ctx):
    with pytest.raises(AttributeError):
        ctx.llm
    assert llm_compat.get_llm(ctx) is ctx.strict


def test_a_host_with_a_direct_llm_is_used_as_is():
    sentinel = object()
    assert llm_compat.get_llm(_RealContext(sentinel)) is sentinel


def test_a_context_with_no_llm_at_all_raises():
    with pytest.raises(AttributeError):
        llm_compat.get_llm(object())


def test_text_blocks_carry_id_type_and_text():
    (block,) = llm_compat.text_blocks([{"id": "e1", "type": "episode", "text": "héllo"}])
    assert block["type"] == "text"
    assert json.loads(block["text"]) == {"id": "e1", "type": "episode", "text": "héllo"}


def test_scoped_pass_on_hermes_v1(provider, ctx):
    _episode(provider, "ep-1", "We chose Postgres")
    ctx.script({"observations": [{"scope": "a", "kind": "decision", "topic": "db", "text": "Use PG"}]})
    out = scoped.run_scoped_pass(ctx, provider)
    assert out["outcome"] == "completed", out
    assert _ids(ctx) == ["ep-1"]


def test_maintenance_pass_on_hermes_v1(provider, ctx):
    _episode(provider, "ep-1", "I switched to neovim")
    provider.store.record_fact(
        fact_id="f0", text="Uses vim", slot="prefs/editor", valid_from=T0, recorded_at=T0, episode_id="ep-1",
        embedding=provider.embedder.embed_one("Uses vim"),
    )
    ctx.script({"observations": []})  # step 1, then step 2
    ctx.script({"proposals": []})
    out = maintenance.run_maintenance_pass(ctx, provider)
    assert [s["status"] for s in out["steps"]] == ["completed", "completed"], out
    kinds = {json.loads(b["text"]).get("type") for b in ctx.strict.blocks}
    assert "episode" in kinds
    assert "ep-1" in _ids(ctx)


def test_pattern_pass_on_hermes_v1(provider, ctx):
    for i in (1, 2, 3):
        _episode(provider, f"ep-{i}")
        provider.store.record_observation(
            observation_id=f"o{i}", text=f"observation o{i}", kind="statement", speaker="user", sources=[f"ep-{i}"],
            episodes=[f"ep-{i}"], recorded_at=T0, embedding=provider.embedder.embed_one(f"observation o{i}"),
        )
    ctx.script({"patterns": [], "retire": []})
    out = patterns.run_pattern_pass(ctx, provider)
    assert out["outcome"] == "completed", out
    assert _ids(ctx) == ["o1", "o2", "o3"]


# -- both idle tasks end to end, and the dry run (#122) --------------------------------------------

SCOPED = "relatedb-dream"
MAINTENANCE = "relatedb-dream-maintenance"
OBSERVATION = {
    "observations": [
        {"kind": "statement", "speaker": "user", "text": "Likes neovim", "derived_from": ["ep-1"]},
    ]
}
DECISION = {"observations": [{"scope": "a", "kind": "decision", "topic": "db", "text": "Use PG"}]}
CORRECTION = {
    "proposals": [
        {"kind": "correction", "text": "Uses neovim", "source_episodes": ["ep-1"], "corrects": ["f0"], "certainty": "clear"},
    ]
}


def _seed(provider):
    _episode(provider, "ep-1", "I switched to neovim")
    provider.store.record_fact(
        fact_id="f0", text="Uses vim", slot="prefs/editor", valid_from=T0, recorded_at=T0, episode_id="ep-1",
        embedding=provider.embedder.embed_one("Uses vim"),
    )


def _snapshot(provider):
    run = provider.store.run
    return {
        "facts": run("MATCH (f:Fact) RETURN f.id AS id, f.text AS text, f.validTo AS vt ORDER BY f.id"),
        "held": run("MATCH (h:HeldBack) RETURN h.id AS id"),
        "proposals": run("MATCH (p:ProfileProposal) RETURN p.id AS id"),
        # The scoped and observation passes read PROCESSED as their checkpoint; the lifecycle uses the property.
        "processed": run(
            "MATCH (r:DreamRun)-[:PROCESSED]->(ep:Episode) WHERE r.mode <> 'maintenance' RETURN ep.id AS id"
        ),
        "checkpoints": run("MATCH (r:DreamRun) WHERE r.checkpointAfter IS NOT NULL RETURN r.id AS id"),
    }


def _runs(provider):
    return provider.store.run("MATCH (r:DreamRun) RETURN r.mode AS mode, r.dryRun AS dry, r.outcome AS outcome ORDER BY r.mode")


def test_idle_dry_run_switch(monkeypatch):
    from relatedb_memory import dream

    monkeypatch.delenv("RELATEDB_DREAM_DRY_RUN", raising=False)
    assert dream.idle_dry_run() is False
    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv("RELATEDB_DREAM_DRY_RUN", value)
        assert dream.idle_dry_run() is True
    monkeypatch.setenv("RELATEDB_DREAM_DRY_RUN", "0")
    assert dream.idle_dry_run() is False


def test_both_idle_tasks_write_on_hermes_v1(provider, ctx, monkeypatch):
    from relatedb_memory import dream

    monkeypatch.delenv("RELATEDB_DREAM_DRY_RUN", raising=False)
    _seed(provider)
    dream.register(ctx, provider)
    ctx.script(DECISION)
    assert ctx.real.fire_idle_task(SCOPED).startswith("completed")
    ctx.script(OBSERVATION)
    ctx.script(CORRECTION)
    assert ctx.real.fire_idle_task(MAINTENANCE).startswith("completed")
    texts = {r["text"] for r in _snapshot(provider)["facts"]}
    assert {"Use PG", "Likes neovim", "Uses neovim"} <= texts


def test_both_idle_tasks_dry_run_on_hermes_v1_write_nothing(provider, ctx, monkeypatch):
    from relatedb_memory import dream

    monkeypatch.setenv("RELATEDB_DREAM_DRY_RUN", "1")
    _seed(provider)
    before = _snapshot(provider)
    dream.register(ctx, provider)
    ctx.script(DECISION)
    scoped_report = ctx.real.fire_idle_task(SCOPED)
    ctx.script(OBSERVATION)
    ctx.script(CORRECTION)
    maintenance_report = ctx.real.fire_idle_task(MAINTENANCE)
    assert scoped_report.startswith("completed") and "wrote nothing" in scoped_report
    assert maintenance_report.startswith("completed")
    assert _snapshot(provider) == before  # no fact, observation, proposal, held-back item or checkpoint
    runs = _runs(provider)
    assert len(runs) == 3 and all(r["dry"] is True for r in runs), runs
    assert [r["mode"] for r in runs] == ["maintenance", "observations", "scoped"]
    assert ctx.strict.blocks, "the model was called through the Hermes v1 llm"
    # The dry run did not move the checkpoint, so a real pass reads the same episode again.
    monkeypatch.delenv("RELATEDB_DREAM_DRY_RUN")
    ctx.script(DECISION)
    assert ctx.real.fire_idle_task(SCOPED).startswith("completed")
    assert "Use PG" in {r["text"] for r in _snapshot(provider)["facts"]}


def test_dry_run_scoped_pass_reports_what_would_be_proposed(provider, ctx):
    _episode(provider, "ep-1", "We chose Postgres")
    ctx.script(DECISION)
    out = scoped.run_scoped_pass(ctx, provider, dry_run=True)
    assert out["dry_run"] is True
    assert [a["result"] for a in out["applied"]] == ["would_create"]
    assert _snapshot(provider)["facts"] == []


def _host_builds_context(monkeypatch, ctx):
    import cli

    class RealPluginContext:  # what ``_ProviderCollector._plugin_context()`` builds: the full surface, with ``llm``
        llm = ctx.strict

        def __getattr__(self, attr):
            return getattr(ctx, attr)

    monkeypatch.setattr(cli, "_hermes_context", lambda: RealPluginContext())


def test_cli_dry_run_builds_the_context_when_the_host_passes_none(provider, ctx, monkeypatch, capsys):
    import cli

    _episode(provider, "ep-1", "We chose Postgres")
    ctx.script(DECISION)
    _host_builds_context(monkeypatch, ctx)
    code = cli.main(["dream", "--dry-run"], provider=provider)  # no ctx, as `hermes relatedb-memory dream` gets
    assert code == 0, capsys.readouterr()
    assert _snapshot(provider)["facts"] == []
    # The default is the scoped pass that the `relatedb-dream` idle task runs, not the ADR-0009 lifecycle (#134).
    assert [(r["mode"], r["dry"]) for r in _runs(provider)] == [("scoped", True)]


def test_cli_dream_fails_with_guidance_when_no_context_can_be_built(provider, monkeypatch, capsys):
    import cli

    monkeypatch.setattr(cli, "_hermes_context", lambda: None)
    assert cli.main(["dream", "--dry-run"], provider=provider) == 1
    assert "RELATEDB_DREAM_DRY_RUN" in capsys.readouterr().err


def test_dry_run_scoped_pass_writes_no_profile_proposal(provider, ctx):
    _episode(provider, "ep-1", "Keep answers short")
    ctx.script({"observations": [{"scope": None, "kind": "preference", "topic": "style", "text": "Prefers concise answers"}]})
    out = scoped.run_scoped_pass(ctx, provider, dry_run=True)
    assert out["outcome"] == "completed", out
    assert [a["result"] for a in out["applied"]] == ["would_create"]
    assert _snapshot(provider)["proposals"] == []


# -- the command runs the scheduled tasks, dry runs included (#134) ----------------------------------


def _pattern_seed(provider):
    for i in (1, 2, 3):
        _episode(provider, f"ep-{i}")
        provider.store.record_observation(
            observation_id=f"o{i}", text=f"observation o{i}", kind="statement", speaker="user", sources=[f"ep-{i}"],
            episodes=[f"ep-{i}"], recorded_at=T0, embedding=provider.embedder.embed_one(f"observation o{i}"),
        )


PATTERN = {
    "patterns": [{"scope": None, "topic": "answer-order", "text": "Tends to want the plan before code", "evidence": ["o1", "o2", "o3"]}],
    "retire": [],
}

#: task name -> (idle task, seed, answers the model gives, modes of the DreamRuns it records)
TASK_CASES = {
    "scoped": (SCOPED, lambda p: _episode(p, "ep-1", "We chose Postgres"), [DECISION], ["scoped"]),
    "maintenance": (MAINTENANCE, _seed, [OBSERVATION, CORRECTION], ["maintenance", "observations"]),
    "patterns": ("relatedb-dream-patterns", _pattern_seed, [PATTERN], ["patterns"]),
}


def _dream_runs(provider):
    rows = provider.store.run(
        "MATCH (r:DreamRun) RETURN r.mode AS mode, r.dryRun AS dry, r.outcome AS outcome, r.proposals AS proposals, "
        "r.applied AS applied ORDER BY r.mode"
    )
    return [{**r, "applied": json.loads(r["applied"]), "proposals": json.loads(r["proposals"])} for r in rows]


def _stable(runs):
    """What two runs of the same task over the same store must agree on."""
    return [(r["mode"], r["dry"], r["outcome"], r["proposals"], [a.get("result") for a in r["applied"]]) for r in runs]


@pytest.mark.parametrize("task", sorted(TASK_CASES))
def test_cli_dry_run_and_idle_dry_run_of_a_task_record_the_same_run(provider, ctx, monkeypatch, task):
    import cli
    from relatedb_memory import dream

    idle_name, seed, answers, modes = TASK_CASES[task]
    seed(provider)
    before = _snapshot(provider)
    _host_builds_context(monkeypatch, ctx)

    for answer in answers:
        ctx.script(answer)
    assert cli.main(["dream", "--task", task, "--dry-run"], provider=provider) == 0
    from_cli = _dream_runs(provider)

    monkeypatch.setenv("RELATEDB_DREAM_DRY_RUN", "1")
    dream.register(ctx, provider)
    for answer in answers:
        ctx.script(answer)
    assert ctx.real.fire_idle_task(idle_name).startswith("completed")
    runs = provider.store.run("MATCH (r:DreamRun) RETURN r.id AS id")
    assert len(runs) == 2 * len(modes)
    assert sorted(r["mode"] for r in from_cli) == sorted(modes)
    assert all(r["dry"] is True for r in _dream_runs(provider))
    both = _dream_runs(provider)
    half = len(both) // 2
    # Same store, same model answer: the CLI run and the idle-task run record the same mode and proposals.
    assert _stable(both[0::2]) == _stable(both[1::2]) and len(from_cli) == half
    assert _snapshot(provider) == before


def test_pattern_dry_run_calls_the_model_records_a_dry_run_and_writes_nothing_else(provider, ctx):
    _pattern_seed(provider)
    before = _snapshot(provider)
    patterns_before = provider.dream_patterns(include_closed=True)
    ctx.script(PATTERN)
    out = patterns.run_pattern_pass(ctx, provider, dry_run=True)
    assert out["outcome"] == "completed" and out["dry_run"] is True, out
    assert [a["result"] for a in out["applied"]] == ["would_create"]
    assert ctx.strict.blocks, "the model was called"
    assert provider.dream_patterns(include_closed=True) == patterns_before == []
    assert _snapshot(provider) == before
    assert [(r["mode"], r["dry"]) for r in _runs(provider)] == [("patterns", True)]
    # A real run afterwards sees the same input and writes the pattern.
    ctx.script(PATTERN)
    assert patterns.run_pattern_pass(ctx, provider)["outcome"] == "completed"
    assert len(provider.dream_patterns()) == 1


def test_pattern_dry_run_does_not_refresh_or_close_an_existing_pattern(provider, ctx):
    _pattern_seed(provider)
    ctx.script(PATTERN)
    patterns.run_pattern_pass(ctx, provider)
    provider.store.submit(lambda conn: conn.execute("MATCH (o:Observation {id: 'o3'}) SET o.closedAt = $t", {"t": T0}))
    before = provider.dream_patterns(include_closed=True)
    ctx.script({"patterns": [], "retire": []})
    out = patterns.run_pattern_pass(ctx, provider, dry_run=True)
    assert out["outcome"] == "completed", out
    assert provider.dream_patterns(include_closed=True) == before  # support below the minimum would close it on a real run


def test_the_pattern_idle_task_dry_runs_instead_of_skipping(provider, ctx, monkeypatch):
    from relatedb_memory import dream

    monkeypatch.setenv("RELATEDB_DREAM_DRY_RUN", "1")
    _pattern_seed(provider)
    dream.register(ctx, provider)
    ctx.script(PATTERN)
    report = ctx.real.fire_idle_task("relatedb-dream-patterns")
    assert report.startswith("completed") and "wrote nothing" in report
    assert provider.dream_patterns(include_closed=True) == []
    assert [(r["mode"], r["dry"]) for r in _runs(provider)] == [("patterns", True)]


def test_cli_task_choice_runs_each_scheduled_task_for_real(provider, ctx, monkeypatch):
    import cli

    _host_builds_context(monkeypatch, ctx)
    _pattern_seed(provider)
    ctx.script(PATTERN)
    assert cli.main(["dream", "--task", "patterns"], provider=provider) == 0
    assert len(provider.dream_patterns()) == 1
    assert [(r["mode"], r["dry"]) for r in _runs(provider)] == [("patterns", False)]


def test_cli_refuses_a_task_that_is_switched_off(provider, ctx, monkeypatch, capsys):
    import cli

    _host_builds_context(monkeypatch, ctx)
    monkeypatch.setenv("RELATEDB_DREAM_PATTERNS", "0")
    provider.initialize("s2", hermes_home=str(provider.config.hermes_home), embedder=provider.embedder)
    assert cli.main(["dream", "--task", "patterns", "--dry-run"], provider=provider) == 1
    assert "Pattern inference is off" in capsys.readouterr().err
    assert _runs(provider) == []


def test_cli_dream_help_names_each_task(capsys):
    import cli

    with pytest.raises(SystemExit):
        cli.main(["dream", "--help"])
    out = capsys.readouterr().out
    assert all(name in out for name in ("scoped", "maintenance", "patterns", "relatedb-dream-patterns"))
