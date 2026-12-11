"""Unit tests for the Dream Mode route adapter (ADR-0010)."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from relatedb_memory import dream
from relatedb_memory.route import TASK_KEY, RouteUnavailable, SlotRoute, resolve_route


def _route(**kwargs) -> SlotRoute:
    return SlotRoute(**{"slot": TASK_KEY, "provider": "dream-cloud", "model": "dream-small", **kwargs})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"provider": "auto"},
        {"provider": ""},
        {"model": ""},
        {"model": "auto"},
        {"provider": "custom"},
        {"provider": "OpenRouter"},
    ],
)
def test_incomplete_routes_are_refused(kwargs):
    reason = _route(**kwargs).refusal()
    assert reason and TASK_KEY in reason


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"provider": "custom", "base_url": "http://localhost:11434/v1"}, {"provider": "openrouter", "has_credentials": True}],
)
def test_chosen_routes_are_accepted(kwargs):
    assert _route(**kwargs).refusal() is None


def test_describe_and_report_name_fallbacks_and_warn():
    route = _route(fallback_chain=(("fallback-cloud", "fallback-paid"),))
    view = route.describe()
    assert view["chosen"] is True
    assert view["fallback_chain"] == [{"provider": "fallback-cloud", "model": "fallback-paid"}]
    assert "chat model" in view["warning"]
    text = " ".join(route.report_lines())
    assert "fallback-cloud" in text and "fallback-paid" in text and "excerpts" in text


def test_unset_route_says_no_model_is_chosen():
    view = _route(provider="auto", model="").describe()
    assert view["chosen"] is False
    assert "no dream mode model is chosen" in view["message"].lower()
    assert f"auxiliary.{TASK_KEY}.provider" in view["message"]


def test_context_resolver_is_used_and_secret_is_not_kept():
    resolved = SimpleNamespace(provider="dream-cloud", model="dream-small", base_url="", api_key="sk-secret",
                               key_env="", timeout=45, fallback_chain=({"provider": "f", "model": "m"},))
    ctx = SimpleNamespace(resolve_task=lambda key: resolved)
    route = resolve_route(ctx)
    assert (route.provider, route.model, route.has_credentials, route.timeout) == ("dream-cloud", "dream-small", True, 45.0)
    assert route.fallback_chain == (("f", "m"),)
    assert "sk-secret" not in repr(route) and "sk-secret" not in json.dumps(route.describe())


@pytest.fixture
def hermes_helpers(monkeypatch):
    """A stand-in for ``agent.auxiliary_client`` with the two private helpers."""
    package = types.ModuleType("agent")
    module = types.ModuleType("agent.auxiliary_client")
    package.auxiliary_client = module
    monkeypatch.setitem(sys.modules, "agent", package)
    monkeypatch.setitem(sys.modules, "agent.auxiliary_client", module)
    return module


def test_hermes_private_helpers_are_read_without_a_call(hermes_helpers):
    cfg = {"provider": "local-ollama", "model": "qwen3-8b", "key_env": "OLLAMA_KEY", "timeout": 20,
           "fallback_chain": [{"provider": "fallback-cloud", "model": "fallback-paid"}]}
    hermes_helpers._get_auxiliary_task_config = lambda task: cfg
    hermes_helpers._resolve_task_provider_model = lambda task: ("local-ollama", "qwen3-8b", None, None, None)
    route = resolve_route(None)
    assert route.source == "hermes"
    assert (route.provider, route.model, route.has_credentials, route.timeout) == ("local-ollama", "qwen3-8b", True, 20.0)
    assert route.fallback_chain == (("fallback-cloud", "fallback-paid"),)


def test_custom_label_keeps_the_configured_provider_visible(hermes_helpers):
    """Hermes resolves a slot with a base_url to ``custom``; the status keeps what config.yaml says (#122)."""
    cfg = {"provider": "openrouter", "model": "m", "base_url": "https://openrouter.ai/api/v1"}
    hermes_helpers._get_auxiliary_task_config = lambda task: cfg
    hermes_helpers._resolve_task_provider_model = lambda task: ("custom", "m", "https://openrouter.ai/api/v1", None, None)
    view = resolve_route(None).describe()
    assert view["provider"] == "custom" and view["configured_provider"] == "openrouter"
    assert "openrouter" in view["provider_note"]


def test_a_plain_provider_has_no_custom_note(hermes_helpers):
    hermes_helpers._get_auxiliary_task_config = lambda task: {"provider": "dream-cloud", "model": "m"}
    hermes_helpers._resolve_task_provider_model = lambda task: ("dream-cloud", "m", None, None, None)
    assert "configured_provider" not in resolve_route(None).describe()


def test_moved_hermes_helpers_refuse(hermes_helpers):
    with pytest.raises(RouteUnavailable, match="v0.23.6"):
        resolve_route(None)


def test_failing_hermes_helper_refuses(hermes_helpers):
    hermes_helpers._get_auxiliary_task_config = lambda task: {}

    def boom(task):
        raise KeyError("auxiliary")

    hermes_helpers._resolve_task_provider_model = boom
    with pytest.raises(RouteUnavailable, match="KeyError"):
        resolve_route(None)


def test_raw_config_is_the_last_source(profile_home, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent", None)  # Hermes is not importable
    assert resolve_route(None).refusal() is not None  # no config file: unset
    (profile_home / "config.yaml").write_text(
        yaml.safe_dump({"auxiliary": {TASK_KEY: {"provider": "dream-cloud", "model": "dream-small", "api_key": "k"}}}),
        encoding="utf-8",
    )
    route = resolve_route(None)
    assert (route.source, route.provider, route.model, route.has_credentials) == ("config", "dream-cloud", "dream-small", True)


def test_status_without_context_reports_the_route_and_reads_only(profile_home, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent", None)
    view = dream.status(str(profile_home))
    assert view["route"]["slot"] == TASK_KEY and view["route"]["chosen"] is False
    assert view["last_run"] is None


@pytest.mark.parametrize(
    ("exc", "transient"),
    [
        (TimeoutError("timed out"), True),
        (ConnectionError("reset"), True),
        (type("APITimeoutError", (Exception,), {})("slow"), True),
        (type("ServerError", (Exception,), {"status_code": 503})("down"), True),
        (type("RateLimitError", (Exception,), {"status_code": 429})("slow down"), False),
        (type("BadRequestError", (Exception,), {"status_code": 400})("bad"), False),
        (ValueError("bad answer"), False),
    ],
)
def test_transient_classification(exc, transient):
    assert dream.is_transient(exc) is transient


def test_dream_off_registers_nothing(profile_home):
    ctx = SimpleNamespace(aux=[], idle=[])
    ctx.register_auxiliary_task = lambda *a, **k: ctx.aux.append(a)
    ctx.register_idle_task = lambda *a, **k: ctx.idle.append(a)
    dream.register(ctx)
    assert ctx.aux == [] and ctx.idle == []


@pytest.mark.parametrize(
    ("provider", "model", "same"),
    [
        ("dream-cloud", "dream-small", True),
        ("dream-cloud", "dream-small-2026-01-01", True),
        ("dream-cloud", "vendor/dream-small", True),
        ("dream-cloud", "dream-small-20260101", True),
        ("dream-cloud", "dream-small:latest", True),
        ("dream-cloud", "dream-small-fast", False),
        ("dream-cloud", "dream-small.1", False),
        ("dream-cloud", "dream-small-mini-2026-01-01", False),
        ("dream-cloud", "fallback-paid", False),
        ("chat-cloud", "dream-small", False),
        ("chat-cloud", "chat-premium", False),
    ],
)
def test_canonical_model_ids_are_not_a_fallback(provider, model, same):
    assert dream.same_route("dream-cloud", "dream-small", provider, model) is same


def test_answer_naming_a_configured_fallback_is_a_fallback():
    chain = (("dream-cloud", "dream-small:cheap"),)
    assert dream.same_route("dream-cloud", "dream-small", "dream-cloud", "dream-small:cheap", chain) is False


def test_run_answered_with_a_canonical_id_does_not_record_a_fallback(profile_home, monkeypatch):
    sys.path.insert(0, str(Path(__file__).parent / "e2e"))
    from dream_support import FakePluginContext
    from relatedb_memory.embedder import FakeEmbedder
    from relatedb_memory.store import RelateStore
    from relatedb_memory.config import resolve_config

    monkeypatch.setenv("RELATEDB_DREAM", "true")
    ctx = FakePluginContext()
    ctx.host_config["auxiliary"][TASK_KEY] = {"provider": "dream-cloud", "model": "dream-small"}
    ctx.llm.script({"proposals": []}, model="dream-small-2026-01-01")
    with RelateStore.open(resolve_config(str(profile_home)), embedding_dim=4) as store:
        store.record_episode(episode_id="ep-1", session="s1", kind="message", at="2026-03-01T00:00:00Z", text="hi")
    result = dream.run_dream(ctx, mode="manual", embedder=FakeEmbedder(dim=4))
    assert result.outcome == "completed" and result.fell_back is False
    assert result.model == "dream-small-2026-01-01"
    assert not any("Hermes used the fallback" in line for line in result.report)
