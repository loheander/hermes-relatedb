"""Acceptance scenarios for the scheduled observation step (#101, ADR-0017, ADR-0011).

Drives ``dream.register(ctx, provider)`` and ``ctx.fire_idle_task("relatedb-dream-maintenance")``; the
pattern pass is the idle task ``relatedb-dream-patterns``. The model is scripted through ``fake_ctx``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pytest_bdd import given, scenarios, then, when

from relatedb_memory import dream
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider

scenarios("features/dream_scheduled_observations.feature")

DIM = 4
TASK = "relatedb-dream-maintenance"
OBSERVED = "Asks for the migration plan before any code"


@pytest.fixture
def world(tmp_path, monkeypatch, fake_ctx):
    monkeypatch.setenv("RELATEDB_DREAM_MAINTENANCE_CORRECTIONS", "0")  # isolate step 1
    monkeypatch.setenv("RELATEDB_DREAM_MAINTENANCE_APPLY", "0")
    state = SimpleNamespace(home=tmp_path, ctx=fake_ctx, monkeypatch=monkeypatch, provider=None, fired=None)
    yield state
    if state.provider is not None:
        state.provider.shutdown()


def _start(world, *, dream_on, slot):
    world.monkeypatch.setenv("RELATEDB_DREAM", "1" if dream_on else "0")
    world.monkeypatch.setenv("RELATEDB_DREAM_PATTERNS", "1")
    if slot:
        world.ctx.host_config["auxiliary"]["relatedb_consolidation"] = {"provider": "dream-cloud", "model": "dream-small"}
    provider = RelateDBMemoryProvider()
    provider.initialize("s", hermes_home=str(world.home), embedder=FakeEmbedder(dim=DIM))
    provider.store.record_episode(episode_id="ep-1", session="s", kind="message", at="2026-03-01T10:00:00Z",
                                  text="User: plan first, then code.")
    world.provider = provider
    dream.register(world.ctx, provider)


@given("Dream Mode is on with a chosen model slot and captured episodes")
def on_with_slot(world):
    _start(world, dream_on=True, slot=True)


@given("Dream Mode is on without a chosen model slot and with captured episodes")
def on_without_slot(world):
    _start(world, dream_on=True, slot=False)


@given("Dream Mode is off and there are captured episodes")
def off(world):
    _start(world, dream_on=False, slot=True)


@given("the LLM will propose one observation citing the first episode")
def script_one(world):
    world.ctx.llm.script({"observations": [
        {"kind": "statement", "speaker": "user", "text": OBSERVED, "derived_from": ["ep-1"]}]})


@when('the idle task "relatedb-dream-maintenance" fires')
def fire(world):
    world.fired = world.ctx.fire_idle_task(TASK)


@then("the observation is stored with a DreamRun tagged with the maintenance task")
def stored(world):
    assert world.fired.startswith("completed")
    rows = world.provider.store.run("MATCH (o:Observation) RETURN o.text AS text, o.origin AS origin")
    assert rows == [{"text": OBSERVED, "origin": "dream"}]
    (run,) = world.provider.store.run("MATCH (r:DreamRun) RETURN r.task AS task, r.outcome AS outcome")
    assert run == {"task": TASK, "outcome": "completed"}


@then("the pattern pass is shown the observation")
def pattern_sees_it(world):
    world.ctx.llm.script({"patterns": [], "retire": []})
    world.ctx.fire_idle_task("relatedb-dream-patterns")
    shown = world.ctx.llm.calls[-1].input
    assert [i["text"] for i in map(__import__("json").loads, (b["text"] for b in shown)) if i["type"] == "observation"] == [OBSERVED]


@then("no model call is made and no observation is stored")
def no_call(world):
    assert world.ctx.llm.calls == []
    assert world.provider.store.run("MATCH (o:Observation) RETURN o.id AS id") == []


@then("a refused DreamRun is recorded")
def refused(world):
    outcomes = {r["outcome"] for r in world.provider.store.run("MATCH (r:DreamRun) RETURN r.outcome AS outcome")}
    assert outcomes == {"refused"}


@then("no maintenance task is registered and no model call is made")
def nothing(world):
    assert TASK not in world.ctx.idle_tasks and world.ctx.llm.calls == []
