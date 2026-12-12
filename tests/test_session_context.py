"""A new session receives its project's maintained context through system_prompt_block (#135, ADR-0013)."""

from __future__ import annotations

import pytest

from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import _STATIC_SYSTEM_PROMPT, RelateDBMemoryProvider
from relatedb_memory.store import decision_slot

T0 = "2026-03-01T10:00:00Z"


def _seed(home, decisions):
    """Write decisions {(scope, topic): text} through a throwaway provider, then close it."""
    p = RelateDBMemoryProvider()
    p.initialize("seed", hermes_home=str(home), embedder=FakeEmbedder(dim=4))
    for (scope, topic), text in decisions.items():
        ep = f"ep-{topic}-{scope}"
        p.store.record_episode(episode_id=ep, session="seed", kind="message", at=T0, text=text)
        p.store.record_fact(
            fact_id=f"f-{topic}-{scope}", text=text, slot=decision_slot(scope, topic), valid_from=T0,
            recorded_at=T0, episode_id=ep, embedding=p.embedder.embed_one(text), origin="dream",
        )
    p.shutdown()


def _session(home, monkeypatch, *, project=None, dream=True, chars=None):
    monkeypatch.setenv("RELATEDB_DREAM", "1" if dream else "0")
    if chars is not None:
        monkeypatch.setenv("RELATEDB_DREAM_CONTEXT_CHARS", str(chars))
    p = RelateDBMemoryProvider()
    kwargs = {"project": project} if project else {}
    p.initialize("fresh", hermes_home=str(home), embedder=FakeEmbedder(dim=4), **kwargs)
    return p


@pytest.fixture
def home(tmp_path):
    _seed(tmp_path, {("a", "db"): "Billing uses PostgreSQL 16", ("b", "db"): "Other uses Oracle"})
    return tmp_path


def test_project_session_block_includes_its_context(home, monkeypatch):
    p = _session(home, monkeypatch, project="a")
    try:
        block = p.system_prompt_block()
        assert block.startswith(_STATIC_SYSTEM_PROMPT)
        assert "Billing uses PostgreSQL 16" in block
        assert p.dream_context() in block
        assert "Oracle" not in block  # another project's decision never appears
    finally:
        p.shutdown()


def test_block_context_stays_within_budget(home, monkeypatch):
    p = _session(home, monkeypatch, project="a", chars=10)
    try:
        assert p.system_prompt_block() == _STATIC_SYSTEM_PROMPT  # nothing fits: unchanged
    finally:
        p.shutdown()
    p = _session(home, monkeypatch, project="a", chars=2000)
    try:
        extra = p.system_prompt_block()[len(_STATIC_SYSTEM_PROMPT):]
        assert len(p.dream_context()) <= 2000 and p.dream_context() in extra
    finally:
        p.shutdown()


def test_dream_off_block_is_unchanged(home, monkeypatch):
    p = _session(home, monkeypatch, project="a", dream=False)
    try:
        assert p.system_prompt_block() == _STATIC_SYSTEM_PROMPT
    finally:
        p.shutdown()


def test_no_project_block_is_unchanged(home, monkeypatch):
    p = _session(home, monkeypatch)
    try:
        assert p.system_prompt_block() == _STATIC_SYSTEM_PROMPT
    finally:
        p.shutdown()


def test_project_without_decisions_is_unchanged(home, monkeypatch):
    p = _session(home, monkeypatch, project="c")
    try:
        assert p.system_prompt_block() == _STATIC_SYSTEM_PROMPT
    finally:
        p.shutdown()


def test_context_failure_falls_back_to_fixed_text(home, monkeypatch):
    p = _session(home, monkeypatch, project="a")
    try:
        def boom():
            raise RuntimeError("boom")

        monkeypatch.setattr(p, "dream_context", boom)
        assert p.system_prompt_block() == _STATIC_SYSTEM_PROMPT
    finally:
        p.shutdown()
