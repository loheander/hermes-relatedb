"""Captured facts embed exactly the text they show; long text is chunked (#133, ADR-0021)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from relatedb_memory import config as cfg
from relatedb_memory.embedder import MAX_EMBED_CHARS, FakeEmbedder, chunk_text
from relatedb_memory.provider import RelateDBMemoryProvider
from relatedb_memory.store import RelateStore
from tools.migrate_embeddings import reembed_captured

DIM = 16
EMB = FakeEmbedder(dim=DIM)


def _provider(tmp_path: Path) -> RelateDBMemoryProvider:
    p = RelateDBMemoryProvider()
    p.initialize("s1", hermes_home=str(tmp_path), embedder=EMB, agent_context="primary")
    return p


def _facts(p: RelateDBMemoryProvider) -> list[dict]:
    return list(
        p.store.run("MATCH (f:Fact) RETURN f.id AS id, f.text AS text, f.embedding AS vec, f.origin AS origin ORDER BY f.id")
    )


def _vals(v) -> list[float]:
    return list(getattr(v, "values", v))


def _close(a, b) -> bool:
    a, b = _vals(a), _vals(b)
    return len(a) == len(b) and all(math.isclose(x, y, abs_tol=1e-6) for x, y in zip(a, b, strict=True))


def test_turn_vector_is_the_shown_user_text(tmp_path):
    p = _provider(tmp_path)
    try:
        p.sync_turn("I prefer pour-over coffee", "Noted, espresso machines are loud.")
        p.flush_sync()
        (fact,) = _facts(p)
        assert fact["text"] == "I prefer pour-over coffee"
        assert _close(fact["vec"], EMB.embed_one(fact["text"]))
    finally:
        p.shutdown()


def test_assistant_only_match_does_not_return_the_users_message(tmp_path):
    p = _provider(tmp_path)
    try:
        reply = "Espresso machines are loud and need descaling."
        p.sync_turn("which editor do I use every day?", reply)
        p.flush_sync()
        # The user's words find the fact; the reply's words, which it does not show, do not.
        by_user = json.loads(p.handle_tool_call("relatedb_recall", {"query": "which editor do I use every day?", "k": 3}))
        assert [h["text"] for h in by_user["results"]] == ["which editor do I use every day?"]
        (fact,) = _facts(p)
        similarity = sum(a * b for a, b in zip(_vals(fact["vec"]), EMB.embed_query(reply), strict=True))
        assert similarity < 0.6
        # The assistant's reply is still kept in the episode.
        eps = list(p.store.run("MATCH (e:Episode) RETURN e.text AS t"))
        assert any(reply in e["t"] for e in eps)
    finally:
        p.shutdown()


def test_assistant_only_turn_captures_nothing(tmp_path):
    # ADR-0024 capture rules: a turn with no user text is neither an episode nor a fact,
    # so there is no assistant-only text to embed.
    p = _provider(tmp_path)
    try:
        p.sync_turn("  ", "Only the assistant spoke.")
        p.flush_sync()
        assert _facts(p) == []
    finally:
        p.shutdown()


def test_chunk_text_never_cuts_text():
    text = ("Sentence number one is here. " * 200).strip()
    pieces = chunk_text(text, 500)
    assert len(pieces) > 1
    assert "".join(pieces) == text
    assert all(len(piece) <= 500 for piece in pieces)
    assert chunk_text("short") == ["short"]
    assert chunk_text("") == []
    hard = "x" * 2500
    assert "".join(chunk_text(hard, 1000)) == hard
    with pytest.raises(ValueError):
        chunk_text("a", 0)


def test_long_turn_is_chunked_into_facts_each_embedding_its_text(tmp_path):
    p = _provider(tmp_path)
    try:
        long = " ".join(f"word{i}" for i in range(1000))
        assert len(long) > MAX_EMBED_CHARS * 2
        p.sync_turn(long, "ok")
        p.flush_sync()
        facts = _facts(p)
        assert len(facts) >= 3
        ordered = sorted(facts, key=lambda f: long.find(f["text"]))
        assert " ".join(f["text"] for f in ordered) == long
        for fact in facts:
            assert len(fact["text"]) <= MAX_EMBED_CHARS
            assert _close(fact["vec"], EMB.embed_one(fact["text"]))
        episodes = {r["ep"] for r in p.store.run("MATCH (f:Fact)-[:FROM]->(e:Episode) RETURN e.id AS ep")}
        assert len(episodes) == 1
    finally:
        p.shutdown()


def test_pre_compress_embeds_each_user_message_separately(tmp_path):
    p = _provider(tmp_path)
    try:
        p.on_pre_compress(
            [
                {"role": "user", "content": "first user line of the range"},
                {"role": "assistant", "content": "assistant answer"},
                {"role": "user", "content": "second user line of the range"},
            ]
        )
        facts = _facts(p)
        assert sorted(f["text"] for f in facts) == ["first user line of the range", "second user line of the range"]
        assert {f["origin"] for f in facts} == {"pre_compress"}
        for fact in facts:
            assert _close(fact["vec"], EMB.embed_one(fact["text"]))
    finally:
        p.shutdown()


def _legacy_store(tmp_path: Path) -> Path:
    config = cfg.resolve_config(tmp_path, env_get={}.get)
    t = "2026-11-17T00:00:00Z"
    with RelateStore.open(config, embedding_dim=DIM) as store:
        store.record_episode(episode_id="ep", session="s", kind="message", at=t, text="User: hi\nAssistant: yo")
        store.record_fact(
            fact_id="old", text="hi", slot="turn/s/1", valid_from=t, recorded_at=t, episode_id="ep",
            embedding=EMB.embed_one("User: hi\nAssistant: yo"), origin="turn",
        )
        store.record_fact(
            fact_id="long", text="y" * (MAX_EMBED_CHARS + 5), slot="turn/s/2", valid_from=t, recorded_at=t,
            episode_id="ep", embedding=EMB.embed_one("whatever"), origin="turn",
        )
        store.record_fact(
            fact_id="kept", text="deliberate", slot="pref/x", valid_from=t, recorded_at=t, episode_id="ep",
            embedding=EMB.embed_one("other"), origin="remember",
        )
    return config.db_path


def _vecs(db: Path) -> dict[str, list[float]]:
    config = cfg.resolve_config(db.parent, env_get={"RELATEDB_DB_PATH": str(db)}.get)
    with RelateStore.open(config, embedding_dim=DIM) as store:
        return {r["id"]: _vals(r["vec"]) for r in store.run("MATCH (f:Fact) RETURN f.id AS id, f.embedding AS vec")}


def test_migration_dry_run_changes_nothing_and_reports(tmp_path):
    db = _legacy_store(tmp_path)
    before = _vecs(db)
    res = reembed_captured(db, embedder=EMB, dry_run=True)
    assert (res.captured_count, res.updated_count, res.over_window) == (2, 0, ("long",))
    assert res.backup_path is None
    assert _vecs(db) == before


def test_migration_reembeds_only_captured_facts_from_shown_text(tmp_path):
    db = _legacy_store(tmp_path)
    before = _vecs(db)
    res = reembed_captured(db, embedder=EMB, backup=True)
    assert res.updated_count == 2 and res.backup_path is not None and res.backup_path.exists()
    after = _vecs(db)
    assert _close(after["old"], EMB.embed_one("hi"))
    assert _close(after["long"], EMB.embed_one("y" * (MAX_EMBED_CHARS + 5)))
    assert after["kept"] == before["kept"]
