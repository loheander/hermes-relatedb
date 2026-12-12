"""Acceptance scenarios for Dream Mode strict route mode (#76, ADR-0016).

The scenarios live in ``features/dream_strict_route.feature``. The steps drive the
public seams only: the fake Hermes plugin context (``dream_support``), the CLI and
the store. The fake models the Hermes v1.0.0 plugin hooks: its classifier consults
``transform_api_error_classification`` hooks, a verdict with ``should_fallback``
false skips every fallback rung, and ``pre_auxiliary_call`` fires once per physical
request. ``relatedb_memory.strict.hermes_api`` is pointed at that fake host, as it
would import the real one inside Hermes.

Contract pinned here, on top of ``test_e2e_dream_model_routing``:

- ``dream_fallback`` (``RELATEDB_DREAM_FALLBACK``) is ``allow`` or ``refuse``.
- With ``refuse`` a run refuses (outcome ``refused``, no request) when the slot has
  a ``fallback_chain`` or when the guard's self-test fails; the message names the
  slot and the reason.
- A run answered by another model, or whose request reached another base URL, is
  recorded as ``failed`` with ``reason`` ``route_violated`` and reported as a
  possible leak; nothing is applied.
- ``dream --status`` shows ``fallback_mode`` and, with ``refuse``, ``guarantee``
  (``upstream_opt_out``, ``guard`` or ``none``) and the last run's ``reason``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from dream_support import InternalServerError, ProviderTimeout

scenarios("features/dream_strict_route.feature")

SLOT = "relatedb_consolidation"
PROPOSAL = {"proposals": [{"summary": "Note a preference", "episodes": ["ep-1"]}]}
ACTIVE_NODES = "MATCH (n) WHERE NOT n:DreamRun RETURN labels(n) AS l, properties(n) AS p"
CHECKPOINT = (
    "MATCH (r:DreamRun) WHERE r.dryRun = false AND r.outcome = 'completed' "
    "RETURN r.checkpointAfter AS c ORDER BY r.startedAt"
)
RUN_PROPERTIES = "MATCH (r:DreamRun) RETURN properties(r) AS p ORDER BY r.startedAt"


@pytest.fixture
def world(tmp_path, monkeypatch, fake_ctx):
    from relatedb_memory import strict

    home = tmp_path / "hermes_home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("RELATEDB_DREAM", "true")
    monkeypatch.delenv("RELATEDB_DREAM_FALLBACK", raising=False)
    host = fake_ctx.host
    api = strict.HermesApi(host.has_hook, host.get_plugin_error_classification, host.classify_api_error,
                           host.safe_worker_enabled, host.main_fallback_opt_out)
    monkeypatch.setattr(strict, "hermes_api", lambda: api)
    return SimpleNamespace(ctx=fake_ctx, monkeypatch=monkeypatch, store_dir=tmp_path / "memory", exit_code=None,
                           stdout="", stderr="", active_before=None, chat=("chat-cloud", "chat-premium"))


def _store(world):
    from relatedb_memory.config import RelateDBConfig
    from relatedb_memory.store import RelateStore

    cfg = RelateDBConfig(hermes_home=world.store_dir.parent, db_path=world.store_dir, snapshot_format="json")
    return RelateStore.open(cfg, embedding_dim=4)


def _active_memory(world):
    with _store(world) as store:
        nodes = sorted(json.dumps([row["l"], row["p"]], sort_keys=True, default=str) for row in store.run(ACTIVE_NODES))
        checkpoints = [row["c"] for row in store.run(CHECKPOINT)]
    return nodes, (checkpoints[-1] if checkpoints else None)


def _runs(world):
    with _store(world) as store:
        return [row["p"] for row in store.run(RUN_PROPERTIES)]


def _slot_block(world):
    return world.ctx.host_config["auxiliary"].setdefault(SLOT, {})


def _slot_route(world):
    resolved = world.ctx.resolve_task(SLOT)
    return resolved.provider, resolved.model


def _run_cli(world, capsys, *argv):
    import cli

    world.exit_code = cli.main(["dream", "--task", "lifecycle", "--path", str(world.store_dir), *argv], ctx=world.ctx)
    captured = capsys.readouterr()
    world.stdout, world.stderr = captured.out, captured.err


def _status(world, capsys):
    _run_cli(world, capsys, "--status")
    assert world.exit_code == 0, world.stderr
    return json.loads(world.stdout)


# -- Given --------------------------------------------------------------------


@given("a Dream Mode plugin context with the relatedb-memory plugin registered")
def plugin_registered(world):
    from relatedb_memory import dream

    dream.register(world.ctx)
    assert SLOT in world.ctx.aux_tasks


@given("a memory store with these episodes, oldest first:")
def store_with_episodes(world, datatable):
    with _store(world) as store:
        for index, (episode_id, text) in enumerate(datatable[1:]):
            store.record_episode(episode_id=episode_id, session="s1", kind="message",
                                 at=f"2026-03-0{index + 1}T00:00:00Z", text=text, mentions=["ada"])
    world.active_before = _active_memory(world)


@given(parsers.parse('the Hermes chat model is "{model}" from provider "{provider}"'))
def chat_model(world, model, provider):
    world.chat = (provider, model)
    world.ctx.host_config["model"] = {"provider": provider, "default": model}


@given(parsers.parse('the consolidation slot resolves to model "{model}" from provider "{provider}"'))
def slot_resolves(world, model, provider):
    _slot_block(world).update(provider=provider, model=model)


@given(parsers.parse('the consolidation slot has base URL "{url}"'))
def slot_base_url(world, url):
    _slot_block(world)["base_url"] = url


@given(parsers.parse('dream_fallback is "{mode}"'))
def dream_fallback(world, mode):
    world.monkeypatch.setenv("RELATEDB_DREAM_FALLBACK", mode)


@given(parsers.parse('a fallback model "{model}" from provider "{provider}" is configured for the consolidation slot'))
def slot_has_fallback(world, model, provider):
    _slot_block(world).setdefault("fallback_chain", []).append({"provider": provider, "model": model})


@given(parsers.parse('the slot model always fails with "{message}"'))
def slot_model_always_fails(world, message):
    world.ctx.llm.route_fails(*_slot_route(world), InternalServerError(message))


@given("the slot model times out once and then returns one valid proposal")
def slot_model_times_out_once(world):
    world.ctx.llm.route_fails(*_slot_route(world), ProviderTimeout("timed out"), times=1)
    world.ctx.llm.script(PROPOSAL)


@given("the model returns one valid proposal")
def model_returns_proposal(world):
    world.ctx.llm.script(PROPOSAL)


@given(parsers.parse('the model answers as model "{model}" from provider "{provider}"'))
def model_answers_as(world, model, provider):
    world.ctx.llm.script(PROPOSAL, provider=provider, model=model)


@given(parsers.parse('requests to the slot model reach base URL "{url}"'))
def slot_reaches_url(world, url):
    world.ctx.llm.serve_from(*_slot_route(world), url)


@given("another plugin classifies every API error as allowing fallback")
def other_plugin_allows_fallback(world):
    world.ctx.register_hook("transform_api_error_classification",
                            lambda **kw: {"reason": "server_error", "should_fallback": True})


@given("Hermes runs in safe-worker mode")
def safe_worker_mode(world):
    world.ctx.host.safe_worker = True


# -- When ---------------------------------------------------------------------


@when("Dream Mode runs")
def run_dream(world, capsys):
    _run_cli(world, capsys)


# -- Then ---------------------------------------------------------------------


@then("the run succeeds")
def run_succeeds(world):
    assert world.exit_code == 0, world.stderr or world.stdout


@then("the run fails")
def run_fails(world):
    assert world.exit_code not in (None, 0)
    assert json.loads(world.stderr.strip().splitlines()[-1])["outcome"] == "failed"


@then(parsers.parse('the run is refused with a message naming the consolidation slot and "{reason}"'))
def run_refused(world, reason):
    assert world.exit_code not in (None, 0)
    summary = json.loads(world.stderr.strip().splitlines()[-1])
    assert summary["outcome"] == "refused"
    assert SLOT in summary["message"] and reason in summary["message"]


@then(parsers.parse("exactly {count:d} model requests were made"))
def model_request_count(world, count):
    assert len(world.ctx.llm.calls) == count


@then("every model request went to the slot model")
def requests_hit_slot_only(world):
    slot = _slot_route(world)
    assert world.ctx.llm.calls
    assert all((call.routed_provider, call.routed_model) == slot for call in world.ctx.llm.calls)


@then("active memory is unchanged")
def active_memory_unchanged(world):
    assert _active_memory(world) == world.active_before


@then(parsers.parse('a Dream run record is inspectable with outcome "{outcome}"'))
def run_record_outcome(world, outcome):
    runs = _runs(world)
    assert runs and runs[-1]["outcome"] == outcome


@then(parsers.parse('a Dream run record is inspectable with outcome "{outcome}" and reason "{reason}"'))
def run_record_outcome_reason(world, outcome, reason):
    runs = _runs(world)
    assert runs and (runs[-1]["outcome"], runs[-1].get("reason")) == (outcome, reason)


@then("the output reports a possible leak")
def output_reports_leak(world):
    output = (world.stdout + world.stderr).lower()
    assert "possible leak" in output and SLOT in output


@then(parsers.parse('the Dream run record names the answering provider "{provider}" and model "{model}"'))
def run_record_names_answering_model(world, provider, model):
    props = _runs(world)[-1]
    assert (props.get("provider"), props.get("model")) == (provider, model)


@then(parsers.parse('the Dream run record notes a fallback from the intended model "{model}"'))
def run_record_notes_fallback(world, model):
    props = _runs(world)[-1]
    assert props.get("fellBack") is True and props.get("intendedModel") == model
    assert "reason" not in props


@then("no strict route hook is registered")
def no_strict_hook(world):
    assert world.ctx.hooks == {}


@then(parsers.parse('Dream Mode status shows fallback mode "{mode}" with guarantee "{guarantee}"'))
def status_shows_guarantee(world, capsys, mode, guarantee):
    status = _status(world, capsys)
    assert (status["fallback_mode"], status["guarantee"]) == (mode, guarantee)


@then(parsers.parse('Dream Mode status shows fallback mode "{mode}" without a guarantee'))
def status_without_guarantee(world, capsys, mode):
    status = _status(world, capsys)
    assert status["fallback_mode"] == mode and "guarantee" not in status


@then(parsers.parse('Dream Mode status shows the last run reason "{reason}"'))
def status_shows_reason(world, capsys, reason):
    assert _status(world, capsys)["last_run"]["reason"] == reason
