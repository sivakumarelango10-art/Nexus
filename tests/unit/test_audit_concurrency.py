"""Regression tests for concurrent and cross-process audit hash-chain appends."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from nexus import audit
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
