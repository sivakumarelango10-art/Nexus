"""Regression tests for concurrent and cross-process audit hash-chain appends."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from nexus import audit
from nexus.db.models import SystemState
from nexus.db.session import Database


def _file_db(tmp_path: Path, name: str = "audit.db") -> tuple[Database, str]:
    url = f"sqlite:///{(tmp_path / name).as_posix()}"
    db = Database(url)
    db.create_all()
    return db, url


def test_concurrent_threads_preserve_audit_chain(tmp_path: Path) -> None:
    db, _ = _file_db(tmp_path)
    try:
        threads = 8
        per_thread = 20

        def worker(tid: int) -> None:
            for i in range(per_thread):
                with db.session() as s:
                    audit.append(s, f"t{tid}", "test.event", f"r/{tid}", {"i": i})

        with ThreadPoolExecutor(max_workers=threads) as pool:
            futs = [pool.submit(worker, tid) for tid in range(threads)]
            for fut in futs:
                fut.result()

        with db.session() as s:
            res = audit.verify(s)
        assert res.ok and res.entries == threads * per_thread
    finally:
        db.dispose()


def test_concurrent_multistatement_and_rollback_preserve_audit_chain(tmp_path: Path) -> None:
    db, _ = _file_db(tmp_path, "rollback.db")
    try:
        barrier = threading.Barrier(4)

        def worker(tid: int) -> None:
            barrier.wait()
            for i in range(6):
                try:
                    with db.session() as s:
                        audit.append(s, f"t{tid}", "test.tx", f"r/{tid}", {"i": i})
                        time.sleep(0.005)
                        if (tid + i) % 3 == 0:
                            raise RuntimeError("simulated rollback")
                except RuntimeError:
                    pass

        with ThreadPoolExecutor(max_workers=4) as pool:
            for fut in [pool.submit(worker, tid) for tid in range(4)]:
                fut.result()

        with db.session() as s:
            res = audit.verify(s)
        assert res.ok and res.entries == 16  # 24 attempts, 8 rolled back
    finally:
        db.dispose()


def test_reentrant_append_in_single_session_chains_properly(tmp_path: Path) -> None:
    db, _ = _file_db(tmp_path, "reentrant.db")
    try:
        with db.session() as s:
            first = audit.append(s, "a", "one", "x", {"n": 1})
            second = audit.append(s, "a", "two", "x", {"n": 2})
            assert second.prev_hash == first.hash
        with db.session() as s:
            res = audit.verify(s)
        assert res.ok and res.entries == 2
    finally:
        db.dispose()


def test_sqlite_trigger_rejects_broken_prev_hash_insert(tmp_path: Path) -> None:
    db, _ = _file_db(tmp_path, "trigger.db")
    try:
        with db.session() as s:
            audit.append(s, "owner", "init", "x", {"n": 1})
        with (
            pytest.raises(IntegrityError, match="audit chain prev_hash mismatch"),
            db.session() as s,
        ):
            s.execute(
                text(
                    "INSERT INTO audit_logs "
                    "(created_at, actor, action, target, details, prev_hash, hash) "
                    "VALUES ('2026-12-21T00:00:00+00:00', 'rogue', 'bad', 'x', '{}', "
                    ":prev, :hash)"
                ),
                {"prev": "0" * 64, "hash": "f" * 64},
            )
        with db.session() as s:
            res = audit.verify(s)
        assert res.ok and res.entries == 1
    finally:
        db.dispose()


def test_multiprocess_concurrent_audit_appends_preserve_chain(tmp_path: Path) -> None:
    db, url = _file_db(tmp_path, "mp.db")
    db.dispose()

    script = (
        "import sys\n"
        "from nexus import audit\n"
        "from nexus.db.session import Database\n"
        "db = Database(sys.argv[1])\n"
        "wid = int(sys.argv[2])\n"
        "for i in range(10):\n"
        "    with db.session() as s:\n"
        "        audit.append(s, f'p{wid}', 'mp.event', f'r/{wid}', {'i': i})\n"
        "db.dispose()\n"
    )
    procs = [
        subprocess.Popen(  # noqa: S603 - fixed local python executable and test script
            [sys.executable, "-c", script, url, str(wid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in range(4)
    ]
    for p in procs:
        _out, err = p.communicate(timeout=30)
        assert p.returncode == 0, err

    db2 = Database(url)
    try:
        with db2.session() as s:
            res = audit.verify(s)
        assert res.ok and res.entries == 40
    finally:
        db2.dispose()


def test_multiprocess_read_before_append_preserves_chain(tmp_path: Path) -> None:
    """Every process reads inside db.session() first, synchronizes at a barrier, then appends."""
    db, url = _file_db(tmp_path, "mp_read_first.db")
    with db.session() as s:
        s.add(SystemState(key="seed", value="0"))
        audit.append(s, "seed", "init", "x", {"n": 0})
    db.dispose()

    bdir = tmp_path / "barrier"
    bdir.mkdir()
    go_file = tmp_path / "go"

    script = (
        "import pathlib, sys, time\n"
        "from sqlalchemy import select\n"
        "from nexus import audit\n"
        "from nexus.db.models import AuditLog, SystemState\n"
        "from nexus.db.session import Database\n"
        "url, wid, bdir, gfile = sys.argv[1], int(sys.argv[2]), "
        "pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4])\n"
        "db = Database(url)\n"
        "for i in range(3):\n"
        "    with db.session() as s:\n"
        "        seen = len(list(s.scalars(select(AuditLog))))\n"
        "        if i == 0:\n"
        "            (bdir / f'ready-{wid}').write_text(str(seen), encoding='utf-8')\n"
        "            while not gfile.exists():\n"
        "                time.sleep(0.005)\n"
        "        s.add(SystemState(key=f'p{wid}-{i}', value=str(seen)))\n"
        "        audit.append(s, f'p{wid}', 'read_then_append', f'r/{wid}', "
        "{'i': i, 'seen': seen})\n"
        "db.dispose()\n"
    )
    workers = 6
    procs = [
        subprocess.Popen(  # noqa: S603 - fixed local python executable and test script
            [sys.executable, "-c", script, url, str(wid), str(bdir), str(go_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in range(workers)
    ]
    deadline = time.monotonic() + 15
    while len(list(bdir.glob("ready-*"))) < workers and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(list(bdir.glob("ready-*"))) == workers
    go_file.write_text("go", encoding="utf-8")

    for p in procs:
        _out, err = p.communicate(timeout=30)
        assert p.returncode == 0, err

    db2 = Database(url)
    try:
        with db2.session() as s:
            res = audit.verify(s)
            keys = set(s.scalars(select(SystemState.key)))
        assert res.ok and res.entries == 1 + workers * 3
        assert len(keys) == 1 + workers * 3
    finally:
        db2.dispose()


def test_read_dirty_orm_and_rollback_stay_atomic(tmp_path: Path) -> None:
    """Dirty unflushed business writes + audit.append commit or roll back atomically."""
    db, _ = _file_db(tmp_path, "atomic.db")
    try:
        with db.session() as s:
            s.add(SystemState(key="k", value="initial"))
            audit.append(s, "seed", "init", "k", {"v": "initial"})

        # Failing transaction: read -> mutate (unflushed) -> audit.append -> raise.
        with pytest.raises(RuntimeError, match="abort business tx"), db.session() as s:
            row = s.get(SystemState, "k")
            assert row is not None
            row.value = "should_not_persist"
            audit.append(s, "worker", "update", "k", {"v": "should_not_persist"})
            raise RuntimeError("abort business tx")

        with db.session() as s:
            row = s.get(SystemState, "k")
            assert row is not None and row.value == "initial"
            res = audit.verify(s)
            assert res.ok and res.entries == 1

        # Succeeding transaction: read -> mutate (unflushed) -> audit.append -> commit.
        with db.session() as s:
            row = s.get(SystemState, "k")
            assert row is not None
            row.value = "committed"
            audit.append(s, "worker", "update", "k", {"v": "committed"})

        with db.session() as s:
            row = s.get(SystemState, "k")
            assert row is not None and row.value == "committed"
            res = audit.verify(s)
            assert res.ok and res.entries == 2
            raw = getattr(s.connection().connection, "driver_connection", None)
            assert raw is not None and raw.in_transaction is False
    finally:
        db.dispose()


def test_update_before_append_does_not_deadlock_with_direct_append(tmp_path: Path) -> None:
    """Avoid AB-BA lock inversion between SQLite write lock and Python audit lock."""
    db, _ = _file_db(tmp_path, "no_deadlock.db")
    try:
        with db.session() as s:
            s.add(SystemState(key="k", value="v0"))
            audit.append(s, "seed", "init", "k", {"v": "v0"})

        a_wrote = threading.Event()
        errors: list[tuple[str, BaseException]] = []

        def thread_a() -> None:
            try:
                with db.session() as s:
                    s.execute(text("UPDATE system_state SET value='v1' WHERE key='k'"))
                    a_wrote.set()
                    time.sleep(0.15)
                    audit.append(s, "a", "after_update", "k", {"v": "v1"})
            except BaseException as exc:  # noqa: BLE001 - captured for assertion
                errors.append(("A", exc))

        def thread_b() -> None:
            try:
                assert a_wrote.wait(timeout=5)
                with db.session() as s:
                    audit.append(s, "b", "direct", "x", {"n": 2})
            except BaseException as exc:  # noqa: BLE001 - captured for assertion
                errors.append(("B", exc))

        t0 = time.monotonic()
        ta = threading.Thread(target=thread_a)
        tb = threading.Thread(target=thread_b)
        ta.start()
        tb.start()
        ta.join(timeout=10)
        tb.join(timeout=10)
        elapsed = time.monotonic() - t0
        assert not errors, f"unexpected concurrency error(s): {errors}"
        assert elapsed < 3.0, f"expected no deadlock wait, took {elapsed:.2f}s"

        with db.session() as s:
            row = s.get(SystemState, "k")
            assert row is not None and row.value == "v1"
            res = audit.verify(s)
            assert res.ok and res.entries == 3
    finally:
        db.dispose()
