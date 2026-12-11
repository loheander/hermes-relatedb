"""Store revision, conflicts, rollback and correction validation (#72, ADR-0012)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from relatedb_memory import config as cfg
from relatedb_memory import dream
from relatedb_memory.provider import _format_recall_block
from relatedb_memory.store import NO_CONFIRMED_DECISION, RelateStore

T = "2026-03-01T00:00:00Z"
Q = [1.0, 0.0, 0.0, 0.0]


@pytest.fixture
def store(tmp_path):
    with RelateStore.open(cfg.resolve_config(tmp_path, env_get={}.get), embedding_dim=4) as opened:
        opened.record_episode(episode_id="e1", session="s", kind="message", at=T, text="one")
        yield opened


def _fact(store, fact_id, slot, *, text=None, vec=Q, at=T, **kwargs):
    store.record_fact(
        fact_id=fact_id, text=text or f"text {fact_id}", slot=slot, valid_from=at, recorded_at=at,
        episode_id="e1", embedding=vec, **kwargs,
    )


def test_revision_grows_with_each_write_that_changes_the_graph(store):
    assert store.revision() == 0
    _fact(store, "a", "s/a")
    first = store.revision()
    _fact(store, "b", "s/a", at="2026-03-02T00:00:00Z")  # supersedes a
    second = store.revision()
    store.retract_slot(slot="s/a", valid_to=T, closed_at=T)
    third = store.revision()
    assert 0 < first < second < third
    rows = {r["id"]: r["rev"] for r in store.run("MATCH (f:Fact) RETURN f.id AS id, f.revision AS rev")}
    assert rows["a"] == second and rows["b"] == third  # a closed by b's write, b closed by the retraction


def test_replaying_a_write_that_changes_nothing_leaves_the_revision(store):
    _fact(store, "a", "s/a")
    before = store.revision()
    _fact(store, "a", "s/a")
    assert store.retract_slot(slot="s/none", valid_to=T, closed_at=T) == 0
    assert store.close_fact(fact_id="missing", valid_to=T, closed_at=T) == 0
    assert store.revision() == before


def test_close_fact_closes_one_open_fact_and_counts_the_write(store):
    _fact(store, "a", "s/a")
    before = store.revision()
    assert store.close_fact(fact_id="a", valid_to=T, closed_at=T) == 1
    assert store.close_fact(fact_id="a", valid_to=T, closed_at=T) == 0
    assert store.revision() == before + 1


def test_conflict_edge_keeps_both_open_and_recall_pulls_in_the_partner(store):
    _fact(store, "a", "s/a", text="vim", vec=Q)
    _fact(store, "b", "s/b", text="vscode", vec=[0.0, 1.0, 0.0, 0.0])
    store.record_conflict(fact_id="b", other_id="a", detected_at=T)
    store.record_conflict(fact_id="b", other_id="a", detected_at=T)  # a repeat adds nothing
    assert store.run("MATCH (:Fact)-[c:CONFLICTS_WITH]->(:Fact) RETURN count(c) AS n") == [{"n": 1}]
    hits = store.vector_recall([0.0, 1.0, 0.0, 0.0], k=1, captured_share=1, observation_share=1)
    by_id = {h["id"]: h for h in hits}
    assert set(by_id) == {"a", "b"}, "the partner is shown even past k"
    assert by_id["a"]["conflicts"] == ["b"] and by_id["b"]["conflicts"] == ["a"]
    block = _format_recall_block(hits)
    assert all("conflict=unresolved" in line for line in block.splitlines()[1:])


def test_a_closed_partner_ends_the_conflict_in_recall(store):
    _fact(store, "a", "s/a")
    _fact(store, "b", "s/b")
    store.record_conflict(fact_id="b", other_id="a", detected_at=T)
    store.close_fact(fact_id="a", valid_to=T, closed_at=T)
    hits = store.vector_recall(Q, k=5)
    assert [h["id"] for h in hits] == ["b"] and "conflicts" not in hits[0]


def _completed_run(store, run_id="dr-1", **extra):
    props = {"id": run_id, "outcome": "completed", "dryRun": False, "startedAt": T, **extra}
    store.run("MERGE (r:DreamRun {id: $id}) SET r += $props", id=run_id, props=props)


def test_rollback_closes_only_open_facts_of_the_run_and_removes_its_conflicts(store):
    _completed_run(store)
    _fact(store, "orig", "s/x", text="orig")
    _fact(store, "d1", "s/y", origin="dream", run_id="dr-1")
    _fact(store, "d2", "s/z", origin="dream", run_id="dr-1")
    store.record_conflict(fact_id="d2", other_id="orig", detected_at=T)
    store.close_fact(fact_id="d2", valid_to=T, closed_at=T)
    before_closed = store.run("MATCH (f:Fact {id: 'd2'}) RETURN f.closedAt AS c")
    out = dream.rollback_run(store, "dr-1", now="2026-04-01T00:00:00Z")
    assert out["closed"] == ["d1"] and out["conflicts_removed"] == 1
    states = {r["id"]: r["closed"] for r in store.run("MATCH (f:Fact) RETURN f.id AS id, f.closedAt AS closed")}
    assert states["orig"] is None and states["d1"] == "2026-04-01T00:00:00Z"
    assert states["d2"] == before_closed[0]["c"], "an already closed fact keeps its own closedAt"
    assert store.run("MATCH (r:DreamRun {id: 'dr-1'}) RETURN r.rolledBackAt AS at") == [{"at": "2026-04-01T00:00:00Z"}]
    assert store.run("MATCH (f:Fact) RETURN count(f) AS n") == [{"n": 3}], "nothing is deleted"


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (lambda s: None, "no Dream run"),
        (lambda s: _completed_run(s, outcome="failed"), "nothing to roll back"),
        (lambda s: _completed_run(s, dryRun=True), "nothing to roll back"),
        (lambda s: _completed_run(s, rolledBackAt=T), "already rolled back"),
    ],
)
def test_rollback_refuses_a_run_it_cannot_roll_back(store, setup, message):
    setup(store)
    with pytest.raises(ValueError, match=message):
        dream.rollback_run(store, "dr-1")


def test_rolled_back_slot_without_open_fact_reads_no_confirmed_decision(store):
    _completed_run(store)
    _fact(store, "d1", "s/db", text="Postgres", origin="dream", run_id="dr-1")
    store.run("MATCH (f:Fact {id: 'd1'}), (r:DreamRun {id: 'dr-1'}) MERGE (f)-[:PROPOSED_BY]->(r)")
    dream.rollback_run(store, "dr-1")
    hits = store.vector_recall(Q, k=3)
    assert [(h["text"], h["slot"]) for h in hits] == [(NO_CONFIRMED_DECISION, "s/db")]
    block = _format_recall_block(hits)
    assert "No confirmed decision for s/db" in block and "Postgres" not in block
    _fact(store, "n1", "s/db", text="SQLite", at="2026-05-01T00:00:00Z")
    assert [h["text"] for h in store.vector_recall(Q, k=3)] == ["SQLite"], "a new decision ends the marker"


def test_unconfirmed_slots_only_fill_the_room_the_facts_leave(store):
    _completed_run(store)
    _fact(store, "d1", "s/db", origin="dream", run_id="dr-1")
    store.run("MATCH (f:Fact {id: 'd1'}), (r:DreamRun {id: 'dr-1'}) MERGE (f)-[:PROPOSED_BY]->(r)")
    dream.rollback_run(store, "dr-1")
    _fact(store, "k1", "s/k1")
    assert [h["id"] for h in store.vector_recall(Q, k=1)] == ["k1"]


@pytest.mark.parametrize(
    ("proposal", "fragment"),
    [
        ({"kind": "correction", "text": "t", "source_episodes": ["e"]}, "needs corrects"),
        ({"kind": "correction", "text": "t", "source_episodes": ["e"], "corrects": []}, "needs corrects"),
        ({"kind": "correction", "text": "t", "source_episodes": ["e"], "corrects": ["f"]}, "certainty"),
        ({"kind": "correction", "text": "t", "source_episodes": ["e"], "corrects": ["f"], "certainty": "maybe"}, "certainty"),
        ({"kind": "correction", "text": "t", "source_episodes": ["e"], "corrects": ["f"], "certainty": "ambiguous"}, "needs the slot"),
        ({"kind": "correction", "text": "t", "source_episodes": ["e"], "corrects": ["f"], "certainty": "clear", "slot": "s"}, "omit slot"),
        ({"kind": "fact", "slot": "s", "text": "t", "source_episodes": ["e"], "corrects": ["f"]}, "belong to a correction"),
    ],
)
def test_malformed_corrections_are_rejected_in_validation(proposal, fragment):
    _every, valid, rejected = dream.validate_proposals({"proposals": [proposal]}, ["e"])
    assert valid == [] and fragment in rejected[0]["reason"]


def test_well_formed_corrections_pass_validation():
    clear = {"kind": "correction", "text": "t", "source_episodes": ["e"], "corrects": ["f"], "certainty": "clear"}
    ambiguous = {**clear, "certainty": "ambiguous", "slot": "s/n"}
    _every, valid, rejected = dream.validate_proposals({"proposals": [clear, ambiguous]}, ["e"])
    assert valid == [clear, ambiguous] and rejected == []


def test_an_inferred_fact_never_replaces_an_explicit_correction_in_its_slot(store):
    _fact(store, "c", "s/db", text="PostgreSQL", origin="correction")
    revision = store.revision()
    proposal = {"kind": "fact", "slot": "s/db", "text": "MySQL", "source_episodes": ["e1"], "id": "f-x", "vec": "[]"}
    outcome = _assess(store, proposal, revision)
    assert outcome[0] == dream.CONTRADICTS_EXPLICIT


def test_a_slot_changed_after_the_run_read_it_is_stale_before_anything_else(store):
    _fact(store, "c", "s/db", text="PostgreSQL", origin="correction")
    revision = store.revision()
    _fact(store, "c2", "s/db", text="SQLite", origin="correction", at="2026-03-02T00:00:00Z")
    proposal = {"kind": "fact", "slot": "s/db", "text": "MySQL", "source_episodes": ["e1"]}
    assert _assess(store, proposal, revision)[0] == dream.STALE_REVISION
    assert _assess(store, proposal, store.revision())[0] == dream.CONTRADICTS_EXPLICIT


def test_ambiguous_correction_in_the_slot_of_its_target_is_refused(store):
    _fact(store, "t", "s/ed", text="vim")
    proposal = {"kind": "correction", "corrects": ["t"], "certainty": "ambiguous", "slot": "s/ed",
                "text": "vscode", "source_episodes": ["e1"]}
    assert _assess(store, proposal, store.revision())[0] == "ambiguous_same_slot"


def test_a_clear_correction_spanning_two_slots_or_none_is_refused(store):
    _fact(store, "t1", "s/a")
    _fact(store, "t2", "s/b")
    store.record_fact(fact_id="t3", text="x", slot=None, valid_from=T, recorded_at=T, episode_id="e1")
    base = {"kind": "correction", "certainty": "clear", "text": "new", "source_episodes": ["e1"]}
    revision = store.revision()
    assert _assess(store, {**base, "corrects": ["t1", "t2"]}, revision)[0] == "sources_span_slots"
    assert _assess(store, {**base, "corrects": ["t3"]}, revision)[0] == "source_unslotted"
    assert _assess(store, {**base, "corrects": ["t1"]}, revision) == (None, {"slot": "s/a", "targets": ["t1"]})


def test_already_covered_ignores_case_and_surrounding_spaces(store):
    _fact(store, "t", "s/a", text="old")
    _fact(store, "o", "s/other", text="  Alpha uses PostgreSQL. ")
    proposal = {"kind": "correction", "certainty": "clear", "corrects": ["t"], "text": "alpha uses postgresql.",
                "source_episodes": ["e1"]}
    assert _assess(store, proposal, store.revision())[0] == "already_covered"


def _assess(store, proposal, revision):
    return store.submit(lambda conn: dream._assess(conn, proposal, revision))


def test_relatedb_correct_is_offered_and_dream_off_adds_no_dream_state(tmp_path):
    from relatedb_memory.embedder import FakeEmbedder
    from relatedb_memory.provider import RelateDBMemoryProvider

    provider = RelateDBMemoryProvider()
    provider.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=4))
    try:
        names = [s["function"]["name"] for s in provider.get_tool_schemas()]
        assert "relatedb_correct" in names
        json.loads(provider.handle_tool_call("relatedb_remember", {"slot": "p/x", "text": "one"}))
        assert json.loads(provider.handle_tool_call("relatedb_correct", {"slot": "p/x", "text": ""}))["error"]
        assert provider.store.run("MATCH (r:DreamRun) RETURN count(r) AS n") == [{"n": 0}]
        block = provider.prefetch("what is x")
        assert block.startswith("[RelateDB Memory]") and "conflict" not in block and NO_CONFIRMED_DECISION not in block
    finally:
        provider.shutdown()


def test_cli_rollback_without_a_provider_opens_the_store_itself(tmp_path, monkeypatch, capsys):
    import yaml

    import cli

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / cfg.CONFIG_FILENAME).write_text(
        yaml.safe_dump({"memory": {cfg.PROVIDER_NAME: {"dream": True}}}), encoding="utf-8"
    )
    from relatedb_memory.embedder import FakeEmbedder

    embedder = FakeEmbedder(dim=4)
    with RelateStore.open(cfg.resolve_config(str(home)), embedding_dim=4) as opened:
        opened.record_episode(episode_id="e1", session="s", kind="message", at=T, text="one")
        _completed_run(opened)
        _fact(opened, "d1", "s/y", origin="dream", run_id="dr-1")
    assert cli.main(["dream", "--rollback", "dr-1"], embedder=embedder) == 0
    assert json.loads(capsys.readouterr().out)["closed"] == ["d1"]
    assert cli.main(["dream", "--rollback", "dr-1"], embedder=embedder) == 1
    assert "already rolled back" in capsys.readouterr().err
    assert cli.main(["dream", "--rollback", "dr-nope"], embedder=embedder) == 1


def test_rollback_closes_the_observations_an_observation_run_derived(store):
    _completed_run(store, mode=dream.OBSERVATION_RUN_MODE)
    _fact(store, "o1", "s/o", origin="dream", run_id="dr-1")
    _fact(store, "keep", "s/k")
    out = dream.rollback_run(store, "dr-1", now="2026-04-01T00:00:00Z")
    assert out["closed"] == ["o1"]
    states = {r["id"]: r["closed"] for r in store.run("MATCH (f:Fact) RETURN f.id AS id, f.closedAt AS closed")}
    assert states["o1"] == "2026-04-01T00:00:00Z" and states["keep"] is None


def test_rollback_closes_observations_stored_before_they_carried_a_run_id(store):
    _completed_run(store, mode=dream.OBSERVATION_RUN_MODE)
    _fact(store, "o1", "s/o", origin="dream")
    store.run("MATCH (f:Fact {id: 'o1'}), (r:DreamRun {id: 'dr-1'}) SET f:Observation MERGE (f)-[:PROPOSED_BY]->(r)")
    assert dream.rollback_run(store, "dr-1")["closed"] == ["o1"]
