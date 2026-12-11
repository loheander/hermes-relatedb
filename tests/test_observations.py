"""Observation storage, recall share and duplicate flagging (#71, ADR-0011)."""

from __future__ import annotations

import pytest

from relatedb_memory import config as cfg
from relatedb_memory.dream import observation_id
from relatedb_memory.provider import _format_recall_block
from relatedb_memory.store import RelateStore

T = "2026-03-01T00:00:00Z"
Q = [1.0, 0.0, 0.0, 0.0]


@pytest.fixture
def store(tmp_path):
    with RelateStore.open(cfg.resolve_config(tmp_path, env_get={}.get), embedding_dim=4) as opened:
        opened.record_episode(episode_id="e1", session="s", kind="message", at=T, text="one")
        opened.record_episode(episode_id="e2", session="s", kind="message", at=T, text="two")
        yield opened


def _observe(store, oid, *, kind="statement", speaker="user", vec=Q, sources=("e1",), text=None):
    store.record_observation(
        observation_id=oid, text=text or f"text {oid}", kind=kind, speaker=speaker, sources=list(sources),
        episodes=[s for s in sources if s.startswith("e")], recorded_at=T, embedding=vec,
    )


def test_record_observation_rejects_what_the_schema_forbids(store):
    with pytest.raises(ValueError, match="kind"):
        _observe(store, "o", kind="prophecy")
    with pytest.raises(ValueError, match="speaker"):
        _observe(store, "o", speaker="robot")
    with pytest.raises(ValueError, match="decision"):
        _observe(store, "o", kind="decision", speaker="assistant")
    with pytest.raises(ValueError, match="source"):
        store.record_observation(
            observation_id="o", text="x", kind="statement", speaker="user", sources=[], episodes=[],
            recorded_at=T,
        )
    assert store.run("MATCH (o:Observation) RETURN o.id AS id") == []


def test_observation_is_a_fact_with_support_and_links(store):
    _observe(store, "o1", sources=("e1", "e2"))
    _observe(store, "o1", sources=("e1", "e2"))  # a merge: nothing new
    rows = store.run(
        "MATCH (o:Fact:Observation) RETURN o.id AS id, o.origin AS origin, o.support AS support, "
        "COLLECT { MATCH (o)-[:DERIVED_FROM]->(s) RETURN s.id ORDER BY s.id } AS sources"
    )
    assert rows == [{"id": "o1", "origin": "dream", "support": 2, "sources": ["e1", "e2"]}]


def test_observation_id_ignores_case_whitespace_and_source_order():
    assert observation_id("decision", "user", "Ship  it", ["b", "a"]) == observation_id(
        "decision", "user", "ship it", ["a", "b"]
    )
    assert observation_id("decision", "user", "ship it", ["a"]) != observation_id("question", "user", "ship it", ["a"])


def test_recall_without_observations_is_unchanged(store):
    store.record_fact(fact_id="f", text="a fact", slot="s/a", valid_from=T, recorded_at=T, episode_id="e1",
                      embedding=Q, origin="remember")
    hits = store.vector_recall(Q, k=8)
    assert [h["id"] for h in hits] == ["f"]
    assert "kind" not in hits[0]


@pytest.mark.parametrize("k,share,cap", [(8, 0.25, 2), (8, 0.0, 0), (4, 0.1, 1), (8, 1.0, 5)])
def test_observations_fill_at_most_their_share(store, k, share, cap):
    for i in range(5):
        _observe(store, f"o{i}", vec=[1.0, 0.01 * i, 0.0, 0.0], sources=("e1",), text=f"obs {i}",
                 kind=("statement", "question", "assumption", "interpretation", "decision")[i])
    hits = store.vector_recall(Q, k=k, observation_share=share)
    assert len(hits) == min(cap, 5)


def test_observations_come_after_other_facts_and_use_only_the_room_left(store):
    for i in range(3):
        store.record_fact(fact_id=f"r{i}", text=f"remembered {i}", slot=f"s/{i}", valid_from=T, recorded_at=T,
                          episode_id="e1", embedding=[1.0, 0.5, 0.0, 0.0], origin="remember")
    _observe(store, "o1", vec=Q)
    hits = store.vector_recall(Q, k=4, observation_share=1.0)
    assert [h["id"] for h in hits] == ["r0", "r1", "r2", "o1"]
    assert [h["id"] for h in store.vector_recall(Q, k=3, observation_share=1.0)] == ["r0", "r1", "r2"]


def test_user_observations_precede_assistant_ones_at_any_score(store):
    _observe(store, "assistant", speaker="assistant", kind="interpretation", vec=Q)
    _observe(store, "user", speaker="user", vec=[1.0, 0.9, 0.0, 0.0])
    hits = store.vector_recall(Q, k=8, observation_share=0.5)
    assert [h["id"] for h in hits] == ["user", "assistant"]
    assert hits[0]["speaker"] == "user" and hits[0]["support"] == 1


def test_recall_block_prints_kind_speaker_and_support(store):
    _observe(store, "o1", kind="assumption", speaker="assistant", text="Maybe Postgres")
    block = _format_recall_block(store.vector_recall(Q, k=8))
    line = next(ln for ln in block.splitlines() if "Maybe Postgres" in ln)
    assert "kind=assumption" in line and "speaker=assistant" in line and "support=1" in line


def test_duplicates_are_flagged_only_between_observations_of_the_same_kind(store):
    _observe(store, "q", kind="question", text="should we use Postgres?")
    _observe(store, "s", kind="statement", text="we use Postgres")
    _observe(store, "s2", kind="statement", text="we do use Postgres", sources=("e2",))
    store.record_fact(fact_id="f", text="we use Postgres", slot=None, valid_from=T, recorded_at=T,
                      episode_id="e1", embedding=Q, origin="remember")
    store.dedupe_facts(0.9)
    edges = store.run("MATCH (a)-[:DUPLICATE_OF]->(b) RETURN a.id AS dup, b.id AS canon")
    assert [(e["dup"], e["canon"]) for e in edges] == [("s2", "s")]
