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
