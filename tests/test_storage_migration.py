"""Stores written by relate-db before 1.6 migrate when the upgraded plugin opens them.

The fixture ``tests/fixtures/legacy-store-relate-1.0.1`` was written by relate-db
1.0.1 (default Parquet codec) and holds one ``Fact {key: 'legacy'}``.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest
import relate

from relatedb_memory import config as cfg
from relatedb_memory import storage
from relatedb_memory.store import RelateStore

FIXTURE = Path(__file__).parent / "fixtures" / "legacy-store-relate-1.0.1"


@pytest.fixture
def legacy_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Other test modules leave RELATE_SNAPSHOT_FORMAT=json in the process.
    monkeypatch.setenv("RELATE_SNAPSHOT_FORMAT", "parquet")
    path = tmp_path / "memory"
    shutil.copytree(FIXTURE, path)
    return path


def _keys(conn) -> list[str]:
    return [r["k"] for r in conn.execute("MATCH (f:Fact) RETURN f.key AS k")]


def _snapshot(path: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in path.rglob("*") if p.is_file()}


def test_fixture_is_unreadable_read_only_without_migration(legacy_store: Path):
    assert storage.has_legacy_markers(legacy_store)
    with pytest.raises(relate.OperationalError, match="legacy"):
        relate.connect(str(legacy_store), read_only=True)


def test_connect_read_only_migrates_and_keeps_data(legacy_store: Path):
    conn = storage.connect_read_only(legacy_store)
    try:
        assert _keys(conn) == ["legacy"]
    finally:
        conn.close()
    assert not storage.has_legacy_markers(legacy_store)
    assert (legacy_store / ".relate.lock").exists()


def test_connect_read_only_leaves_a_current_store_untouched(legacy_store: Path):
    storage.adopt_legacy_store(legacy_store)
    before = _snapshot(legacy_store)
    assert storage.adopt_legacy_store(legacy_store) is False
    storage.connect_read_only(legacy_store).close()
    assert _snapshot(legacy_store) == before


def test_store_in_use_by_an_old_writer_gets_a_clear_error(legacy_store: Path, monkeypatch):
    def locked(path, read_only=False, **kwargs):
        raise relate.OperationalError(f"storage locked: {path}")

    monkeypatch.setattr(relate, "connect", locked)
    with pytest.raises(storage.LegacyStoreInUseError, match="Restart Hermes"):
        storage.connect_read_only(legacy_store)
    assert storage.has_legacy_markers(legacy_store)


def test_plugin_start_migrates_the_store(legacy_store: Path, tmp_path: Path):
    config = cfg.resolve_config(tmp_path, env_get={"RELATEDB_DB_PATH": str(legacy_store)}.get)
    assert config.db_path == legacy_store
    with RelateStore.open(config, embedding_dim=4):
        pass
    assert not storage.has_legacy_markers(legacy_store)
    conn = relate.connect(str(legacy_store), read_only=True)
    try:
        assert _keys(conn) == ["legacy"]
    finally:
        conn.close()


def test_cli_status_reads_a_legacy_store(legacy_store: Path, capsys):
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("relatedb_cli_migration_test", root / "cli.py")
    cli = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cli
    spec.loader.exec_module(cli)

    assert cli.main(["status", "--path", str(legacy_store)]) == 0
    assert json.loads(capsys.readouterr().out)["active_facts"] == 1
    assert not storage.has_legacy_markers(legacy_store)
