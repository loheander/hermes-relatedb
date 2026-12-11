"""Unit tests for Dream Mode strict route mode (ADR-0016, #76)."""

from __future__ import annotations

import contextvars
import threading
from types import SimpleNamespace

import pytest

from relatedb_memory import strict
from relatedb_memory.route import TASK_KEY, SlotRoute, normalise_base_url


def _route(**kwargs) -> SlotRoute:
    return SlotRoute(**{"slot": TASK_KEY, "provider": "dream-cloud", "model": "dream-small", **kwargs})


class FakeHermes:
    """Hook registry and classifier shaped like Hermes v1.0.0 ``hermes_cli.plugins`` and
    ``agent.error_classifier``: the built-in classifier consults the plugin hooks first."""

    def __init__(self) -> None:
        self.hooks: dict[str, list] = {}
        self.safe_worker = False
        self.opt_out: bool | None = None
        self.builtin_calls = 0

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)

    def has_hook(self, name):
        return bool(self.hooks.get(name))

    def get_plugin_error_classification(self, **kwargs):
        for callback in self.hooks.get(strict.CLASSIFICATION_HOOK, []):
            try:
                result = callback(**kwargs)
            except Exception:  # Hermes isolates callback failures
                continue
            if isinstance(result, dict) and result.get("reason"):
                return result
        return None

    def classify_api_error(self, error, *, provider="", model="", **_):
        verdict = self.get_plugin_error_classification(
            provider=provider, model=model, status_code=getattr(error, "status_code", None), error=error,
        )
        if verdict is not None:
            return SimpleNamespace(reason=SimpleNamespace(value=verdict["reason"]), message=verdict.get("message", ""),
                                   retryable=verdict.get("retryable", True), should_compress=False,
                                   should_rotate_credential=False, should_fallback=verdict.get("should_fallback", False))
        self.builtin_calls += 1
        return SimpleNamespace(reason=SimpleNamespace(value="server_error"), message="upstream 503", retryable=True,
                               should_compress=False, should_rotate_credential=True, should_fallback=True)

    def api(self) -> strict.HermesApi:
        return strict.HermesApi(self.has_hook, self.get_plugin_error_classification, self.classify_api_error,
                                lambda: self.safe_worker, lambda slot: self.opt_out)


@pytest.fixture
def hermes(monkeypatch):
    fake = FakeHermes()
    monkeypatch.setattr(strict, "hermes_api", fake.api)
    return fake


class Error503(Exception):
    status_code = 503


# -- classification guard -------------------------------------------------------


def test_guard_declines_outside_a_dream_scope(hermes):
    assert strict.classification_guard(provider="chat-cloud", model="chat-premium", status_code=503,
                                       error=Error503("x")) is None
    assert hermes.builtin_calls == 0


def test_guard_inside_scope_copies_builtin_and_declines_fallback(hermes):
    hermes.register_hook(strict.CLASSIFICATION_HOOK, strict.classification_guard)  # the built-in calls it again
    with strict.dream_scope(_route()):
        verdict = strict.classification_guard(provider="dream-cloud", model="dream-small", status_code=503,
                                              error=Error503("x"))
    assert verdict["should_fallback"] is False
    assert verdict["reason"] == "server_error" and verdict["retryable"] is True
    assert verdict["should_rotate_credential"] is True  # copied from the built-in verdict
    assert "upstream 503" in verdict["message"]
    assert hermes.builtin_calls == 1  # the nested hook call declined instead of recursing


def test_guard_never_raises_and_still_declines_fallback(monkeypatch):
    def broken():
        raise RuntimeError("hermes moved")

    monkeypatch.setattr(strict, "hermes_api", broken)
    with strict.dream_scope(_route()):
        verdict = strict.classification_guard(status_code=429)
    assert verdict == {"reason": "rate_limit", "retryable": True, "should_fallback": False, "message": strict._NOTE}


def test_guard_without_hermes_declines_fallback(monkeypatch):
    monkeypatch.setattr(strict, "hermes_api", lambda: None)
    with strict.dream_scope(_route()):
        assert strict.classification_guard(status_code=502)["should_fallback"] is False


def test_scope_is_restored_after_the_block():
    with strict.dream_scope(_route()):
        pass
    assert strict.classification_guard(status_code=503) is None


# -- observer -----------------------------------------------------------------


def test_observer_records_dream_attempts_from_a_copied_context_on_another_thread():
    with strict.dream_scope(_route()) as scope:
        context = contextvars.copy_context()
        payload = dict(aux_task=TASK_KEY, provider="dream-cloud", model="dream-small", base_url="http://x/v1")
        worker = threading.Thread(target=context.run, args=(lambda: strict.observe_auxiliary_call(**payload),))
        worker.start()
        worker.join()
        strict.observe_auxiliary_call(aux_task="title_generation", provider="chat-cloud", model="chat-premium")
    assert scope.attempts == [strict.Attempt("dream-cloud", "dream-small", "http://x/v1")]


def test_observer_ignores_calls_outside_a_scope():
    assert strict.observe_auxiliary_call(aux_task=TASK_KEY, provider="p", model="m") is None


# -- registration ---------------------------------------------------------------


def test_register_hooks_is_idempotent_per_context():
    calls = []
    ctx = SimpleNamespace(register_hook=lambda name, cb: calls.append(name))
    assert strict.register_hooks(ctx) is True
    assert strict.register_hooks(ctx) is True
    assert calls == [strict.CLASSIFICATION_HOOK, strict.OBSERVER_HOOK]
    other = SimpleNamespace(register_hook=lambda name, cb: calls.append(name))
    assert strict.register_hooks(other) is True
    assert len(calls) == 4


def test_register_hooks_without_hook_support():
    assert strict.register_hooks(SimpleNamespace()) is False


