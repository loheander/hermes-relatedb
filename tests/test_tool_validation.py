"""Tool arguments and timestamps are validated, and background failures are logged (#137)."""

from __future__ import annotations

import json
import logging

import pytest

from relatedb_memory import provider as provider_mod
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import MAX_RECALL_K, RelateDBMemoryProvider


@pytest.fixture
def provider(tmp_path):
    p = RelateDBMemoryProvider()
    p.initialize("s1", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=4))
    yield p
    p.shutdown()


def call(provider, name, args):
    return json.loads(provider.handle_tool_call(name, args))


@pytest.mark.parametrize(
    ("tool", "args", "named"),
    [
        ("relatedb_remember", {"slot": "a/b"}, "text"),
        ("relatedb_remember", {"text": "x"}, "slot"),
        ("relatedb_remember", {"text": "x", "slot": "a/b", "about": "not-a-list"}, "about"),
        ("relatedb_remember", {"text": 5, "slot": "a/b"}, "text"),
        ("relatedb_correct", {"slot": "a/b"}, "text"),
        ("relatedb_correct", {"text": "x"}, "slot"),
        ("relatedb_recall", {}, "query"),
        ("relatedb_recall", {"query": "x", "k": "many"}, "k"),
        ("relatedb_recall", {"query": "x", "k": 0}, "k"),
        ("relatedb_recall", {"query": "x", "k": True}, "k"),
        ("relatedb_as_of", {"on": "2026-04-01"}, "slot"),
        ("relatedb_as_of", {"slot": "a/b"}, "on"),
        ("relatedb_as_of", {"slot": "a/b", "on": "last tuesday"}, "on"),
        ("relatedb_as_of", {"slot": "a/b", "on": 20260401}, "on"),
        ("relatedb_cypher", {}, "query"),
        ("relatedb_cypher", {"query": "MATCH (n) RETURN n", "params": [1]}, "params"),
        ("relatedb_forget", {"slot": 3}, "slot"),
        ("relatedb_provenance", {"fact_id": ["x"]}, "fact_id"),
    ],
)
def test_bad_arguments_return_a_json_error_naming_the_argument(provider, tool, args, named):
    out = call(provider, tool, args)
    assert f"'{named}'" in out["error"]


def test_every_tool_survives_empty_and_malformed_arguments(provider):
    for name in provider_mod.RelateDBMemoryProvider._TOOL_HANDLERS:
        for arguments in ({}, None, "not json", "[1, 2]", "42"):
            out = json.loads(provider.handle_tool_call(name, arguments))
            assert "error" in out or "status" in out or "results" in out or "lineage" in out, (name, arguments)


def test_unexpected_handler_failure_becomes_a_json_error_and_is_logged(provider, monkeypatch, caplog):
    def boom(*_a, **_k):
        raise RuntimeError("store exploded")

    monkeypatch.setattr(provider.store, "retract_slot", boom)
    with caplog.at_level(logging.WARNING, logger="relatedb_memory.provider"):
        out = call(provider, "relatedb_forget", {"slot": "a/b"})
    assert "store exploded" in out["error"]
    assert any("relatedb_forget" in r.getMessage() and r.exc_info for r in caplog.records)


def test_invalid_valid_from_is_refused_and_nothing_is_stored(provider):
    out = call(provider, "relatedb_remember", {"text": "x", "slot": "a/b", "valid_from": "soon"})
    assert "'valid_from'" in out["error"]
    assert provider.store.run("MATCH (f:Fact) RETURN f.id AS id") == []


def test_valid_from_is_stored_as_utc(provider):
    call(provider, "relatedb_remember", {"text": "x", "slot": "a/b", "valid_from": "2026-04-01T10:00:00+02:00"})
    call(provider, "relatedb_remember", {"text": "y", "slot": "a/c", "valid_from": "2026-04-01"})
    call(provider, "relatedb_remember", {"text": "z", "slot": "a/d", "valid_from": "2026-04-01T10:00:00"})
    rows = {r["text"]: r["vf"] for r in provider.store.run("MATCH (f:Fact) RETURN f.text AS text, f.validFrom AS vf")}
    assert rows == {
        "x": "2026-04-01T08:00:00Z",
        "y": "2026-04-01T00:00:00Z",
        "z": "2026-04-01T10:00:00Z",
    }


def _seed(provider):
    """A fact valid from 2026-04-01T08:00Z (written with +02:00) and recorded at that same moment."""
    provider.store.record_episode(episode_id="ep1", session="s1", kind="tool_call", at="2026-04-01T08:00:00Z", text="t")
    provider.store.record_fact(
        fact_id="f1",
        text="owner is Ada",
        slot="project/atlas/owner",
        valid_from="2026-04-01T08:00:00Z",
        recorded_at="2026-04-01T08:00:00Z",
        episode_id="ep1",
    )


