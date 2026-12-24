from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from app import models as m
from app.db import get_session
from app.intake import process_one
from app.intake_reconciliation import reconcile_intake
from app.main import app
from app.services import seed
from app.simulator import app as simulator
from fastapi.testclient import TestClient
from sqlalchemy import select


def test_shared_outage_gates_new_deliveries_across_sessions(database, monkeypatch):
    from app import intake_reconciliation as worker
    from app.intake import accept_event, record_receipt

    calls = []

    def capture(*args):
        calls.append(True)
        return record_receipt if len(calls) >= 3 else None

    monkeypatch.setattr(worker, "prepare_snapshot", capture)
    with database.begin() as db:
        integration, _ = seed(db)
        for i in range(17):
            accept_event(db, integration.id, f"outage-{i}", {"entity_id": "5821"})
    now = m.utcnow() + timedelta(seconds=1)
    with database.begin() as db:
        failed = worker.process_reconciliation_batch(db, now, "baseline")
        assert len(failed) == 16 and all(r[2] == "retry" for r in failed)
    with database.begin() as db:
        deferred = worker.process_reconciliation_batch(db, now, "baseline")
        assert len(deferred) == 1 and deferred[0][2] == "circuit_open"
        assert db.get(m.IntakeDelivery, deferred[0][0]).attempts == 0
        assert len(calls) == 1
    with database.begin() as db:
        assert worker.process_reconciliation_batch(db, now + timedelta(seconds=1), "baseline")[0][2] == "retry"
    with database.begin() as db:
        blocked = worker.process_reconciliation_batch(db, now + timedelta(seconds=2), "baseline")
        assert len(blocked) == 1 and len(calls) == 2
        assert all(row.attempts == 0 for row in db.scalars(select(m.IntakeDelivery)))
        assert db.get(m.Integration, worker.INTEGRATION_ID).intake_failures == 2
    for _ in range(2):
        with database.begin() as db:
            worker.process_reconciliation_batch(db, now + timedelta(seconds=4), "baseline")
    with database.begin() as db:
        integration = db.get(m.Integration, worker.INTEGRATION_ID)
        assert integration.intake_retry_after is None and integration.intake_failures == 0
        assert db.query(m.IntakeReceipt).count() == 17


def test_extended_connector_outage_preserves_delivery_budget(database, monkeypatch):
    from app import intake_reconciliation as worker
    from app.intake import accept_event, record_receipt

    with database.begin() as db:
        integration, _ = seed(db)
        event_id, _ = accept_event(db, integration.id, "extended", {"entity_id": "5821"})
    monkeypatch.setattr(worker, "prepare_snapshot", lambda *args: None)
    now = m.utcnow() + timedelta(minutes=1)
    for delay in (1, 2, 4, 8, 16, 32, 60, 60):
        with database.begin() as db:
            assert worker.process_reconciliation_batch(db, now, "baseline") == [(event_id, "pending", "retry")]
            delivery = db.get(m.IntakeDelivery, event_id)
            now += timedelta(seconds=delay)
            assert delivery.available_at == now and delivery.attempts == 0
    monkeypatch.setattr(worker, "prepare_snapshot", lambda *args: record_receipt)
    with database.begin() as db:
        assert worker.process_reconciliation_batch(db, now, "baseline") == [(event_id, "processed", None)]
        assert db.get(m.IntakeDelivery, event_id).attempts == 1


@pytest.mark.parametrize("failure", [429, 500, 503, "timeout", "malformed", "target"])
def test_event_reconciles_only_after_snapshots_are_complete(database, failure):
    with database.begin() as db:
        integration, _ = seed(db)
        integration_id = integration.id

    def sessions():
        with database() as db:
            yield db

    app.dependency_overrides[get_session] = sessions
    try:
        with TestClient(app) as client:
            response = client.post(
                f"/api/integrations/{integration_id}/events",
                json={
                    "event_key": "sync-5821",
                    "entity_id": "5821",
                    "occurred_at": "2026-01-01T10:00:00Z",
                    "amount": "184000",
                    "currency": "RUB",
                },
            )
            assert response.status_code == 201
            event_id = response.json()["event_id"]
    finally:
        app.dependency_overrides.pop(get_session)

    crm_calls = []
    healthy = False
    with TestClient(simulator) as service:

        def dispatch(request):
            if request.url.path.startswith("/bitrix"):
                crm_calls.append(request.url.path)
                if not healthy and failure != "target":
                    if failure == "timeout":
                        raise httpx.ReadTimeout("simulated", request=request)
                    if failure == "malformed":
                        return httpx.Response(200, content=b"{invalid-json")
                    return httpx.Response(failure, json={"error": "simulated"})
            return service.request(request.method, str(request.url), content=request.content, headers=request.headers)

        transport = httpx.MockTransport(dispatch)
        now = m.utcnow()
        scenario = "outage" if failure == "target" else "baseline"
        with database.begin() as db:
            job = reconcile_intake(scenario, simulator_url="http://testserver", http_transport=transport)
            assert process_one(db, now, apply=job) == (event_id, "pending")
            assert db.scalars(select(m.Incident)).all() == []
            assert db.get(m.IntakeReceipt, event_id) is None
        if failure != "target":
            assert len(crm_calls) == (1 if failure == "malformed" else 3)

        healthy = True
        with database.begin() as db:
            job = reconcile_intake("baseline", simulator_url="http://testserver", http_transport=transport)
            assert process_one(db, now + timedelta(seconds=2), apply=job) == (event_id, "processed")
            (incident,) = db.scalars(select(m.Incident)).all()
            assert (incident.type, incident.source_external_id) == ("missing_target", "5821")
            (observation,) = db.scalars(select(m.Observation)).all()
            assert observation.data["intake_event_id"] == event_id
            assert db.get(m.IntakeReceipt, event_id) is not None
        with database.begin() as db:
            assert process_one(db, now + timedelta(seconds=3), apply=job) is None


