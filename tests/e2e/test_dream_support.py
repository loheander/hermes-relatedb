"""Self-test for the shared Dream Mode harness (``dream_support`` and the pending marker)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from dream_support import (
    FakeClock,
    FakePluginContext,
    PluginLlmTrustError,
    PluginLlmUsage,
    UnscriptedLlmCall,
)

E2E_DIR = Path(__file__).parent


def test_llm_returns_scripted_responses_in_order_and_records_calls(fake_ctx):
    fake_ctx.llm.script({"n": 1}).script({"n": 2}, usage=PluginLlmUsage(input_tokens=7, output_tokens=3))
    schema = {"type": "object"}
    first = fake_ctx.llm.complete_structured(instructions="a", input=["x"], json_schema=schema, purpose="p1")
    second = fake_ctx.llm.complete_structured(instructions="b", input=["y"], json_schema=schema)
    assert (first.parsed, second.parsed) == ({"n": 1}, {"n": 2})
    assert first.content_type == "json" and first.audit["purpose"] == "p1"
    assert [c.instructions for c in fake_ctx.llm.calls] == ["a", "b"]
    assert fake_ctx.llm.calls[0].json_schema == schema and fake_ctx.llm.calls[0].input == ("x",)
    assert second.usage.total_tokens == 10
    assert fake_ctx.llm.usage.total_tokens == 25
    fake_ctx.llm.assert_exhausted()


def test_llm_fails_loudly_on_unscripted_call(fake_ctx):
    with pytest.raises(UnscriptedLlmCall):
        fake_ctx.llm.complete_structured(instructions="a", input=[])
    assert len(fake_ctx.llm.calls) == 1  # the attempt is still recorded


def test_llm_assert_exhausted_flags_unused_script(fake_ctx):
    fake_ctx.llm.script({})
    with pytest.raises(AssertionError):
        fake_ctx.llm.assert_exhausted()


def test_llm_task_must_be_a_registered_auxiliary_task(fake_ctx):
    fake_ctx.llm.script({"ok": True}).script({"ok": True})
    with pytest.raises(PluginLlmTrustError):
        fake_ctx.llm.complete_structured(instructions="a", input=[], task="dream")
    fake_ctx.register_auxiliary_task("dream", display_name="Dream", description="d")
    result = fake_ctx.llm.complete_structured(instructions="a", input=[], json_mode=True, task="dream")
    assert result.audit["task"] == "dream"
    assert fake_ctx.llm.calls[-1].task == "dream"


def test_idle_task_registration_mirrors_hermes_validation(fake_ctx):
    spec = fake_ctx.register_idle_task("dream", lambda run: None, interval_hours=0.1, min_idle_hours=-3)
    assert (spec.interval_hours, spec.min_idle_hours, spec.first_run) == (1.0, 0.0, "defer")
    with pytest.raises(ValueError):
        fake_ctx.register_idle_task("Bad Name", lambda run: None, interval_hours=2)
    with pytest.raises(ValueError):
        fake_ctx.register_idle_task("ok", "not callable", interval_hours=2)
    with pytest.raises(ValueError):
        fake_ctx.register_idle_task("ok", lambda run: None, interval_hours=2, first_run="never")
    with pytest.raises(ValueError):
        fake_ctx.register_idle_task("ok", lambda run: None, interval_hours=float("inf"))


def test_idle_task_fires_with_run_metadata_and_clock(fake_ctx):
    seen = []
    fake_ctx.register_idle_task("dream", lambda run: seen.append(run) or "done", interval_hours=24, min_idle_hours=2)
    assert fake_ctx.fire_idle_task("dream") == "done"
    fake_ctx.clock.advance(hours=24)
    fake_ctx.fire_idle_task("dream", idle_for_seconds=5)
    assert (seen[0].run_count, seen[0].last_run_at, seen[0].idle_for_seconds) == (0, None, 7200.0)
    assert (seen[1].run_count, seen[1].idle_for_seconds) == (1, 5.0)
    assert seen[1].last_run_at == "2026-01-01T00:00:00+00:00"
    with pytest.raises(KeyError):
        fake_ctx.fire_idle_task("missing")


def test_clock_is_injectable():
    clock = FakeClock()
    ctx = FakePluginContext(clock=clock)
    clock.advance(minutes=90)
    assert ctx.clock.now().isoformat() == "2026-01-01T01:30:00+00:00"


def _run_pytest(tmp_path, body: str):
    (tmp_path / "conftest.py").write_text((E2E_DIR / "conftest.py").read_text())
    (tmp_path / "dream_support.py").write_text((E2E_DIR / "dream_support.py").read_text())
    (tmp_path / "test_sample.py").write_text(textwrap.dedent(body))
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rxX", "-q", str(tmp_path)],
        capture_output=True, text=True, cwd=tmp_path,
    )
    return proc.returncode, proc.stdout


def test_pending_marker_passing_test_fails_the_suite(tmp_path):
    code, out = _run_pytest(tmp_path, """
        import pytest

        @pytest.mark.pending_999
        def test_passes():
            assert True
    """)
    assert code != 0
    assert "XPASS(strict)" in out or "FAILED" in out


def test_pending_marker_failing_test_is_xfail_with_reason(tmp_path):
    code, out = _run_pytest(tmp_path, """
        import pytest

        @pytest.mark.pending_999
        def test_fails():
            assert False
    """)
    assert code == 0
    assert "XFAIL" in out and "Pending #999" in out


def test_llm_parses_scripted_raw_text_when_json_is_requested(fake_ctx):
    fake_ctx.llm.script(text='{"facts": []}').script(text="not json").script(text='{"facts": []}')
    parsed = fake_ctx.llm.complete_structured(instructions="a", input=["x"], json_mode=True)
    assert parsed.parsed == {"facts": []} and parsed.content_type == "json"
    plain = fake_ctx.llm.complete_structured(instructions="a", input=["x"], json_mode=True)
    assert plain.parsed is None and plain.content_type == "text"
    unrequested = fake_ctx.llm.complete_structured(instructions="a", input=["x"])
    assert unrequested.parsed is None and unrequested.content_type == "text"


def test_llm_does_not_mutate_a_reused_usage_object(fake_ctx):
    usage = PluginLlmUsage(input_tokens=7, output_tokens=3)
    fake_ctx.llm.script({}, usage=usage).script({}, usage=usage)
    for _ in range(2):
        fake_ctx.llm.complete_structured(instructions="a", input=["x"], json_mode=True)
    assert usage.total_tokens == 0
    assert fake_ctx.llm.usage.total_tokens == 20


def test_idle_task_that_raises_still_counts_as_a_run(fake_ctx):
    seen = []

    def boom(run):
        seen.append(run.run_count)
        raise RuntimeError("boom")

    fake_ctx.register_idle_task("dream", boom, interval_hours=1, min_idle_hours=1)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            fake_ctx.fire_idle_task("dream")
    assert seen == [0, 1]


# -- Hermes v0.23.6 routing, fallback and retries ------------------------------------------------

from dream_support import (  # noqa: E402
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    ProviderTimeout,
    RateLimitError,
)

SLOT = "relatedb_consolidation"


def _slot_ctx(fake_ctx, **block):
    fake_ctx.register_auxiliary_task(SLOT, display_name="D", description="d")
    fake_ctx.host_config["model"] = {"provider": "chat-cloud", "default": "chat-premium"}
    if block:
        fake_ctx.host_config["auxiliary"][SLOT] = block
    return fake_ctx


def _call(ctx):
    return ctx.llm.complete_structured(instructions="a", input=["x"], json_mode=True, task=SLOT)


def test_registration_stores_what_hermes_stores_and_validates_the_key(fake_ctx):
    fake_ctx.register_auxiliary_task(SLOT, display_name="D", description="d", defaults={"timeout": 90})
    config = fake_ctx.effective_task_config(SLOT)
    assert (config["provider"], config["model"], config["timeout"]) == ("auto", "", 90)
    with pytest.raises(ValueError):
        fake_ctx.register_auxiliary_task("bad key", display_name="D", description="d")


def test_user_config_overrides_plugin_defaults_without_touching_them(fake_ctx):
    _slot_ctx(fake_ctx, provider="p", model="m")
    assert fake_ctx.effective_task_config(SLOT)["model"] == "m"
    assert fake_ctx.aux_tasks[SLOT]["defaults"] == {}
    resolved = fake_ctx.resolve_task(SLOT)
    assert (resolved.provider, resolved.model) == ("p", "m")
    assert fake_ctx.llm.calls == []


def test_unset_slot_is_answered_by_the_chat_model(fake_ctx):
    _slot_ctx(fake_ctx)
    assert fake_ctx.resolve_task(SLOT).provider == "auto"
    fake_ctx.llm.script({})
    result = _call(fake_ctx)
    assert (result.provider, result.model) == ("chat-cloud", "chat-premium")


def test_provider_without_model_sends_the_chat_model_name(fake_ctx):
    _slot_ctx(fake_ctx, provider="dream-cloud")
    fake_ctx.llm.script({})
    _call(fake_ctx)
    call = fake_ctx.llm.calls[0]
    assert (call.routed_provider, call.routed_model) == ("dream-cloud", "chat-premium")


def test_custom_provider_without_credentials_uses_the_chat_model(fake_ctx):
    _slot_ctx(fake_ctx, provider="custom", model="dream-small")
    fake_ctx.llm.script({})
    assert _call(fake_ctx).model == "chat-premium"
    fake_ctx.host_config["auxiliary"][SLOT]["base_url"] = "http://localhost:1"
    fake_ctx.llm.script({})
    assert _call(fake_ctx).model == "dream-small"


def test_effective_timeout_is_argument_then_slot_then_default(fake_ctx):
    _slot_ctx(fake_ctx, provider="p", model="m")
    for _ in range(2):
        fake_ctx.llm.script({})
    _call(fake_ctx)
    fake_ctx.llm.complete_structured(instructions="a", input=[], json_mode=True, task=SLOT, timeout=5)
    assert [c.effective_timeout for c in fake_ctx.llm.calls] == [60.0, 5.0]


def test_transient_error_is_retried_on_the_same_model_then_falls_back_to_the_chat_model(fake_ctx):
    _slot_ctx(fake_ctx, provider="dream-cloud", model="dream-small")
    fake_ctx.llm.route_fails("dream-cloud", "dream-small", InternalServerError("boom")).script({})
    result = _call(fake_ctx)
    assert [(c.routed_provider, c.routed_model) for c in fake_ctx.llm.calls] == [
        ("dream-cloud", "dream-small")] * 3 + [("chat-cloud", "chat-premium")]
    assert (result.provider, result.model) == ("chat-cloud", "chat-premium")


def test_task_fallback_chain_comes_before_the_chat_model_and_rate_limit_is_not_retried(fake_ctx):
    _slot_ctx(fake_ctx, provider="dream-cloud", model="dream-small",
              fallback_chain=[{"provider": "fb", "model": "fb-paid"}])
    fake_ctx.llm.route_fails("dream-cloud", "dream-small", RateLimitError("slow down")).script({})
    result = _call(fake_ctx)
    assert [c.routed_model for c in fake_ctx.llm.calls] == ["dream-small", "fb-paid"]
    assert result.model == "fb-paid"


def test_failure_with_no_fallback_available_raises_the_primary_error_after_retries(fake_ctx):
    _slot_ctx(fake_ctx, provider="dream-cloud", model="dream-small")
    fake_ctx.host_config["model"]["provider"] = ""  # no main provider: no implicit fallback
    fake_ctx.host_config["auxiliary"]["transient_retries"] = 1
    fake_ctx.llm.route_fails("dream-cloud", "dream-small", ProviderTimeout("timed out"))
    with pytest.raises(ProviderTimeout):
        _call(fake_ctx)
    assert len(fake_ctx.llm.calls) == 2


@pytest.mark.parametrize("error", [BadRequestError("bad"), AuthenticationError("denied")])
def test_400_and_401_never_fall_back(fake_ctx, error):
    _slot_ctx(fake_ctx, provider="dream-cloud", model="dream-small")
    fake_ctx.llm.route_fails("dream-cloud", "dream-small", error)
    with pytest.raises(type(error)):
        _call(fake_ctx)
    assert len(fake_ctx.llm.calls) == 1


# -- Hermes v1.0.0 plugin hooks -------------------------------------------------------------------


def _declining_hook(**kwargs):
    return {"reason": "server_error", "should_fallback": False}


def test_a_hook_declining_fallback_keeps_same_model_retries_and_skips_every_fallback(fake_ctx):
    _slot_ctx(fake_ctx, provider="dream-cloud", model="dream-small",
              fallback_chain=[{"provider": "fb", "model": "fb-paid"}])
    fake_ctx.register_hook("transform_api_error_classification", _declining_hook)
    fake_ctx.llm.route_fails("dream-cloud", "dream-small", InternalServerError("boom")).script({})
    with pytest.raises(InternalServerError):
        _call(fake_ctx)
    assert [c.routed_model for c in fake_ctx.llm.calls] == ["dream-small"] * 3
    assert fake_ctx.llm.pending == 1


def test_a_hook_returning_none_or_an_invalid_reason_leaves_the_fallback_in_place(fake_ctx):
    _slot_ctx(fake_ctx, provider="dream-cloud", model="dream-small")
    fake_ctx.register_hook("transform_api_error_classification", lambda **kw: None)
    fake_ctx.register_hook("transform_api_error_classification", lambda **kw: {"reason": "nope", "should_fallback": False})
    fake_ctx.llm.route_fails("dream-cloud", "dream-small", RateLimitError("slow")).script({})
    assert _call(fake_ctx).model == "chat-premium"


def test_safe_worker_mode_consults_no_hook(fake_ctx):
    _slot_ctx(fake_ctx, provider="dream-cloud", model="dream-small")
    fake_ctx.register_hook("transform_api_error_classification", _declining_hook)
    fake_ctx.host.safe_worker = True
    assert not fake_ctx.host.has_hook("transform_api_error_classification")
    fake_ctx.llm.route_fails("dream-cloud", "dream-small", RateLimitError("slow")).script({})
    assert _call(fake_ctx).model == "chat-premium"


def test_classifier_consults_hooks_before_the_status(fake_ctx):
    assert fake_ctx.host.classify_api_error(InternalServerError("x")).should_fallback is True
    fake_ctx.register_hook("transform_api_error_classification", _declining_hook)
    verdict = fake_ctx.host.classify_api_error(InternalServerError("x"))
    assert verdict.should_fallback is False and verdict.error_context == {"hook_declines_fallback": True}


def test_pre_auxiliary_call_fires_per_physical_request_on_another_thread(fake_ctx):
    import threading

    _slot_ctx(fake_ctx, provider="dream-cloud", model="dream-small", base_url="http://dream.local/v1")
    seen = []
    fake_ctx.register_hook("pre_auxiliary_call", lambda **kw: seen.append((kw, threading.current_thread())))
    fake_ctx.llm.route_fails("dream-cloud", "dream-small", InternalServerError("boom")).script({})
    fake_ctx.llm.serve_from("chat-cloud", "chat-premium", "http://chat.local/v1")
    _call(fake_ctx)
    assert [(kw["model"], kw["base_url"], kw["retry_count"]) for kw, _ in seen] == [
        ("dream-small", "http://dream.local/v1", 0), ("dream-small", "http://dream.local/v1", 1),
        ("dream-small", "http://dream.local/v1", 2), ("chat-premium", "http://chat.local/v1", 0)]
    assert all(kw["aux_task"] == SLOT and thread is not threading.current_thread() for kw, thread in seen)