def test_as_of_date_only_on(provider):
    _seed(provider)
    before = call(provider, "relatedb_as_of", {"slot": "project/atlas/owner", "on": "2026-03-31"})
    assert before["trueOn"] == [] and before["believedOn"] == []
    # Date-only 2026-04-01 is midnight UTC: before the 08:00Z fact, so it is not yet true or believed.
    same_day = call(provider, "relatedb_as_of", {"slot": "project/atlas/owner", "on": "2026-04-01"})
    assert same_day["trueOn"] == [] and same_day["on"] == "2026-04-01T00:00:00Z"
    after = call(provider, "relatedb_as_of", {"slot": "project/atlas/owner", "on": "2026-04-02"})
    assert after["trueOn"] == ["owner is Ada"] and after["believedOn"] == ["owner is Ada"]


def test_as_of_offset_timestamp_is_compared_in_utc(provider):
    _seed(provider)
    # 09:30+02:00 is 07:30Z: before the fact. As text, "2026-04-01T09:30..." would sort after "...08:00".
    early = call(provider, "relatedb_as_of", {"slot": "project/atlas/owner", "on": "2026-04-01T09:30:00+02:00"})
    assert early["trueOn"] == [] and early["believedOn"] == []
    assert early["on"] == "2026-04-01T07:30:00Z"
    # 10:30+02:00 is 08:30Z: after the fact. As text it would sort after too, so also check a west offset:
    late = call(provider, "relatedb_as_of", {"slot": "project/atlas/owner", "on": "2026-04-01T10:30:00+02:00"})
    assert late["trueOn"] == ["owner is Ada"]
    west = call(provider, "relatedb_as_of", {"slot": "project/atlas/owner", "on": "2026-04-01T03:30:00-05:00"})
    assert west["on"] == "2026-04-01T08:30:00Z" and west["believedOn"] == ["owner is Ada"]


def test_recall_k_is_capped(provider, monkeypatch):
    seen = {}

    def fake_recall(vec, **kwargs):
        seen["k"] = kwargs["k"]
        return []

    monkeypatch.setattr(provider.store, "vector_recall", fake_recall)
    call(provider, "relatedb_recall", {"query": "x", "k": 10_000})
    assert seen["k"] == MAX_RECALL_K
    call(provider, "relatedb_recall", {"query": "x", "k": 3})
    assert seen["k"] == 3
    schema = next(t for t in provider.get_tool_schemas() if t["function"]["name"] == "relatedb_recall")
    k_schema = schema["function"]["parameters"]["properties"]["k"]
    assert k_schema["maximum"] == MAX_RECALL_K and str(MAX_RECALL_K) in k_schema["description"]


def test_prefetch_failure_is_logged_at_warning_with_the_exception(provider, monkeypatch, caplog):
    def boom(*_a, **_k):
        raise RuntimeError("recall blew up")

    monkeypatch.setattr(provider.store, "vector_recall", boom)
    with caplog.at_level(logging.WARNING, logger="relatedb_memory.provider"):
        provider.queue_prefetch("what editor do I use")
        provider.flush_prefetch()
    records = [r for r in caplog.records if "prefetch" in r.getMessage()]
    assert records and records[0].levelno == logging.WARNING
    assert records[0].exc_info and "recall blew up" in str(records[0].exc_info[1])


def test_capture_worker_failure_is_logged_at_warning_with_the_exception(provider, monkeypatch, caplog):
    def boom(*_a, **_k):
        raise RuntimeError("write blew up")

    monkeypatch.setattr(provider.store, "record_episode", boom)
    with caplog.at_level(logging.WARNING, logger="relatedb_memory.provider"):
        provider.sync_turn("remember I like helix", "noted")
        provider.flush_sync()
    records = [r for r in caplog.records if "capturing turn" in r.getMessage()]
    assert records and records[0].levelno == logging.WARNING
    assert records[0].exc_info and "write blew up" in str(records[0].exc_info[1])


def test_on_memory_write_ignores_an_unknown_action(provider, caplog):
    with caplog.at_level(logging.WARNING, logger="relatedb_memory.provider"):
        provider.on_memory_write("explode", "user", "x")
    assert any("unsupported action" in r.getMessage() for r in caplog.records)
    assert provider.store.run("MATCH (f:Fact) RETURN f.id AS id") == []