def simulator_job(service, scenario):
    def dispatch(request):
        return service.request(request.method, str(request.url), content=request.content, headers=request.headers)

    return reconcile_intake(scenario, simulator_url="http://testserver", http_transport=httpx.MockTransport(dispatch))


def test_pending_event_waits_for_deadline_without_consuming_retries(database):
    from app.intake import accept_event

    with database.begin() as db:
        integration, _ = seed(db)
        event_id, _ = accept_event(db, integration.id, "pending", {"entity_id": "5821"})
    now = m.utcnow()
    with TestClient(simulator) as service, database.begin() as db:
        assert process_one(db, now, apply=simulator_job(service, "pending")) == (event_id, "pending")
        delivery = db.get(m.IntakeDelivery, event_id)
        assert delivery.attempts == 0
        assert delivery.available_at == now + timedelta(minutes=3)
        assert process_one(db, now + timedelta(minutes=2)) is None


def test_late_event_uses_current_snapshot_not_its_historical_amount(database):
    from app.intake import accept_event

    now = m.utcnow()
    with database.begin() as db:
        integration, _ = seed(db)
        integration_id = integration.id
        accept_event(db, integration_id, "current", {"entity_id": "5821"})
    with TestClient(simulator) as service:
        with database.begin() as db:
            assert process_one(db, m.utcnow(), apply=simulator_job(service, "baseline"))
            late, _ = accept_event(
                db,
                integration_id,
                "late",
                {
                    "entity_id": "5821",
                    "amount": "1.00",
                    "occurred_at": (now - timedelta(days=30)).isoformat(),
                },
            )
        with database.begin() as db:
            assert process_one(db, m.utcnow(), apply=simulator_job(service, "healthy")) == (late, "processed")
            (incident,) = db.scalars(select(m.Incident)).all()
            assert incident.status == "RESOLVED"
            observations = db.scalars(select(m.Observation)).all()
            assert {row.outcome for row in observations} == {"missing_target", "healthy_match"}


