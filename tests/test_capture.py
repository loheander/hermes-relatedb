"""Capture filter and prune (#132, ADR-0024)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import relate

from relatedb_memory import capture
from relatedb_memory import config as cfg
from relatedb_memory.embedder import FakeEmbedder
from relatedb_memory.provider import RelateDBMemoryProvider
from relatedb_memory.store import RelateStore

NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
LONG = "I would like the build to run on every push"


def _stamp(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _config(home: Path, **env: str) -> cfg.RelateDBConfig:
    scoped = {f"RELATEDB_{k.upper()}": v for k, v in env.items()}
    return cfg.resolve_config(home, env_get=scoped.get)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def provider(home: Path):
    p = RelateDBMemoryProvider()
    p.initialize("s1", hermes_home=str(home), embedder=FakeEmbedder(dim=4), agent_context="primary")
    yield p
    p.shutdown()


def _count(p: RelateDBMemoryProvider, label: str) -> int:
    return p.store.run(f"MATCH (n:{label}) RETURN count(n) AS c")[0]["c"]


def _turn(p: RelateDBMemoryProvider, user: str, session: str = "s1") -> None:
    p.sync_turn(user, "Understood.", session_id=session)
    p.flush_sync()


def _seed_captured(store: RelateStore, fact_id: str, days_ago: float, *, session: str = "s1", origin: str = "turn") -> None:
    emb = FakeEmbedder(dim=4)
    store.record_episode(episode_id=f"ep-{fact_id}", session=session, kind="message", at=_stamp(days_ago), text=f"User: {fact_id}")
    store.record_fact(
        fact_id=fact_id, text=f"text of {fact_id}", slot=f"turn/{session}/{fact_id}", valid_from=_stamp(days_ago),
        recorded_at=_stamp(days_ago), episode_id=f"ep-{fact_id}", embedding=emb.embed_one(fact_id), origin=origin,
    )


def _open_ids(store: RelateStore) -> set[str]:
    return {r["id"] for r in store.run("MATCH (f:Fact) WHERE f.closedAt IS NULL RETURN f.id AS id")}


# -- filter at capture ---------------------------------------------------------


@pytest.mark.parametrize("text", ["ok thanks", "ok", "Thanks!", "/help me please with this one", "  ", "run tests", "short one"])
def test_trivial_or_short_turn_creates_no_episode_and_no_fact(provider, text):
    _turn(provider, text)
    assert _count(provider, "Episode") == 0
    assert _count(provider, "Fact") == 0


def test_a_slash_command_is_never_captured_even_when_long(provider):
    _turn(provider, "/model set something very long indeed")
    assert _count(provider, "Episode") == 0


def test_a_real_turn_is_captured_as_episode_and_fact(provider):
    _turn(provider, LONG)
    assert _count(provider, "Episode") == 1
    assert _count(provider, "Fact") == 1


def test_capture_min_chars_is_configurable_and_zero_switches_it_off(tmp_path):
    for value, captured in (("5", 1), ("0", 1), ("200", 0)):
        home = tmp_path / f"h{value}"
        home.mkdir()
        p = RelateDBMemoryProvider()
        p.initialize("s1", hermes_home=str(home), embedder=FakeEmbedder(dim=4), agent_context="primary")
        p._config = _config(home, capture_min_chars=value)
        try:
            _turn(p, "run tests")
            assert _count(p, "Fact") == captured
        finally:
            p.shutdown()


def test_zero_min_chars_still_skips_a_trivial_turn(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    p = RelateDBMemoryProvider()
    p.initialize("s1", hermes_home=str(home), embedder=FakeEmbedder(dim=4), agent_context="primary")
    p._config = _config(home, capture_min_chars="0")
    try:
        _turn(p, "thanks")
        assert _count(p, "Episode") == 0
    finally:
        p.shutdown()


def test_an_exact_repeat_in_the_session_keeps_the_episode_but_adds_no_fact(provider):
    _turn(provider, LONG)
    _turn(provider, f"  {LONG.upper()}  ")
    assert _count(provider, "Episode") == 2
    assert _count(provider, "Fact") == 1


def test_the_same_text_in_another_session_is_captured_again(provider):
    _turn(provider, LONG, session="s1")
    _turn(provider, LONG, session="s2")
    assert _count(provider, "Fact") == 2


def test_a_repeat_of_a_closed_captured_fact_is_captured_again(provider):
    _turn(provider, LONG)
    fid = provider.store.run("MATCH (f:Fact) RETURN f.id AS id")[0]["id"]
    provider.store.close_facts([fid], valid_to=_stamp(0), closed_at=_stamp(0))
    _turn(provider, LONG)
    assert _count(provider, "Fact") == 2


def test_pre_compress_stores_one_fact_per_qualifying_user_message(provider):
    provider.on_pre_compress(
        [
            {"role": "user", "content": "Always run make test before pushing"},
            {"role": "assistant", "content": "Understood, I will run make test."},
            {"role": "user", "content": "ok thanks"},
            {"role": "user", "content": "Use uv for every python command here"},
            {"role": "user", "content": "always RUN make test before pushing"},
            {"role": "user", "content": "/compress now please, thank you"},
        ]
    )
    facts = provider.store.run(
        "MATCH (f:Fact)-[:FROM]->(ep:Episode {kind: 'pre_compress'}) RETURN f.text AS text, f.origin AS origin ORDER BY f.id"
    )
    assert [f["text"] for f in facts] == ["Always run make test before pushing", "Use uv for every python command here"]
    assert {f["origin"] for f in facts} == {"pre_compress"}
    assert _count(provider, "Episode") == 1  # the whole range stays as one episode


def test_pre_compress_skips_a_message_already_captured_in_the_session(provider):
    _turn(provider, LONG)
    provider.on_pre_compress([{"role": "user", "content": LONG}])
    assert _count(provider, "Fact") == 1


# -- prune ----------------------------------------------------------------------


def test_plan_closes_by_age_with_history_kept(home):
    config = _config(home)
    with RelateStore.open(config, embedding_dim=4) as store:
        _seed_captured(store, "old", 40)
        _seed_captured(store, "new", 2)
        result = capture.prune(store, config, now=NOW)
        assert [(f["id"], f["reason"]) for f in result["facts"]] == [("old", "age")]
        assert result["closed"] == 1
        assert _open_ids(store) == {"new"}
        # nothing deleted: the closed fact and its episode are still there, with the bi-temporal stamps
        row = store.run("MATCH (f:Fact {id: 'old'}) RETURN f.text AS text, f.validTo AS vt, f.closedAt AS ct")[0]
        assert row["text"] == "text of old" and row["vt"] and row["ct"]
        assert store.run("MATCH (ep:Episode {id: 'ep-old'}) RETURN count(ep) AS c")[0]["c"] == 1
        assert store.run("MATCH (:Fact {id: 'old'})-[:FROM]->(:Episode) RETURN count(*) AS c")[0]["c"] == 1


def test_a_pruned_fact_is_still_visible_as_of_before_it_was_closed(home):
    p = RelateDBMemoryProvider()
    p.initialize("s1", hermes_home=str(home), embedder=FakeEmbedder(dim=4), agent_context="primary")
    try:
        config = _config(home)
        _seed_captured(p.store, "old", 40)
        capture.prune(p.store, config, now=NOW)
        out = json.loads(
            p.handle_tool_call("relatedb_as_of", {"slot": "turn/s1/old", "on": _stamp(39)})
        )
        assert "text of old" in json.dumps(out)
    finally:
        p.shutdown()


def test_ttl_is_configurable_and_zero_never_prunes_by_age(home):
    with RelateStore.open(_config(home), embedding_dim=4) as store:
        _seed_captured(store, "a", 10)
        _seed_captured(store, "b", 100)
        by_ttl = capture.plan_prune(store.run, _config(home, capture_ttl_days="5"), now=NOW)
        assert [f["id"] for f in by_ttl] == ["b", "a"]
        off = capture.plan_prune(store.run, _config(home, capture_ttl_days="0"), now=NOW)
        assert off == []


def test_cap_closes_the_oldest_over_the_limit(home):
    config = _config(home, capture_max_open="2", capture_ttl_days="0")
    with RelateStore.open(config, embedding_dim=4) as store:
        for i, days in enumerate((5, 4, 3, 2, 1)):
            _seed_captured(store, f"f{i}", days)
        result = capture.prune(store, config, now=NOW)
        assert [(f["id"], f["reason"]) for f in result["facts"]] == [("f0", "cap"), ("f1", "cap"), ("f2", "cap")]
        assert _open_ids(store) == {"f3", "f4"}


def test_cap_counts_what_is_left_after_age_and_ignores_other_origins(home):
    config = _config(home, capture_max_open="2", capture_ttl_days="30")
    with RelateStore.open(config, embedding_dim=4) as store:
        _seed_captured(store, "ancient", 90)
        _seed_captured(store, "a", 3)
        _seed_captured(store, "b", 2)
        store.record_episode(episode_id="ep-r", session="s1", kind="tool_call", at=_stamp(100), text="remember")
        store.record_fact(
            fact_id="kept", text="deliberate", slot="pref/x", valid_from=_stamp(100), recorded_at=_stamp(100),
            episode_id="ep-r", origin="remember",
        )
        result = capture.prune(store, config, now=NOW)
        assert [(f["id"], f["reason"]) for f in result["facts"]] == [("ancient", "age")]
        assert _open_ids(store) == {"a", "b", "kept"}


def _derive_observation(store: RelateStore, episode: str, *, via_fact: str | None = None) -> None:
    source = via_fact or episode
    store.record_observation(
        observation_id=f"o-{source}", text="derived", kind="statement", speaker="user", sources=[source],
        episodes=[episode], recorded_at=_stamp(1), embedding=FakeEmbedder(dim=4).embed_one("derived"),
    )


def test_a_captured_fact_dream_promoted_is_closed(home):
    config = _config(home, dream="true", capture_ttl_days="0")
    with RelateStore.open(config, embedding_dim=4) as store:
        _seed_captured(store, "promoted", 1)
        _seed_captured(store, "via-fact", 1)
        _seed_captured(store, "untouched", 1)
        _derive_observation(store, "ep-promoted")
        _derive_observation(store, "ep-via-fact", via_fact="via-fact")
        result = capture.prune(store, config, now=NOW)
        assert {(f["id"], f["reason"]) for f in result["facts"]} == {("promoted", "promoted"), ("via-fact", "promoted")}
        assert "untouched" in _open_ids(store) and "o-ep-promoted" in _open_ids(store)


def test_promotion_needs_an_open_derived_fact(home):
    config = _config(home, dream="true", capture_ttl_days="0")
    with RelateStore.open(config, embedding_dim=4) as store:
        _seed_captured(store, "c1", 1)
        _derive_observation(store, "ep-c1")
        store.close_fact(fact_id="o-ep-c1", valid_to=_stamp(0), closed_at=_stamp(0))
        assert capture.plan_prune(store.run, config, now=NOW) == []


def test_promotion_is_off_without_dream_or_when_switched_off(home):
    with RelateStore.open(_config(home), embedding_dim=4) as store:
        _seed_captured(store, "c1", 1)
        _derive_observation(store, "ep-c1")
        assert capture.plan_prune(store.run, _config(home, capture_ttl_days="0"), now=NOW) == []
        off = _config(home, dream="true", capture_close_on_promotion="false", capture_ttl_days="0")
        assert capture.plan_prune(store.run, off, now=NOW) == []


def test_dry_run_lists_and_writes_nothing(home):
    config = _config(home)
    with RelateStore.open(config, embedding_dim=4) as store:
        _seed_captured(store, "old", 40)
        before = (store.revision(), _open_ids(store))
        result = capture.prune(store, config, now=NOW, dry_run=True)
        assert result["dry_run"] is True and result["closed"] == 0
        assert [f["id"] for f in result["facts"]] == ["old"]
        assert (store.revision(), _open_ids(store)) == before


def test_closing_a_duplicate_canonical_relinks_the_rest_and_keeps_seen_right(home):
    config = _config(home, capture_ttl_days="0", capture_max_open="2")
    same = FakeEmbedder(dim=4).embed_one("same")
    with RelateStore.open(config, embedding_dim=4) as store:
        for i, days in enumerate((5, 4, 3)):
            store.record_episode(episode_id=f"e{i}", session=f"s{i}", kind="message", at=_stamp(days), text="x")
            store.record_fact(
                fact_id=f"d{i}", text=f"dup {i}", slot=f"turn/s{i}/d{i}", valid_from=_stamp(days),
                recorded_at=_stamp(days), episode_id=f"e{i}", embedding=same, origin="turn",
            )
        store.dedupe_facts(0.9)
        assert store.run("MATCH ()-[r:DUPLICATE_OF]->() RETURN count(r) AS c")[0]["c"] == 2
        result = capture.prune(store, config, now=NOW)
        assert [f["id"] for f in result["facts"]] == ["d0"]
        edges = store.run("MATCH (s:Fact)-[:DUPLICATE_OF]->(t:Fact) RETURN s.id AS s, t.id AS t")
        assert edges == [{"s": "d2", "t": "d1"}]
        hits = store.vector_recall(list(same), k=4, captured_share=1.0, dedupe=True)
        assert [h["id"] for h in hits] == ["d1"] and hits[0]["seen"] == 2


def test_prune_daily_runs_once_a_day_without_dream(home):
    config = _config(home)
    assert config.dream is False
    with RelateStore.open(config, embedding_dim=4) as store:
        _seed_captured(store, "old", 40)
        first = capture.prune_daily(store, config, now=NOW)
        assert first is not None and first["closed"] == 1
        _seed_captured(store, "old2", 41)
        assert capture.prune_daily(store, config, now=NOW + timedelta(hours=1)) is None
        assert "old2" in _open_ids(store)
        again = capture.prune_daily(store, config, now=NOW + timedelta(hours=25))
        assert again is not None and again["closed"] == 1


def test_a_session_prunes_when_it_first_opens_its_store(home):
    config = _config(home)
    with RelateStore.open(config, embedding_dim=4) as store:
        _seed_captured(store, "old", 400)
    p = RelateDBMemoryProvider()
    p.initialize("s1", hermes_home=str(home), embedder=FakeEmbedder(dim=4), agent_context="primary")
    try:
        store = p.store
        p.flush_sync(timeout=10.0)
        assert "old" not in _open_ids(store)
    finally:
        p.shutdown()


def test_a_non_primary_session_does_not_prune(home):
    config = _config(home)
    with RelateStore.open(config, embedding_dim=4) as store:
        _seed_captured(store, "old", 400)
    p = RelateDBMemoryProvider()
    p.initialize("s1", hermes_home=str(home), embedder=FakeEmbedder(dim=4), agent_context="cron")
    try:
        store = p.store
        p.flush_sync(timeout=10.0)
        assert "old" in _open_ids(store)
    finally:
        p.shutdown()


# -- CLI ------------------------------------------------------------------------


def _load_cli():
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("relatedb_cli_prune_under_test", root / "cli.py")
    cli = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cli
    spec.loader.exec_module(cli)
    return cli


def test_cli_prune_dry_run_lists_and_writes_nothing_then_prune_closes(home, monkeypatch, capsys):
    cli = _load_cli()
    monkeypatch.setenv("HERMES_HOME", str(home))
    config = _config(home)
    with RelateStore.open(config, embedding_dim=4) as store:
        _seed_captured(store, "old", 4000)
        _seed_captured(store, "new", 0.01)

    assert cli.main(["prune", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["closed"] == 0
    assert [(f["id"], f["reason"]) for f in out["facts"]] == [("old", "age")]
    assert out["counts"] == {"age": 1, "promoted": 0, "cap": 0}
    conn = relate.connect(str(config.db_path), read_only=True)
    try:
        assert list(conn.execute("MATCH (f:Fact) WHERE f.closedAt IS NULL RETURN count(f) AS c"))[0]["c"] == 2
    finally:
        conn.close()

    assert cli.main(["prune"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is False and out["closed"] == 1
    conn = relate.connect(str(config.db_path), read_only=True)
    try:
        assert list(conn.execute("MATCH (f:Fact) RETURN count(f) AS c"))[0]["c"] == 2
        assert list(conn.execute("MATCH (f:Fact) WHERE f.closedAt IS NULL RETURN f.id AS id")) == [{"id": "new"}]
    finally:
        conn.close()


# -- config ---------------------------------------------------------------------


def test_capture_settings_have_the_documented_defaults(home):
    config = _config(home)
    assert (config.capture_min_chars, config.capture_ttl_days, config.capture_close_on_promotion, config.capture_max_open) == (
        20, 30, True, 2000,
    )


def test_capture_settings_read_from_env_and_yaml(home):
    assert _config(home, capture_min_chars="5", capture_ttl_days="7", capture_max_open="10").capture_ttl_days == 7
    cfg.write_yaml_section(home, {"capture_ttl_days": 9, "capture_close_on_promotion": False})
    config = cfg.resolve_config(home, env_get={}.get)
    assert config.capture_ttl_days == 9 and config.capture_close_on_promotion is False


@pytest.mark.parametrize("key", ["capture_min_chars", "capture_ttl_days", "capture_max_open"])
@pytest.mark.parametrize("bad", ["-1", "abc", "1.5", "true"])
def test_capture_counts_reject_bad_values(home, key, bad):
    with pytest.raises(ValueError, match=key):
        _config(home, **{key: bad})
