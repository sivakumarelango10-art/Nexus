"""End-to-end discovery against the fake GitHub API with a real (temporary) SQLite database."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus import audit
from nexus.api.app import create_app
from nexus.config import Settings
from nexus.db.models import DiscoveryRun, Repository
from nexus.inventory.service import run_discovery
from tests.conftest import FAKE_TOKEN, OWNER, FakeGitHub

pytestmark = pytest.mark.anyio


def repos_by_name(db) -> dict[str, Repository]:  # type: ignore[no-untyped-def]
    with db.session() as s:
        return {r.name: r for r in s.scalars(select(Repository))}


async def test_authenticated_discovery_full_inventory(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake: FakeGitHub = fake_portfolio()
    async with fake.client() as client:
        result = await run_discovery(db, client, OWNER)

    assert result.status == "succeeded"
    assert result.scope == "authenticated_all"
    assert result.login == OWNER
    assert (result.repos_seen, result.repos_new, result.repos_enriched) == (6, 6, 6)
    assert result.repos_pending_enrichment == 0

    repos = repos_by_name(db)
    agent = repos["agent-sinc"]
    assert agent.category == "ai_application"
    assert agent.operational_class == "active_development"
    assert agent.branch_count == 4
    assert agent.open_pr_count == 1
    assert agent.open_issues == 2  # 3 raw minus 1 PR
    assert agent.workflow_count == 2
    assert agent.default_branch_protected is True
    assert agent.last_commit_sha == "a" * 40
    assert agent.last_commit_message == "fix: something"
    assert {lang.language for lang in agent.languages} == {"Python", "Shell"}

    assert repos["secret-lab"].visibility == "private"
    assert repos["old-site"].operational_class == "archived"
    assert repos["forked-lib"].operational_class == "restricted"
    assert repos["storeside"].operational_class == "stable_production"
    empty = repos["empty-repo"]
    assert empty.enrichment_status == "complete"
    assert empty.branch_count == 0 and empty.last_commit_sha is None

    with db.session() as s:
        assert audit.verify(s).ok
        actions = [e.action for e in s.scalars(select(audit.AuditLog))]
    assert actions.count("repository.discovered") == 6
    assert actions[0] == "discovery.started" and actions[-1] == "discovery.finished"
    # The token never reaches the database
    with db.session() as s:
        dump = str([e.details for e in s.scalars(select(audit.AuditLog))])
    assert FAKE_TOKEN not in dump


async def test_no_write_requests_are_ever_sent(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    async with fake.client() as client:
        await run_discovery(db, client, OWNER)
    assert {r.method for r in fake.requests} == {"GET"}


async def test_revoked_repository_marked_missing_then_reappears(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    async with fake.client() as client:
        await run_discovery(db, client, OWNER)
    removed = fake.repos.pop(0)  # agent-sinc access revoked
    async with fake.client() as client:
        result = await run_discovery(db, client, OWNER)
    assert result.repos_missing == 1
    assert repos_by_name(db)["agent-sinc"].access_status == "missing"

    fake.repos.append(removed)
    async with fake.client() as client:
        result = await run_discovery(db, client, OWNER)
    assert result.repos_missing == 0
    assert repos_by_name(db)["agent-sinc"].access_status == "accessible"


async def test_anonymous_scope_never_marks_private_missing(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    async with fake.client() as client:
        await run_discovery(db, client, OWNER)
    async with fake.client(authenticated=False) as client:
        result = await run_discovery(db, client, OWNER)
    assert result.scope == "public_only"
    assert result.repos_missing == 0
    repos = repos_by_name(db)
    assert repos["secret-lab"].access_status == "accessible"
    # permissions learned while authenticated are kept, so classification is stable
    assert repos["agent-sinc"].can_push is True
    assert repos["agent-sinc"].operational_class == "active_development"


async def test_anonymous_first_run_is_read_only_class(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    async with fake.client(authenticated=False) as client:
        result = await run_discovery(db, client, OWNER)
    assert result.login is None
    repos = repos_by_name(db)
    assert "secret-lab" not in repos
    assert repos["agent-sinc"].operational_class == "read_only"
    assert repos["agent-sinc"].can_push is None


async def test_owner_mismatch_aborts_before_storing(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    fake.login = "someone-else"
    async with fake.client() as client:
        result = await run_discovery(db, client, OWNER)
    assert result.status == "failed"
    assert "aborting" in (result.error or "")
    assert repos_by_name(db) == {}


async def test_rate_budget_defers_and_resumes(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    # /user + 3 listing pages = 4 calls -> 36 left; each repo is budgeted at up to 10 calls
    # and the run never dips below reserve 10
    fake.remaining = 40
    async with fake.client() as client:
        first = await run_discovery(db, client, OWNER, rate_reserve=10)
    assert first.status == "succeeded"
    assert first.repos_enriched == 3
    assert first.repos_pending_enrichment == 3
    assert first.rate_limit_remaining is not None and first.rate_limit_remaining >= 10

    fake.remaining = 5000
    async with fake.client() as client:
        second = await run_discovery(db, client, OWNER)
    assert second.repos_enriched == 3  # resumes with the ones left pending
    assert second.repos_pending_enrichment == 0


async def test_rate_limit_exhaustion_mid_enrichment_is_partial(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    fake.exhaust_on = f"/repos/{OWNER}/empty-repo/languages"  # server-side limit hit mid-run
    async with fake.client() as client:
        result = await run_discovery(db, client, OWNER, rate_reserve=0)
    assert result.status == "partial"
    assert result.repos_seen == 6
    assert 0 < result.repos_enriched < 6
    assert "rate limit" in (result.error or "")
    with db.session() as s:
        run = s.get(DiscoveryRun, result.run_id)
        assert run is not None and run.status == "partial"
        assert audit.verify(s).ok


async def test_list_only_mode(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    async with fake.client() as client:
        result = await run_discovery(db, client, OWNER, enrich=False)
    assert result.repos_enriched == 0
    assert all(r.enrichment_status == "pending" for r in repos_by_name(db).values())


def test_api_endpoints(db, fake_portfolio, tmp_path) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    settings = Settings.load(env={"NEXUS_DATA_DIR": str(tmp_path), "NEXUS_API_TOKEN": "t0k"},
                             root=tmp_path)
    app = create_app(settings, db, client_factory=lambda _s: fake.client())
    with TestClient(app) as http:
        assert http.get("/api/health").json()["status"] == "ok"
        assert http.post("/api/discovery/runs").status_code == 401  # state-changing: token only
        run = http.post("/api/discovery/runs", headers={"X-Nexus-Token": "t0k"}).json()
        assert run["status"] == "succeeded" and run["repos_seen"] == 6

        repos = http.get("/api/repositories").json()
        assert len(repos) == 6
        assert http.get("/api/repositories", params={"category": "ai_application"}).json()[0][
            "name"] == "agent-sinc"
        archived = http.get("/api/repositories", params={"operational_class": "archived"}).json()
        assert [r["name"] for r in archived] == ["old-site"]
        assert len(http.get("/api/repositories", params={"q": "ecommerce"}).json()) == 1

        one = http.get(f"/api/repositories/{OWNER}/agent-sinc").json()
        assert one["languages"] and one["effective_class"] == "active_development"
        assert http.get(f"/api/repositories/{OWNER}/nope").status_code == 404

        summary = http.get("/api/inventory/summary").json()
        assert summary["total"] == 6 and summary["last_run"]["status"] == "succeeded"
        assert http.get("/api/discovery/runs").json()[0]["repos_seen"] == 6
        assert http.get("/api/audit/verify").json()["ok"] is True
        assert http.delete("/api/repositories").status_code == 405

        # scans + findings
        from nexus.db.models import RepositoryScan, ScanFinding

        with db.session() as s:
            repo = s.scalars(select(Repository).where(Repository.name == "agent-sinc")).one()
            scan = RepositoryScan(repository_id=repo.id, status="partial", health_score=88,
                                  summary={"total": 2, "coverage": 0.5}, steps=[])
            s.add(scan)
            s.flush()
            for conf, rule in (("confirmed", "TS2322"), ("smell", "F401")):
                s.add(ScanFinding(scan_id=scan.id, repository_id=repo.id, tool="t", rule=rule,
                                  severity="high", confidence=conf, category="type",
                                  message="m", fingerprint=rule))
        base = f"/api/repositories/{OWNER}/agent-sinc"
        scans = http.get(f"{base}/scans").json()
        assert scans[0]["status"] == "partial" and scans[0]["summary"]["coverage"] == 0.5
        assert [f["rule"] for f in http.get(f"{base}/findings").json()] == ["TS2322"]
        assert len(http.get(f"{base}/findings", params={"min_confidence": "info"}).json()) == 2
        assert http.get(f"{base}/findings", params={"min_confidence": "x"}).status_code == 422
        assert http.get(f"/api/repositories/{OWNER}/nope/scans").status_code == 404


async def test_stack_scan_drives_categorisation(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    async with fake.client() as client:
        await run_discovery(db, client, OWNER)
    repos = repos_by_name(db)
    agent = repos["agent-sinc"]
    assert agent.stack_signals is not None
    assert {"dep:fastapi", "dep:openai", "dep:next"} <= set(agent.stack_signals)
    assert agent.category == "ai_application" and agent.category_confidence >= 0.6
    store = repos["storeside"]
    assert "dep:three" not in (store.stack_signals or [])  # node_modules ignored
    assert store.category == "web_application"
    assert repos["empty-repo"].stack_signals == []
    # manifest reads are GET-only like everything else
    assert {r.method for r in fake.requests} == {"GET"}


async def test_old_rows_without_stack_scan_are_requeued(db, fake_portfolio) -> None:  # type: ignore[no-untyped-def]
    fake = fake_portfolio()
    async with fake.client() as client:
        await run_discovery(db, client, OWNER)
    with db.session() as s:  # simulate rows enriched before stack scanning existed
        for r in s.scalars(select(Repository)):
            r.stack_signals = None
    async with fake.client() as client:
        result = await run_discovery(db, client, OWNER)
    assert result.repos_enriched == 6
    assert result.repos_pending_enrichment == 0


def test_additive_migration_adds_new_nullable_column(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import sqlite3

    from nexus.db.session import Database

    path = tmp_path / "old.db"
    db1 = Database(f"sqlite:///{path.as_posix()}")
    db1.create_all()
    db1.dispose()
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE repositories DROP COLUMN stack_signals")
    con.commit()
    con.close()
    db2 = Database(f"sqlite:///{path.as_posix()}")
    db2.create_all()
    db2.dispose()
    con = sqlite3.connect(path)
    cols = {row[1] for row in con.execute("PRAGMA table_info(repositories)")}
    con.close()
    assert "stack_signals" in cols


def test_state_and_control_endpoints(db, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from nexus.orchestrator.queue import JobQueue

    settings = Settings.load(env={"NEXUS_DATA_DIR": str(tmp_path), "NEXUS_API_TOKEN": "t0k"},
                             root=tmp_path)
    queue = JobQueue(db)
    queue.enqueue("scan", f"{OWNER}/a")
    queue.claim()
    app = create_app(settings, db)
    with TestClient(app) as http:
        state = http.get("/api/state").json()
        assert state["agent"]["state"] == "scanning" and state["queue"] == {"running": 1}
        assert http.post("/api/control/stop").status_code == 401
        assert http.post("/api/control/stop", headers={"X-Nexus-Token": "t0"}).status_code == 401
        assert http.post("/api/control/stop", headers={"X-Nexus-Token": "t0kX"}).status_code == 401
        assert not settings.stop_file.exists()
        assert http.post("/api/control/stop", headers={"X-Nexus-Token": "t0k"}).json()["stop"]
        assert settings.stop_file.exists()
        assert http.get("/api/state").json()["agent"]["state"] == "stopped"
        assert http.post("/api/control/resume",
                             headers={"X-Nexus-Token": "t0k"}).status_code == 400
        assert settings.stop_file.exists()
        assert not http.post(
            "/api/control/resume",
            headers={"X-Nexus-Token": "t0k"},
            json={"reason": "integration test resume", "confirm": True},
        ).json()["stop"]
        assert http.get("/api/jobs").json()[0]["kind"] == "scan"
        assert http.get("/api/repairs").json() == [] and http.get("/api/ideas").json() == []
        assert http.get("/api/audit/verify").json()["ok"] is True


def test_control_endpoints_fail_closed_without_a_configured_token(db, tmp_path) -> None:  # type: ignore[no-untyped-def]
    settings = Settings.load(env={"NEXUS_DATA_DIR": str(tmp_path), "NEXUS_API_TOKEN": ""},
                             root=tmp_path)
    with TestClient(create_app(settings, db)) as http:
        for path in ("/api/control/stop", "/api/control/resume", "/api/discovery/runs"):
            assert http.post(path, headers={"X-Nexus-Token": "anything"}).status_code == 503
        assert not settings.stop_file.exists()
        assert http.get("/api/state").status_code == 200  # read-only views stay available


async def test_interrupted_discovery_is_recorded_not_left_running(  # type: ignore[no-untyped-def]
        db, fake_portfolio, monkeypatch) -> None:
    async def cut_off(*_a, **_k):  # type: ignore[no-untyped-def]
        raise KeyboardInterrupt

    monkeypatch.setattr("nexus.inventory.service.list_repositories", cut_off)
    fake: FakeGitHub = fake_portfolio()
    with pytest.raises(KeyboardInterrupt):
        async with fake.client() as client:
            await run_discovery(db, client, OWNER)
    with db.session() as s:
        (run,) = s.scalars(select(DiscoveryRun))
        assert run.status == "interrupted" and run.finished_at is not None
        assert "KeyboardInterrupt" in (run.error or "")
        assert audit.verify(s).ok


def test_health_check_closes_discovery_runs_of_killed_processes(db) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime, timedelta

    from nexus.inventory.service import close_abandoned_runs

    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    with db.session() as s:
        s.add(DiscoveryRun(auth_mode="gh_cli", scope="authenticated_all",
                           started_at=now - timedelta(hours=4)))   # its process was killed
        s.add(DiscoveryRun(auth_mode="gh_cli", scope="authenticated_all",
                           started_at=now - timedelta(minutes=10)))  # may still be working
    assert close_abandoned_runs(db, OWNER, now) == [1]
    assert close_abandoned_runs(db, OWNER, now) == []  # idempotent
    with db.session() as s:
        old, recent = s.scalars(select(DiscoveryRun).order_by(DiscoveryRun.id))
        assert old.status == "interrupted" and "killed" in (old.error or "")
        assert recent.status == "running"
        assert audit.verify(s).ok and audit.verify(s).entries == 1