@pytest.mark.parametrize("after_commit", [False, True], ids=["before-commit", "after-commit"])
@pytest.mark.parametrize("external", [False, True], ids=["exit", "kill"])
def test_worker_death_preserves_delivery_transaction(database, after_commit, external, tmp_path):
    import os
    import subprocess
    import sys
    import time

    from app.intake import accept_event
    from sqlalchemy import text

    with database.begin() as db:
        integration, _ = seed(db)
        event_id, _ = accept_event(db, integration.id, "crash", {"entity_id": "5821"})
        schema = db.scalar(text("SELECT current_schema()"))
    script = """
import os
import time
from pathlib import Path

def crash(code):
    if os.environ["KILL_BARRIER"]:
        Path(os.environ["KILL_BARRIER"]).touch()
        time.sleep(60)
    os._exit(code)

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app import models
from app.intake_reconciliation import process_reconciliation_batch
from app.simulator import app
from fastapi.testclient import TestClient
import httpx
engine = create_engine(os.environ["TEST_DATABASE_URL"],
                       connect_args={"options": "-csearch_path=" + os.environ["INTAKE_TEST_SCHEMA"]})
with Session(engine) as db, db.begin(), TestClient(app) as service:
    def dispatch(request):
        return service.request(request.method, str(request.url), content=request.content, headers=request.headers)
    results = process_reconciliation_batch(db, models.utcnow(), "baseline",
                                          simulator_url="http://testserver",
                                          http_transport=httpx.MockTransport(dispatch))
    assert results == [(os.environ["INTAKE_TEST_EVENT"], "processed", None)]
    db.flush()
    assert db.get(models.IntakeReceipt, os.environ["INTAKE_TEST_EVENT"]) is not None
    assert db.query(models.Incident).count() == 1
    if os.environ["INTAKE_TEST_AFTER_COMMIT"] == "0":
        crash(79)
crash(80)
"""
    barrier = tmp_path / "ready"
    env = {
        **os.environ,
        "INTAKE_TEST_SCHEMA": schema,
        "INTAKE_TEST_EVENT": event_id,
        "INTAKE_TEST_AFTER_COMMIT": str(int(after_commit)),
        "KILL_BARRIER": str(barrier) if external else "",
    }
    with subprocess.Popen([sys.executable, "-c", script], env=env, cwd=Path(__file__).resolve().parents[1]) as proc:
        try:
            if external:
                from app.intake_reconciliation import DEMO_CAPTURE_LOCK_ID

                deadline = time.monotonic() + 30
                while not barrier.exists():
                    assert proc.poll() is None and time.monotonic() < deadline
                    time.sleep(0.05)
                with database.begin() as db:
                    acquired = db.scalar(text("select pg_try_advisory_xact_lock(:k)"), {"k": DEMO_CAPTURE_LOCK_ID})
                    assert acquired is after_commit
                    assert (db.get(m.IntakeReceipt, event_id) is not None) is after_commit
                proc.kill()
                assert proc.wait(timeout=10) != 0
            else:
                assert proc.wait(timeout=30) == (80 if after_commit else 79)
        finally:
            if proc.poll() is None:
                proc.kill()
    if external:
        with database.begin() as db:
            # Process exit can precede PostgreSQL noticing the closed socket.
            # Fail if the server does not release the transaction lock in time.
            db.execute(text("SET LOCAL lock_timeout = '3s'"))
            db.execute(text("select pg_advisory_xact_lock(:k)"), {"k": DEMO_CAPTURE_LOCK_ID})
    if after_commit:
        from app.intake_reconciliation import process_reconciliation_batch

        with database.begin() as db:
            assert db.get(m.IntakeDelivery, event_id).state == "processed"
            assert db.get(m.IntakeReceipt, event_id) is not None
            assert len(db.scalars(select(m.Incident)).all()) == 1
            assert len(db.scalars(select(m.Observation)).all()) == 1
            assert process_reconciliation_batch(db, m.utcnow(), "baseline") == []
        return
    with database.begin() as db:
        delivery = db.get(m.IntakeDelivery, event_id)
        assert (delivery.state, delivery.attempts) == ("pending", 0)
        assert db.get(m.IntakeReceipt, event_id) is None
        assert db.scalars(select(m.Incident)).all() == []
        with TestClient(simulator) as service:
            assert process_one(db, m.utcnow(), apply=simulator_job(service, "baseline")) == (event_id, "processed")
    with database.begin() as db:
        assert db.get(m.IntakeReceipt, event_id) is not None
        assert len(db.scalars(select(m.Incident)).all()) == 1
        assert process_one(db, m.utcnow()) is None


def test_100_http_replays_create_one_delivery_and_recovery_resolves_one_incident(database):
    from concurrent.futures import ThreadPoolExecutor

    from app.intake_reconciliation import process_reconciliation_batch

    with database.begin() as db:
        integration, _ = seed(db)
        path = f"/api/integrations/{integration.id}/events"

    def sessions():
        with database() as db:
            yield db

    payload = {
        "event_key": "many-replays",
        "entity_id": "5821",
        "occurred_at": "2026-01-01T10:00:00Z",
        "amount": "184000",
        "currency": "RUB",
    }
    app.dependency_overrides[get_session] = sessions
    try:
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(lambda _: client.post(path, json=payload), range(100)))
            assert sorted(res.status_code for res in responses) == [200] * 99 + [201]
            (event_id,) = {response.json()["event_id"] for response in responses}
            conflict = client.post(path, json={**payload, "amount": "1.00"})
            assert conflict.status_code == 409
    finally:
        app.dependency_overrides.pop(get_session)

    with database.begin() as db:
        assert len(db.scalars(select(m.IntakeEvent)).all()) == 1
        assert len(db.scalars(select(m.IntakeDelivery)).all()) == 1

    with TestClient(simulator) as service:

        def dispatch(request):
            return service.request(request.method, str(request.url), content=request.content, headers=request.headers)

        transport = httpx.MockTransport(dispatch)
        with database.begin() as db:
            assert process_reconciliation_batch(
                db, m.utcnow(), "outage", simulator_url="http://testserver", http_transport=transport
            ) == [(event_id, "pending", "retry")]
            assert not db.scalars(select(m.Incident)).all()
        with database.begin() as db:
            assert process_reconciliation_batch(
                db,
                m.utcnow() + timedelta(seconds=2),
                "baseline",
                simulator_url="http://testserver",
                http_transport=transport,
            ) == [(event_id, "processed", None)]
            (incident,) = db.scalars(select(m.Incident)).all()
            assert incident.status == "OPEN"
            incident_id = incident.id
            from app.intake import accept_event

            recovery_id, _ = accept_event(db, incident.integration_id, "recovery-notice", {"entity_id": "5821"})
        with database.begin() as db:
            assert process_reconciliation_batch(
                db,
                m.utcnow() + timedelta(seconds=3),
                "healthy",
                simulator_url="http://testserver",
                http_transport=transport,
            ) == [(recovery_id, "processed", None)]
            (incident,) = db.scalars(select(m.Incident)).all()
            assert (incident.id, incident.status) == (incident_id, "RESOLVED")
            assert set(db.scalars(select(m.IntakeReceipt.event_id))) == {event_id, recovery_id}