# -- self-test and guarantee ------------------------------------------------------


def test_guarantee_is_guard_when_the_self_test_passes(hermes):
    hermes.register_hook(strict.CLASSIFICATION_HOOK, strict.classification_guard)
    assert strict.self_test(_route()) is None
    assert strict.guarantee(_route()) == strict.Guarantee(strict.GUARD)


def test_guarantee_prefers_the_upstream_opt_out(hermes):
    hermes.opt_out = True
    assert strict.guarantee(_route()).kind == strict.UPSTREAM_OPT_OUT


def test_guarantee_is_none_when_the_guard_is_not_registered(hermes):
    result = strict.guarantee(_route())
    assert result.kind == strict.NONE and "not registered" in result.detail


def test_guarantee_is_none_in_safe_worker_mode(hermes):
    hermes.register_hook(strict.CLASSIFICATION_HOOK, strict.classification_guard)
    hermes.safe_worker = True
    assert "safe-worker" in strict.guarantee(_route()).detail


def test_self_test_fails_when_another_plugin_overrides_the_guard(hermes):
    hermes.register_hook(strict.CLASSIFICATION_HOOK, lambda **kw: {"reason": "server_error", "should_fallback": True})
    hermes.register_hook(strict.CLASSIFICATION_HOOK, strict.classification_guard)
    assert "overrides" in strict.self_test(_route())


def _competing_hook(only_status):
    """A plugin hook registered before the guard that allows fallback for one error class only."""

    def hook(**kw):
        if kw.get("status_code") == only_status:
            return {"reason": "rate_limit", "should_fallback": True}
        return None

    return hook


@pytest.mark.parametrize("status,label", [(429, "429"), (None, "timeout"), (503, "503")])
def test_self_test_probes_each_error_class(hermes, status, label):
    hermes.register_hook(strict.CLASSIFICATION_HOOK, _competing_hook(status))
    hermes.register_hook(strict.CLASSIFICATION_HOOK, strict.classification_guard)
    failure = strict.self_test(_route())
    assert "overrides" in failure and f"for a {label} error" in failure
    assert strict.guarantee(_route()).kind == strict.NONE


def test_self_test_passes_only_when_all_error_classes_decline_fallback(hermes):
    hermes.register_hook(strict.CLASSIFICATION_HOOK, strict.classification_guard)
    assert strict.self_test(_route()) is None


def test_strict_run_refuses_with_no_guarantee_when_a_plugin_wins_for_429(hermes):
    from relatedb_memory import dream

    hermes.register_hook(strict.CLASSIFICATION_HOOK, _competing_hook(429))
    hermes.register_hook(strict.CLASSIFICATION_HOOK, strict.classification_guard)
    reason, message = dream._strict_refusal(_route())
    assert reason == "no_guarantee"
    assert "429" in message


def test_guarantee_is_none_without_hermes(monkeypatch):
    monkeypatch.setattr(strict, "hermes_api", lambda: None)
    assert strict.guarantee(_route()).kind == strict.NONE


def test_real_hermes_api_is_absent_or_complete():
    api = strict.hermes_api()
    assert api is None or callable(api.get_plugin_error_classification)


# -- verification -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HTTP://Local.Host:8080/v1/", "http://local.host:8080/v1"),
        ("http://local.host:8080/v1", "http://local.host:8080/v1"),
        ("  ", ""),
        (None, ""),
        ("local/", "local"),
    ],
)
def test_normalise_base_url(raw, expected):
    assert normalise_base_url(raw) == expected


def test_verify_accepts_the_route_and_its_canonical_model_id():
    route = _route(base_url="http://dream.local/v1")
    attempts = [strict.Attempt("dream-cloud", "dream-small", "http://dream.local/v1/")]
    assert strict.verify(route, "dream-cloud", "dream-small-2026-01-01", attempts) is None


def test_verify_reports_a_different_answering_model():
    message = strict.verify(_route(), "chat-cloud", "chat-premium")
    assert "chat-premium" in message and "chat-cloud" in message and TASK_KEY in message


def test_verify_reports_a_different_base_url():
    route = _route(base_url="http://dream.local/v1")
    message = strict.verify(route, "dream-cloud", "dream-small",
                            [strict.Attempt("dream-cloud", "dream-small", "http://elsewhere/v1")])
    assert "http://elsewhere/v1" in message


def test_verify_reports_an_attempt_on_another_model():
    message = strict.verify(_route(), "dream-cloud", "dream-small",
                            [strict.Attempt("chat-cloud", "chat-premium", "")])
    assert "chat-premium" in message


def test_verify_skips_base_url_when_the_route_names_none():
    assert strict.verify(_route(), "dream-cloud", "dream-small",
                         [strict.Attempt("dream-cloud", "dream-small", "https://api.example/v1")]) is None


# -- plugin registration ------------------------------------------------------------


@pytest.mark.parametrize(("env", "expected"), [
    ({}, []),
    ({"RELATEDB_DREAM_FALLBACK": "allow", "RELATEDB_DREAM": "true"}, []),
    ({"RELATEDB_DREAM_FALLBACK": "refuse"}, [strict.CLASSIFICATION_HOOK, strict.OBSERVER_HOOK]),
])
def test_dream_register_adds_strict_hooks_only_in_refuse_mode(tmp_path, monkeypatch, env, expected):
    from relatedb_memory import dream

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in ("RELATEDB_DREAM", "RELATEDB_DREAM_FALLBACK"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    hooks = []
    ctx = SimpleNamespace(register_hook=lambda name, cb: hooks.append(name),
                          register_auxiliary_task=lambda *a, **k: None, register_idle_task=lambda *a, **k: None)
    dream.register(ctx)
    assert hooks == expected
