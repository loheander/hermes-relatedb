"""``relatedb_cypher`` runs on a connection that cannot write (ADR-0022, #138)."""

from __future__ import annotations

import json

import pytest

from relatedb_memory import provider as provider_mod
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider

DIM = 4

# Each statement writes, or is a writing procedure call. With the keyword check bypassed,
# the database itself has to refuse them.
MUTATIONS = [
    "CREATE (:Entity {key: 'evil'})",
    "MERGE (:Entity {key: 'evil'})",
    "MATCH (e:Entity) SET e.hacked = true",
    "MATCH (e:Entity) REMOVE e.key",
    "MATCH (e:Entity) DETACH DELETE e",
    "MATCH (e:Entity) DELETE e",
    "CREATE INDEX evil_idx FOR (e:Entity) ON (e.key)",
    "DROP INDEX fact_slot IF EXISTS",
    "MATCH (e:Entity) CALL apoc.create.addLabels(e, ['Evil']) YIELD node RETURN node",
    "MATCH (a:Entity), (b:Entity) CALL apoc.merge.relationship(a, 'EVIL', {}, {}, b) YIELD rel RETURN rel",
    "MATCH (e:Entity) CALL db.create.setNodeVectorProperty(e, 'v', [1.0, 2.0, 3.0, 4.0]) RETURN e",
]


@pytest.fixture
def provider(tmp_path):
    p = RelateDBMemoryProvider()
    p.initialize("s", hermes_home=str(tmp_path), embedder=FakeEmbedder(dim=DIM))
    yield p
    p.shutdown()


def _call(provider, query, **params):
    return json.loads(provider.handle_tool_call("relatedb_cypher", {"query": query, "params": params}))


def _snapshot(store):
    return {
        "entities": store.run("MATCH (e:Entity) RETURN e.key AS key, keys(e) AS props ORDER BY key"),
        "labels": sorted(r["l"] for r in store.run("MATCH (n) UNWIND labels(n) AS l RETURN DISTINCT l")),
        "rels": store.run("MATCH ()-[r]->() RETURN count(r) AS n"),
        "nodes": store.run("MATCH (n) RETURN count(n) AS n"),
    }


def test_mutations_fail_on_the_connection_even_without_the_keyword_check(provider, monkeypatch):
    provider.store.run("CREATE (:Entity {key: 'seed'})")
    before = _snapshot(provider.store)
    # Bypass the early, friendly keyword check: the database must refuse on its own.
    monkeypatch.setattr(provider_mod, "_validate_read_only_cypher", lambda query: None)
    for query in MUTATIONS:
        result = _call(provider, query)
        assert "error" in result and "rows" not in result, query
    assert _snapshot(provider.store) == before


def test_store_level_read_only_run_refuses_writes(provider):
    provider.store.run("CREATE (:Entity {key: 'seed'})")
    before = _snapshot(provider.store)
    for query in MUTATIONS:
        with pytest.raises(Exception):
            provider.store.run_read_only(query)
    assert _snapshot(provider.store) == before


def test_keyword_check_still_gives_the_early_error(provider):
    result = _call(provider, "CREATE (:Entity {key: 'evil'})")
    assert "Mutating Cypher keyword" in result["error"]


def test_reads_see_the_writers_committed_state(provider):
    assert _call(provider, "MATCH (e:Entity) RETURN count(e) AS n")["rows"] == [{"n": 0}]
    provider.store.run("CREATE (:Entity {key: 'one'})")
    assert _call(provider, "MATCH (e:Entity) RETURN count(e) AS n")["rows"] == [{"n": 1}]
    provider.store.run("CREATE (:Entity {key: 'two'})")
    rows = _call(provider, "MATCH (e:Entity) WHERE e.key = $key RETURN e.key AS key", key="two")["rows"]
    assert rows == [{"key": "two"}]
    assert _call(provider, "MATCH (e:Entity) RETURN count(e) AS n")["rows"] == [{"n": 2}]


def test_read_sees_a_committed_transaction(provider):
    store = provider.store
    with store.transaction():
        store.submit(lambda conn: conn.execute("CREATE (:Entity {key: 'tx'})"))
    assert _call(provider, "MATCH (e:Entity {key: 'tx'}) RETURN count(e) AS n")["rows"] == [{"n": 1}]


def test_tool_is_still_documented_as_unscoped(provider):
    desc = next(t for t in provider.get_tool_schemas() if t["function"]["name"] == "relatedb_cypher")
    assert "unscoped admin tool" in desc["function"]["description"]
