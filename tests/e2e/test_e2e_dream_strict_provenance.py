"""Acceptance scenarios for strict provenance of Dream Mode project decisions (#68, scenarios in #91).

The scenarios live in ``features/dream_strict_provenance.feature`` and carry ``@pending_68``, so they are
strict xfails until the implementing story removes the tag. They pin the contract of the Proposed
ADR-0018 (amends ADR-0013); the step module changes with the ADR if review renames a seam::

    RELATEDB_DREAM_STRICT_PROVENANCE=1         # ``dream_strict_provenance``, off by default
    provider.sync_turn(...)                    # records an episode carrying the session's project, or none
    provider.dream_held_back() -> list[dict]   # {"id", "text", "scope", "reason": "scope_unverified", "status"}
    provider.approve_held_back(id)             # store the decision in the project the model named
    provider.reassign_held_back(id, project)   # store the decision in the project the user chose
    provider.reject_held_back(id)              # discard it; it is never recalled

The recall, proposal and fake-model seams are those of ``test_e2e_dream_scoped_context``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider

scenarios("features/dream_strict_provenance.feature")

TASK = "relatedb-dream"
TOPIC = "database"


@pytest.fixture
def world(tmp_path, fake_ctx, monkeypatch):
    monkeypatch.setenv("RELATEDB_DREAM", "1")
    monkeypatch.delenv("RELATEDB_DREAM_STRICT_PROVENANCE", raising=False)
    fake_ctx.host_config["auxiliary"]["relatedb_consolidation"] = {"provider": "dream-cloud", "model": "dream-small"}
    state = SimpleNamespace(
        home=tmp_path, ctx=fake_ctx, embedder=FakeEmbedder(dim=4), monkeypatch=monkeypatch,
        providers=[], answers={}, turns=0, registered=False,
    )
    yield state
    for provider in state.providers:
        try:
            provider.shutdown()
        except Exception:
            pass


def _provider(world, project=None, session="s-fresh"):
    # One process owns the store at a time (single writer), so a new session replaces the last one.
    for previous in world.providers:
        try:
            previous.flush_sync()
            previous.shutdown()
        except Exception:
            pass
    world.providers.clear()
    provider = RelateDBMemoryProvider()
    kwargs = dict(hermes_home=str(world.home), embedder=world.embedder)
    if project is not None:
        kwargs["project"] = project
    provider.initialize(session, **kwargs)
    world.providers.append(provider)
    return provider


def _admin(world):
    return _provider(world, session="s-admin")


def _held(provider):
    # Fails with AttributeError until the story adds the seam: the pending marker turns that into an xfail.
    return provider.dream_held_back()


def _find(provider, text):
    matches = [item for item in _held(provider) if item["text"] == text]
    assert len(matches) == 1, f"expected exactly one held back decision {text!r}, got {matches}"
    return matches[0]


# -- Given --------------------------------------------------------------------


@given("strict provenance is on")
def strict_on(world):
    world.monkeypatch.setenv("RELATEDB_DREAM_STRICT_PROVENANCE", "1")


@given("a conversation recorded in a session with no project")
def conversation_without_project(world):
    _record_conversation(world, None)


@given(parsers.parse('a conversation recorded in a session in project "{project}"'))
def conversation_in_project(world, project):
    _record_conversation(world, project)


def _record_conversation(world, project):
    world.turns += 1
    provider = _provider(world, project=project, session=f"s-source-{world.turns}")
    provider.sync_turn(f"We discussed billing, turn {world.turns}", "Noted", agent_context="primary")
    provider.flush_sync()


def _run_pass(world, project, text):
    from relatedb_memory import dream

    provider = _admin(world)
    world.ctx.llm.script({"observations": [{"scope": project, "kind": "decision", "topic": TOPIC, "text": text}]})
    dream.register(world.ctx, provider)
    world.ctx.fire_idle_task(TASK)


@given(parsers.parse('a Dream Mode run in which the model names project "{project}" for the decision "{text}"'))
def given_run(world, project, text):
    _run_pass(world, project, text)


# -- When ---------------------------------------------------------------------


@when(parsers.parse('a Dream Mode run in which the model names project "{project}" for the decision "{text}"'))
def when_run(world, project, text):
    _run_pass(world, project, text)


@when(parsers.parse('a fresh session in project "{project}" asks "{query}"'))
def fresh_session_asks(world, project, query):
    world.answers[project] = _provider(world, project=project).prefetch(query)


@when(parsers.parse('a fresh session with no project asks "{query}"'))
def fresh_session_without_project_asks(world, query):
    world.answers[None] = _provider(world, project=None).prefetch(query)


@when(parsers.parse('the user approves the held back decision "{text}"'))
def approve(world, text):
    provider = _admin(world)
    provider.approve_held_back(_find(provider, text)["id"])


@when(parsers.parse('the user reassigns the held back decision "{text}" to project "{project}"'))
def reassign(world, text, project):
    provider = _admin(world)
    provider.reassign_held_back(_find(provider, text)["id"], project)


@when(parsers.parse('the user rejects the held back decision "{text}"'))
def reject(world, text):
    provider = _admin(world)
    provider.reject_held_back(_find(provider, text)["id"])


# -- Then ---------------------------------------------------------------------


@then(parsers.parse('one decision is held back with reason "{reason}" and text "{text}"'))
def one_held_back(world, reason, text):
    item = _find(_admin(world), text)
    assert item["reason"] == reason and item["status"] == "pending"


@then("no decision is held back")
def none_held_back(world):
    assert [item for item in _held(_admin(world)) if item["status"] == "pending"] == []


@then(parsers.parse('the answer in project "{project}" contains "{text}"'))
def answer_contains(world, project, text):
    assert text in world.answers[project]


@then(parsers.parse('the answer in project "{project}" does not contain "{text}"'))
def answer_lacks(world, project, text):
    assert text not in world.answers[project]


@then(parsers.parse('the answer with no project does not contain "{text}"'))
def answer_without_project_lacks(world, text):
    assert text not in world.answers[None]


@then(parsers.parse('no USER.md proposal mentions "{text}"'))
def no_proposal_mentions(world, text):
    assert all(text not in p["text"] for p in _admin(world).dream_proposals())
    user_md = world.home / "memories" / "USER.md"
    assert not user_md.exists() or text not in user_md.read_text(encoding="utf-8")
