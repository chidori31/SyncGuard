from uuid import uuid4

import pytest
from app import models as m
from app import services as svc
from app.core import Settings, settings
from app.db import get_session
from app.main import app
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select


def test_duplicate_bearer_credentials_are_rejected_without_exposing_token():
    token = "x" * 40
    credential = {"token": token, "user_id": uuid4(), "role": "viewer"}
    with pytest.raises(ValidationError, match="Duplicate API credentials") as exc:
        Settings(auth_mode="bearer", api_credentials=[credential, credential])
    assert token not in str(exc.value)


def test_tenant_scope_and_roles_across_both_intake_routes(database, monkeypatch):
    with database() as db:
        svc.run_demo(db)
        demo_incident = db.scalar(select(m.Incident.id).where(m.Incident.organization_id == svc.ORG_ID))
    with database.begin() as db:
        org_id, integration_id, connector_id = (str(uuid4()) for _ in range(3))
        db.add(m.Organization(id=org_id, name="Second test organization"))
        db.flush()
        db.add(m.Connector(id=connector_id, organization_id=org_id, name="Synthetic", type="test"))
        db.flush()
        db.add(
            m.Integration(
                id=integration_id,
                organization_id=org_id,
                name="Second integration",
                source_connector_id=connector_id,
                target_connector_id=connector_id,
            )
        )
        credentials = []
        for letter, org, role in (
            ("a", svc.ORG_ID, "operator"),
            ("b", svc.ORG_ID, "viewer"),
            ("c", org_id, "operator"),
        ):
            user_id = uuid4()
            db.add(m.User(id=str(user_id), organization_id=org, email=f"{letter}@example.test"))
            credentials.append({"token": letter * 40, "user_id": user_id, "role": role})
        credentials.append({"token": "d" * 40, "user_id": uuid4(), "role": "operator"})

    def sessions():
        with database() as db:
            yield db

    config = Settings(auth_mode="bearer", api_credentials=credentials)
    monkeypatch.setitem(app.dependency_overrides, get_session, sessions)
    monkeypatch.setitem(app.dependency_overrides, settings, lambda: config)
    operator, viewer, other, removed = (
        {"Authorization": "Bearer " + credential["token"]} for credential in credentials
    )
    intake = {
        "event_key": "test-key",
        "entity_id": "5821",
        "occurred_at": "2026-01-01T10:00:00Z",
        "amount": "184000",
        "currency": "RUB",
    }
    with TestClient(app) as client:
        for headers in ({}, {"Authorization": "Bearer invalid"}, removed):
            assert client.get("/api/session", headers=headers).status_code == 401
            denied = client.get("/api/integrations", headers=headers)
            assert denied.status_code == 401
            assert denied.headers["WWW-Authenticate"] == "Bearer"

        assert client.get("/api/session", headers=other).json() == {
            "organization": "Second test organization",
            "role": "operator",
            "demo": False,
        }
        assert client.get("/api/session", headers=viewer).json()["role"] == "viewer"
        assert [row["id"] for row in client.get("/api/integrations", headers=other).json()] == [integration_id]
        assert client.get("/api/dashboard", headers=other).json()["open_incidents"] == 0
        assert client.get("/api/incidents", headers=other).json() == []
        assert client.get("/api/rules", headers=other).json() == []
        for path in (
            f"/api/integrations/{svc.INTEGRATION_ID}",
            f"/api/integrations/{svc.INTEGRATION_ID}/checks",
            f"/api/v1/integrations/{svc.INTEGRATION_ID}/events",
            f"/api/incidents/{demo_incident}",
        ):
            assert client.get(path, headers=other | {"X-Organization-ID": svc.ORG_ID}).status_code == 404

        for prefix in ("/api", "/api/v1"):
            url = f"{prefix}/integrations/{svc.INTEGRATION_ID}/events"
            assert client.post(url, headers=other, json=intake).status_code == 404
            assert client.post(url, headers=viewer, json=intake).status_code == 403
            assert client.post(url, headers=operator, json=intake).status_code == (201 if prefix == "/api" else 200)

        other_events = f"/api/v1/integrations/{integration_id}/events"
        assert client.post(other_events, headers=other, json=intake).status_code == 201
        assert client.get(other_events, headers=operator).status_code == 404
        assert len(client.get(other_events, headers=other).json()["items"]) == 1
        visible = client.get(f"/api/v1/integrations/{svc.INTEGRATION_ID}/events", headers=viewer)
        assert len(visible.json()["items"]) == 1
        assert visible.json()["items"][0]["id"] != client.get(other_events, headers=other).json()["items"][0]["id"]

        patch = f"/api/incidents/{demo_incident}"
        body = {"status": "ACKNOWLEDGED"}
        assert client.patch(patch, headers=other, json=body).status_code == 404
        assert client.patch(patch, headers=viewer, json=body).status_code == 403
        assert client.patch(patch, headers=operator, json=body).json()["status"] == "ACKNOWLEDGED"
        assert client.post("/api/demo/run", headers=operator).status_code == 404

        config = Settings(auth_mode="demo")
        assert client.get(other_events).status_code == 404
        assert client.post(other_events, json=intake).status_code == 404
        assert client.get("/api/demo/scenarios").status_code == 200
