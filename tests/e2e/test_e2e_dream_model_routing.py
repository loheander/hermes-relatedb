"""Acceptance scenarios for Dream Mode model routing and transparency (#56).

The scenarios live in ``features/dream_model_routing.feature`` as
Given/When/Then text; this module binds each step to the public seams only:
the fake Hermes plugin context (``dream_support``), the CLI and the store.

The steps pin the contract the implementing story must satisfy (proposed in
ADR-0010, open to review together with the feature file)::

    relatedb_memory.dream.register(ctx)
      - registers the auxiliary task key ``relatedb_consolidation`` with
        ``ctx.register_auxiliary_task``
    cli.main(argv, ctx=ctx) -> int
      - dream [--path <store>] [--limit N] [--timeout SECONDS] [--retries N]
        (``--retries`` defaults to 0: Hermes already retries transient errors)
      - dream --dry-run [--path <store>]   (calls the model; applies nothing)
      - dream --status [--path <store>]
      ``ctx`` is the Hermes plugin context; Dream calls go through
      ``ctx.llm.complete_structured(..., task="relatedb_consolidation")``.
      The plugin reads the route without a call through ``ctx.resolve_task(SLOT)``.
    scheduled runs
      - ``dream.register(ctx)`` registers the idle task when the profile
        config has ``dream: true``; firing it runs the same lifecycle
    graph
      - every run, including refused and failed ones, is recorded as a
        ``(:DreamRun)`` node with ``outcome`` (``completed``, ``skipped``,
        ``failed``, ``refused``), ``dryRun`` and ``error`` (ADR-0009, ADR-0010)
      - a run that completed through a Hermes fallback also records ``fellBack``
        (true), the answering ``provider`` and ``model`` (``result.provider`` and
        ``result.model``) and the ``intendedModel`` of the slot

Simulation notes. The fake context models the user's Hermes config apart from
the plugin's registered defaults (``ctx.host_config``, Hermes v0.23.6, commit
a6d60eda). "The slot resolves to a model" writes ``provider`` and ``model`` into
``host_config["auxiliary"][SLOT]``. An unset slot has no block, which Hermes
treats as ``provider: auto``, answered by the chat model, so a plugin that does
not refuse it reaches the chat model and the scenario fails. A configured
fallback is an entry in that block's ``fallback_chain``. Failures are scripted
per route (``ctx.llm.route_fails``); the fake then applies the Hermes transient
retries and fallbacks, so ``ctx.llm.calls`` lists physical requests. A failing
slot model falls back to the chat model unless "Hermes has no fallback model
available" (the main provider is cleared, which Hermes treats as no implicit
fallback). "Active memory" is every node except ``(:DreamRun)`` plus the apply
checkpoint (the ``checkpointAfter`` of the last completed, non-dry run). The
batch is the ``--limit`` oldest episodes. Episodes are sent as ``input`` items
that are mappings with ``id`` and ``text`` keys.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from dream_support import BadRequestError, InternalServerError, LlmCall, ProviderTimeout, RateLimitError

scenarios("features/dream_model_routing.feature")

SLOT = "relatedb_consolidation"
CHAT_PROVIDER = "chat-cloud"
CHAT_MODEL = "chat-premium"
PROPOSAL = {"proposals": [{"summary": "Note a preference", "episodes": ["ep-1"]}]}
FACT_TEXT = "Ada works at Orchid Labs"
ACTIVE_NODES = "MATCH (n) WHERE NOT n:DreamRun RETURN labels(n) AS l, properties(n) AS p"
CHECKPOINT = (
    "MATCH (r:DreamRun) WHERE r.dryRun = false AND r.outcome = 'completed' "
    "RETURN r.checkpointAfter AS c ORDER BY r.startedAt"
)
RUNS = "MATCH (r:DreamRun) RETURN r.outcome AS outcome, r.dryRun AS dry_run, r.startedAt AS started ORDER BY r.startedAt"
RUN_PROPERTIES = "MATCH (r:DreamRun) RETURN properties(r) AS p ORDER BY r.startedAt"


@pytest.fixture
def world(tmp_path, monkeypatch, fake_ctx):
    # A profile of its own with Dream Mode on, so the scenarios never read the real ~/.hermes.
    home = tmp_path / "hermes_home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("RELATEDB_DREAM", "true")
    state = SimpleNamespace(
        ctx=fake_ctx,
        store_dir=tmp_path / "memory",
        exit_code=None,
        stdout="",
        stderr="",
        active_before=None,
        message="",
        chat=(CHAT_PROVIDER, CHAT_MODEL),
    )
    return state


def _store(world):
    from relatedb_memory.config import RelateDBConfig
    from relatedb_memory.store import RelateStore

    cfg = RelateDBConfig(hermes_home=world.store_dir.parent, db_path=world.store_dir, snapshot_format="json")
    return RelateStore.open(cfg, embedding_dim=4)


def _active_memory(world):
    """Open facts, profile proposals and the apply checkpoint; DreamRun audit records are ignored."""
    with _store(world) as store:
        nodes = sorted(json.dumps([row["l"], row["p"]], sort_keys=True, default=str) for row in store.run(ACTIVE_NODES))
        checkpoints = [row["c"] for row in store.run(CHECKPOINT)]
    return nodes, (checkpoints[-1] if checkpoints else None)


def _dream_runs(world):
    with _store(world) as store:
        return store.run(RUNS)


def _last_run_properties(world):
    with _store(world) as store:
        rows = store.run(RUN_PROPERTIES)
    assert rows, "no DreamRun node was written"
    return rows[-1]["p"]


def _slot_block(world):
    return world.ctx.host_config["auxiliary"].setdefault(SLOT, {})


def _slot_route(world):
    resolved = world.ctx.resolve_task(SLOT)
    return resolved.provider, resolved.model


def _refusal_output(world) -> str:
    return " ".join(str(part) for part in (world.stdout, world.stderr, world.message)).lower()


def _run_cli(world, capsys, *argv):
    import cli

    world.exit_code = cli.main(["dream", "--task", "lifecycle", "--path", str(world.store_dir), *argv], ctx=world.ctx)
    captured = capsys.readouterr()
    world.stdout, world.stderr = captured.out, captured.err


def _all_text(call: LlmCall) -> str:
    return json.dumps([call.instructions, call.system_prompt, list(call.input)], default=str)


# -- Given --------------------------------------------------------------------


@given("a Dream Mode plugin context with the relatedb-memory plugin registered")
def plugin_registered(world):
    from relatedb_memory import dream

    dream.register(world.ctx)
    assert SLOT in world.ctx.aux_tasks


@given("a memory store with these episodes, oldest first:")
def store_with_episodes(world, datatable):
    rows = datatable[1:]
    world.episode_texts = {episode_id: text for episode_id, text in rows}
    with _store(world) as store:
        for index, (episode_id, text) in enumerate(rows):
            store.record_episode(
                episode_id=episode_id, session="s1", kind="message",
                at=f"2026-03-0{index + 1}T00:00:00Z", text=text, mentions=["ada"],
            )
        store.record_fact(
            fact_id="f1", text=FACT_TEXT, slot="ada/employer",
            valid_from="2026-03-01T00:00:00Z", recorded_at="2026-03-01T00:00:00Z",
            episode_id=rows[0][0], about=["ada"], embedding=[1.0, 0.0, 0.0, 0.0],
        )
    world.active_before = _active_memory(world)


@given(parsers.parse('the Hermes chat model is "{model}" from provider "{provider}"'))
def chat_model(world, model, provider):
    world.chat = (provider, model)
    world.ctx.host_config["model"] = {"provider": provider, "default": model}


@given(parsers.parse('the consolidation slot resolves to model "{model}" from provider "{provider}"'))
def slot_resolves(world, model, provider):
    _slot_block(world).update(provider=provider, model=model)


@given(parsers.parse('the consolidation slot has provider "{provider}" but no model'))
def slot_without_model(world, provider):
    _slot_block(world).update(provider=provider, model="")


@given(parsers.parse('the consolidation slot has model "{model}" from provider "{provider}" without a base URL or key'))
def slot_without_credentials(world, model, provider):
    _slot_block(world).update(provider=provider, model=model, base_url="", api_key="")


@given(parsers.parse('a fallback model "{model}" from provider "{provider}" is configured for the consolidation slot'))
def slot_has_fallback(world, model, provider):
    _slot_block(world).setdefault("fallback_chain", []).append({"provider": provider, "model": model})


@given("the consolidation slot has no provider or model chosen")
def slot_unset(world):
    world.ctx.host_config["auxiliary"].pop(SLOT, None)


@given(parsers.parse("Hermes retries a transient error {count:d} time on the same model"))
@given(parsers.parse("Hermes retries a transient error {count:d} times on the same model"))
def hermes_transient_retries(world, count):
    world.ctx.host_config["auxiliary"]["transient_retries"] = count


@given("Hermes has no fallback model available")
def no_fallback_available(world):
    # Hermes skips its implicit main-model fallback when no main provider is configured.
    world.ctx.host_config["model"] = {"provider": "", "default": ""}


@given("the model returns one valid proposal")
def model_returns_proposal(world):
    world.ctx.llm.script(PROPOSAL)


@given(parsers.parse('the slot model always fails with "{message}"'))
def slot_model_always_fails(world, message):
    world.ctx.llm.route_fails(*_slot_route(world), InternalServerError(message))


@given(parsers.parse('the chat model always fails with "{message}"'))
def chat_model_always_fails(world, message):
    world.ctx.llm.route_fails(*world.chat, InternalServerError(message))


@given(parsers.parse('the slot model rejects every request with "{message}"'))
def slot_model_rejects(world, message):
    world.ctx.llm.route_fails(*_slot_route(world), BadRequestError(message))


@given(parsers.parse('the slot model always fails with a rate limit "{message}"'))
def slot_model_rate_limited(world, message):
    world.ctx.llm.route_fails(*_slot_route(world), RateLimitError(message))


@given("the slot model always times out")
def slot_model_always_times_out(world):
    world.ctx.llm.route_fails(*_slot_route(world), ProviderTimeout("timed out"))


@given("the slot model times out once and then returns one valid proposal")
def slot_model_times_out_once(world):
    world.ctx.llm.route_fails(*_slot_route(world), ProviderTimeout("timed out"), times=1)
    world.ctx.llm.script(PROPOSAL)


# -- When ---------------------------------------------------------------------


@when("Dream Mode runs")
def run_dream(world, capsys):
    _run_cli(world, capsys)


@when(parsers.parse("Dream Mode runs with a {timeout:d} second timeout"))
def run_dream_with_timeout(world, capsys, timeout):
    _run_cli(world, capsys, "--timeout", str(timeout))


@when(parsers.parse("Dream Mode runs with a {timeout:d} second timeout and {retries:d} retries"))
@when(parsers.parse("Dream Mode runs with a {timeout:d} second timeout and {retries:d} retry"))
def run_dream_with_timeout_and_retries(world, capsys, timeout, retries):
    _run_cli(world, capsys, "--timeout", str(timeout), "--retries", str(retries))


@when(parsers.parse("Dream Mode runs with a batch of {limit:d} episodes"))
def run_dream_with_batch(world, capsys, limit):
    _run_cli(world, capsys, "--limit", str(limit))


@when("Dream Mode runs with --dry-run")
def run_dream_dry_run(world, capsys):
    _run_cli(world, capsys, "--dry-run")


@when("Dream Mode status is requested")
def request_status(world, capsys):
    _run_cli(world, capsys, "--status")


# -- Then ---------------------------------------------------------------------


@then("the run succeeds")
def run_succeeds(world):
    assert world.exit_code == 0, world.stderr or world.stdout


@then("the run fails")
def run_fails(world):
    assert world.exit_code not in (None, 0)


@then("the output warns that the model call can incur charges")
def output_warns_charges(world):
    output = world.stdout.lower()
    assert "charge" in output or "cost" in output


@then("the run is refused with a message naming the consolidation slot and how to set it")
def run_refused(world):
    assert world.exit_code not in (None, 0)
    message = _refusal_output(world)
    assert SLOT in message
    assert "auxiliary" in message and ("set" in message or "configure" in message)


@then(parsers.parse("exactly {count:d} model call was made"))
@then(parsers.parse("exactly {count:d} model calls were made"))
@then(parsers.parse("exactly {count:d} model request was made"))
@then(parsers.parse("exactly {count:d} model requests were made"))
def model_call_count(world, count):
    # Every physical request counts, including Hermes transient retries and fallback attempts.
    assert len(world.ctx.llm.calls) == count


@then("every model call went through the consolidation slot")
def calls_use_slot(world):
    assert world.ctx.llm.calls, "no model call was made"
    assert all(call.task == SLOT for call in world.ctx.llm.calls)


@then("no model call used the chat model")
def calls_avoid_chat_model(world):
    chat_provider, chat_model_name = world.chat
    assert world.ctx.llm.calls, "no model call was made"
    for call in world.ctx.llm.calls:
        assert call.task == SLOT
        assert call.routed_provider != chat_provider and call.routed_model != chat_model_name


@then("active memory is unchanged")
def active_memory_unchanged(world):
    assert _active_memory(world) == world.active_before


@then("a Dream run record is inspectable")
def run_record_inspectable(world):
    assert _dream_runs(world), "no DreamRun node was written"


@then(parsers.parse('a Dream run record is inspectable with outcome "{outcome}"'))
def run_record_has_outcome(world, outcome):
    runs = _dream_runs(world)
    assert runs, "no DreamRun node was written"
    assert runs[-1]["outcome"] == outcome


@then("a Dream run record is inspectable as a dry run")
def run_record_is_dry_run(world):
    runs = _dream_runs(world)
    assert runs, "no DreamRun node was written"
    assert runs[-1]["dry_run"] is True


@then(parsers.parse('Dream Mode status records the failure "{message}" for model "{model}"'))
def status_records_failure(world, capsys, message, model):
    _run_cli(world, capsys, "--status")
    output = world.stdout + world.stderr
    assert message in output and model in output


@then(parsers.parse('the run report names provider "{provider}" and model "{model}"'))
def report_names_model(world, provider, model):
    assert provider in world.stdout and model in world.stdout


@then(parsers.parse('the output names the consolidation slot, provider "{provider}" and model "{model}"'))
def output_names_slot(world, provider, model):
    assert SLOT in world.stdout
    assert provider in world.stdout and model in world.stdout


@then(parsers.parse('the output names the configured fallback provider "{provider}" and model "{model}"'))
def output_names_fallback(world, provider, model):
    assert provider in world.stdout and model in world.stdout
    assert "fallback" in world.stdout.lower()


@then("the output warns that Hermes may fall back to it or to the chat model, which can receive excerpts and incur cost")
def output_warns_fallback(world):
    output = world.stdout.lower()
    assert "fall back" in output or "fallback" in output
    assert "chat model" in output
    assert "excerpt" in output
    assert "cost" in output or "charge" in output


@then("the output warns that a fallback model was used")
def output_warns_fallback_used(world):
    output = world.stdout.lower()
    assert "fallback" in output or "fell back" in output
    assert CHAT_MODEL in world.stdout


@then(parsers.parse('the Dream run record names the answering provider "{provider}" and model "{model}"'))
def run_record_names_answering_model(world, provider, model):
    props = _last_run_properties(world)
    assert (props.get("provider"), props.get("model")) == (provider, model)


@then(parsers.parse('the Dream run record notes a fallback from the intended model "{model}"'))
def run_record_notes_fallback(world, model):
    props = _last_run_properties(world)
    assert props.get("fellBack") is True
    assert props.get("intendedModel") == model


@then("the output says no Dream Mode model is chosen")
def output_says_unset(world):
    output = (world.stdout + world.stderr).lower()
    assert SLOT in output and "no " in output and "model" in output and "chosen" in output


@then(parsers.parse("every model call carried a {timeout:d} second timeout"))
def calls_carry_timeout(world, timeout):
    assert world.ctx.llm.calls
    assert all(call.effective_timeout == timeout for call in world.ctx.llm.calls)


@then(parsers.parse('the model received the text of "{first}" and "{second}" as quoted data'))
def model_received_batch(world, first, second):
    # Hermes accepts only text blocks (#121): each block holds one item as JSON.
    blocks = [item for call in world.ctx.llm.calls for item in call.input]
    assert all(isinstance(b, dict) and b["type"] == "text" for b in blocks)
    items = [json.loads(b["text"]) for b in blocks]
    assert all({"id", "text"} <= set(item) for item in items)
    assert {world.episode_texts[first], world.episode_texts[second]} <= {item["text"] for item in items}


@then(parsers.parse('the model did not receive the text of "{episode_id}"'))
def model_missed_episode(world, episode_id):
    assert world.ctx.llm.calls
    assert all(world.episode_texts[episode_id] not in _all_text(call) for call in world.ctx.llm.calls)


@then("the instructions to the model contain no episode text")
def instructions_hold_no_episode_text(world):
    for call in world.ctx.llm.calls:
        for text in ("Lund office", "call me Ada"):
            assert text not in (call.instructions or "") and text not in (call.system_prompt or "")


@then("the model received the open stored fact as typed data and no entities")
def model_received_open_fact_only(world):
    """ADR-0025: the open facts a correction may cite are sent as ``stored_fact`` items, and nothing else of the store."""
    assert world.ctx.llm.calls
    for call in world.ctx.llm.calls:
        items = [json.loads(b["text"]) for b in call.input]
        facts = [i for i in items if i["type"] == "stored_fact"]
        assert [(f["id"], f["slot"], f["text"]) for f in facts] == [("f1", "ada/employer", FACT_TEXT)]
        assert {i["type"] for i in items} <= {"episode", "stored_fact"}
        assert FACT_TEXT not in (call.instructions or "") and FACT_TEXT not in (call.system_prompt or "")
