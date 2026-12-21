from datetime import timedelta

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
