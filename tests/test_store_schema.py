"""Unit tests for bi-temporal schema DDL and bounded store worker (#4)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from relatedb_memory import config as cfg
from relatedb_memory.schema import ddl_statements, validate_embedding_dim
from relatedb_memory.store import (
    RelateStore,
    StoreClosedError,
    StoreQueueFullError,
)


def test_validate_embedding_dim_rejects_invalid():
    for bad in (0, -4, True, False, "4", 1.5):
        with pytest.raises(ValueError):
            validate_embedding_dim(bad)  # type: ignore[arg-type]
    assert validate_embedding_dim(4) == 4


def test_ddl_statements_include_all_constraints_and_indexes():
    stmts = ddl_statements(128)
    joined = "\n".join(stmts)
    assert "entity_key" in joined
    assert "episode_id" in joined
    assert "fact_id" in joined
    assert "fact_slot" in joined
    assert "fact_embedding" in joined
    assert "WITH [f.closedAt]" in joined
    assert "`vector.dimensions`: 128" in joined


def test_run_after_close_raises_and_close_is_idempotent(tmp_path: Path):
    config = cfg.resolve_config(tmp_path, env_get={}.get)
    with RelateStore.open(config, embedding_dim=4) as store:
        assert store.run("RETURN 1 AS x") == [{"x": 1}]
    assert store.closed
    store.close()  # idempotent
    with pytest.raises(StoreClosedError):
        store.run("RETURN 1 AS x")


def test_bounded_queue_raises_when_full(tmp_path: Path):
    config = cfg.resolve_config(tmp_path, env_get={}.get)
    gate = threading.Event()
    started = threading.Event()

    with RelateStore.open(
        config,
        embedding_dim=4,
        queue_size=1,
        enqueue_timeout=0.05,
        call_timeout=5.0,
    ) as store:
        def blocker(_conn):
            started.set()
            gate.wait(timeout=5.0)
            return "done"

        t1 = threading.Thread(target=lambda: store.submit(blocker))
        t2 = threading.Thread(target=lambda: store.run("RETURN 1 AS x"))
        t1.start()
        assert started.wait(timeout=2.0)
        t2.start()
        time.sleep(0.02)

        with pytest.raises(StoreQueueFullError):
            store.run("RETURN 2 AS y")

        gate.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)


def test_retryable_error_is_retried_until_success(tmp_path: Path):
    config = cfg.resolve_config(tmp_path, env_get={}.get)

    class RetryableConflict(RuntimeError):
        retryable = True

    attempts = {"count": 0}

    def flaky(conn):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise RetryableConflict("transient write conflict")
        return list(conn.execute("RETURN 42 AS answer"))

    with RelateStore.open(config, embedding_dim=4, max_retries=3) as store:
        assert store.submit(flaky) == [{"answer": 42}]
        assert attempts["count"] == 3


def test_non_retryable_error_is_not_retried(tmp_path: Path):
    config = cfg.resolve_config(tmp_path, env_get={}.get)

    class FatalError(RuntimeError):
        retryable = False

    attempts = {"count": 0}

    def boom(_conn):
        attempts["count"] += 1
        raise FatalError("permanent failure")

    with RelateStore.open(config, embedding_dim=4, max_retries=3) as store:
        with pytest.raises(FatalError):
            store.submit(boom)
        assert attempts["count"] == 1


def test_spawn_helpers_start_unstarted_hermes_context_thread():
    import sys
    from types import ModuleType

    from relatedb_memory import provider as prov_mod
    from relatedb_memory import store as store_mod

    ran_worker = threading.Event()
    ran_bg = threading.Event()

    def fake_spawn_context_thread(target, *, name, daemon=True):
        # Hermes's agent.memory_provider.spawn_context_thread returns an unstarted Thread.
        return threading.Thread(target=target, name=name, daemon=daemon)

    fake_agent = ModuleType("agent")
    fake_mp = ModuleType("agent.memory_provider")
    fake_mp.spawn_context_thread = fake_spawn_context_thread  # type: ignore[attr-defined]
    fake_agent.memory_provider = fake_mp  # type: ignore[attr-defined]

    with patch.dict(sys.modules, {"agent": fake_agent, "agent.memory_provider": fake_mp}):
        t_worker = store_mod._spawn_worker(ran_worker.set, "test-worker")
        assert ran_worker.wait(timeout=2.0)
        t_worker.join(timeout=2.0)

    with patch.object(prov_mod, "_hermes_spawn_context_thread", fake_spawn_context_thread):
        t_bg = prov_mod._spawn_bg(ran_bg.set, "test-bg")
        assert ran_bg.wait(timeout=2.0)
        t_bg.join(timeout=2.0)


def _txn_store(tmp_path: Path) -> RelateStore:
    config = cfg.resolve_config(tmp_path, env_get={}.get)
    return RelateStore.open(config, embedding_dim=4)


def _concurrent_episode_during_txn(store: RelateStore, *, fail: bool) -> list[str]:
    inside = threading.Event()
    done: list[str] = []

    def other() -> None:
        inside.wait()
        store.record_episode(
            episode_id="ep-user", session="s", kind="message", at="2026-01-01T00:00:00Z", text="user turn"
        )
        done.append("written")

    thread = threading.Thread(target=other)
    thread.start()
    try:
        with store.transaction():
            store.submit(lambda c: c.execute("CREATE (:Probe {id: 'dream'})"))
            inside.set()
            time.sleep(0.3)
            if fail:
                raise RuntimeError("dream publish failed")
    except RuntimeError:
        pass
    thread.join(timeout=10)
    assert done == ["written"]
    return [r["id"] for r in store.run("MATCH (e:Episode {id:'ep-user'}) RETURN e.id AS id")]


def test_concurrent_write_survives_a_rolled_back_transaction(tmp_path: Path):
    with _txn_store(tmp_path) as store:
        assert _concurrent_episode_during_txn(store, fail=True) == ["ep-user"]
        assert store.run("MATCH (p:Probe) RETURN p.id AS id") == []


def test_concurrent_write_is_not_part_of_a_committed_transaction(tmp_path: Path):
    with _txn_store(tmp_path) as store:
        assert _concurrent_episode_during_txn(store, fail=False) == ["ep-user"]
        assert [r["id"] for r in store.run("MATCH (p:Probe) RETURN p.id AS id")] == ["dream"]


def test_foreign_write_waiting_on_a_transaction_times_out_visibly(tmp_path: Path):
    from relatedb_memory.store import StoreTimeoutError

    config = cfg.resolve_config(tmp_path, env_get={}.get)
    with RelateStore.open(config, embedding_dim=4, call_timeout=0.3) as store:
        errors: list[BaseException] = []
        started = threading.Event()

        def other() -> None:
            started.wait()
            try:
                store.run("RETURN 1 AS x")
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=other)
        thread.start()
        with store.transaction():
            started.set()
            thread.join(timeout=5)
        assert len(errors) == 1 and isinstance(errors[0], StoreTimeoutError)


def test_nested_transaction_is_rejected_and_releases_the_store(tmp_path: Path):
    with _txn_store(tmp_path) as store:
        with pytest.raises(RuntimeError, match="do not nest"):
            with store.transaction():
                with store.transaction():
                    pass
        assert store.run("RETURN 1 AS x") == [{"x": 1}]
