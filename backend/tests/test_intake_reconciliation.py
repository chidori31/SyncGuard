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


@pytest.mark.parametrize("failure", [429, 503, "timeout", "target"])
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
            response = client.post(f"/api/integrations/{integration_id}/events", json={
                "event_key": "sync-5821", "entity_id": "5821",
                "occurred_at": "2026-01-01T10:00:00Z", "amount": "184000", "currency": "RUB",
            })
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
                    return httpx.Response(failure, json={"error": "simulated"})
            return service.request(request.method, str(request.url), content=request.content,
                                   headers=request.headers)

        transport = httpx.MockTransport(dispatch)
        now = m.utcnow()
        scenario = "outage" if failure == "target" else "baseline"
        with database.begin() as db:
            job = reconcile_intake(scenario, simulator_url="http://testserver", http_transport=transport)
            assert process_one(db, now, apply=job) == (event_id, "pending")
            assert db.scalars(select(m.Incident)).all() == []
            assert db.get(m.IntakeReceipt, event_id) is None
        if failure != "target":
            assert len(crm_calls) == 3

        healthy = True
        with database.begin() as db:
            job = reconcile_intake("baseline", simulator_url="http://testserver", http_transport=transport)
            assert process_one(db, now + timedelta(seconds=2), apply=job) == (event_id, "processed")
            incident, = db.scalars(select(m.Incident)).all()
            assert (incident.type, incident.source_external_id) == ("missing_target", "5821")
            observation, = db.scalars(select(m.Observation)).all()
            assert observation.data["intake_event_id"] == event_id
            assert db.get(m.IntakeReceipt, event_id) is not None
        with database.begin() as db:
            assert process_one(db, now + timedelta(seconds=3), apply=job) is None


def simulator_job(service, scenario):
    def dispatch(request):
        return service.request(request.method, str(request.url), content=request.content,
                               headers=request.headers)
    return reconcile_intake(scenario, simulator_url="http://testserver",
                            http_transport=httpx.MockTransport(dispatch))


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
            late, _ = accept_event(db, integration_id, "late", {
                "entity_id": "5821", "amount": "1.00",
                "occurred_at": (now - timedelta(days=30)).isoformat(),
            })
        with database.begin() as db:
            assert process_one(db, m.utcnow(), apply=simulator_job(service, "healthy")) == (late, "processed")
            incident, = db.scalars(select(m.Incident)).all()
            assert incident.status == "RESOLVED"
            observations = db.scalars(select(m.Observation)).all()
            assert {row.outcome for row in observations} == {"missing_target", "healthy_match"}


def test_worker_death_after_write_rolls_back_claim_and_receipt(database):
    import os
    import subprocess
    import sys

    from app.intake import accept_event
    from sqlalchemy import text

    with database.begin() as db:
        integration, _ = seed(db)
        event_id, _ = accept_event(db, integration.id, "crash", {"entity_id": "5821"})
        schema = db.scalar(text("SELECT current_schema()"))
    script = """
import os
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app import models
from app.intake import process_one
from app.intake_reconciliation import reconcile_intake
from app.simulator import app
from fastapi.testclient import TestClient
import httpx
engine = create_engine(os.environ["TEST_DATABASE_URL"],
                       connect_args={"options": "-csearch_path=" + os.environ["INTAKE_TEST_SCHEMA"]})
with Session(engine) as db, db.begin(), TestClient(app) as service:
    def dispatch(request):
        return service.request(request.method, str(request.url), content=request.content, headers=request.headers)
    job = reconcile_intake("baseline", simulator_url="http://testserver",
                           http_transport=httpx.MockTransport(dispatch))
    assert process_one(db, models.utcnow(), apply=job) == (os.environ["INTAKE_TEST_EVENT"], "processed")
    db.flush()
    assert db.get(models.IntakeReceipt, os.environ["INTAKE_TEST_EVENT"]) is not None
    assert db.query(models.Incident).count() == 1
    os._exit(79)
"""
    result = subprocess.run([sys.executable, "-c", script],
                            env={**os.environ, "INTAKE_TEST_SCHEMA": schema,
                                 "INTAKE_TEST_EVENT": event_id},
                            cwd=Path(__file__).resolve().parents[1], timeout=30, check=False)
    assert result.returncode == 79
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
