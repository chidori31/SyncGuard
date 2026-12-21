from app.db import engine
from app.main import app
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError


def test_unavailable_database_returns_503(monkeypatch):
    def unavailable():
        raise OperationalError("synthetic-secret", {}, Exception("synthetic-secret"))

    monkeypatch.setattr(engine, "connect", unavailable)
    with TestClient(app) as client:
        response = client.get("/health")
        assert response.status_code == 503
        assert "synthetic-secret" not in response.text


def test_openapi_and_health_shape():
    with TestClient(app) as client:
        assert client.get("/openapi.json").status_code == 200
        response = client.get("/health")
        assert response.status_code in (200, 503)
        assert "database" in response.json()

def test_readiness_distinguishes_empty_schema_from_unreachable_server(database, monkeypatch):
    from app import main
    from sqlalchemy import text

    db_engine = database.kw["bind"]
    monkeypatch.setattr(main, "engine", db_engine)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        with db_engine.begin() as connection:
            connection.execute(text("ALTER TABLE intake_deliveries RENAME TO intake_deliveries_hidden"))
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 503


def test_database_failure_is_correlated_and_sanitized(monkeypatch):
    import json
    from uuid import UUID

    from app import main
    from app.db import get_session

    class BrokenDatabase:
        def scalars(self, *args, **kwargs):
            raise OperationalError("private query", {}, Exception("synthetic-secret"))

    def broken():
        yield BrokenDatabase()

    records = []
    monkeypatch.setattr(main, "event", lambda name, **details: records.append({"name": name, **details}))
    app.dependency_overrides[get_session] = broken
    try:
        with TestClient(app) as client:
            response = client.get("/api/integrations", headers={"X-Request-ID": "client-secret"})
            another = client.get("/openapi.json")
    finally:
        app.dependency_overrides.pop(get_session)
    assert response.status_code == 503
    assert response.json() == {"detail": "Database temporarily unavailable"}
    request_id = response.headers["X-Request-ID"]
    UUID(request_id)
    assert request_id != another.headers["X-Request-ID"]
    assert records[0]["request_id"] == request_id
    assert records[0]["status"] == 503
    assert "secret" not in json.dumps(records)
