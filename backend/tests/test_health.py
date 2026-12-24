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


def test_readiness_requires_intake_age_migration(database, monkeypatch):
    from app import main
    from sqlalchemy import text

    db_engine = database.kw["bind"]
    monkeypatch.setattr(main, "engine", db_engine)
    with db_engine.begin() as conn:
        conn.execute(text("ALTER TABLE intake_events DROP COLUMN accepted_at"))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 503


def test_pool_saturation_and_recovery(database, monkeypatch):
    from app import db
    from app.core import Settings
    from sqlalchemy import text
    from sqlalchemy.orm import sessionmaker

    source = database.kw["bind"]
    with source.connect() as conn:
        schema = conn.scalar(text("select current_schema()"))
    config = Settings(
        database_url=source.url.render_as_string(hide_password=False),
        db_pool_size=1,
        db_max_overflow=0,
        db_pool_timeout=0.1,
    )
    pool = db.build_engine(config, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(pool))
    try:
        with TestClient(app) as client:
            with pool.connect():
                response = client.get("/api/integrations")
                assert response.status_code == 503
                assert response.headers["Retry-After"] == "1"
                assert response.headers["X-Request-ID"]
                assert "QueuePool" not in response.text
            assert client.get("/api/integrations").status_code == 200
            assert pool.pool.checkedout() == 0
    finally:
        pool.dispose()


def test_v1_database_connection_refused_is_sanitized(monkeypatch):
    import socket

    from app import main
    from app.core import Settings
    from app.services import INTEGRATION_ID

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"postgresql+psycopg://user:dummy@127.0.0.1:{sock.getsockname()[1]}/db?connect_timeout=1"
        monkeypatch.setattr(main, "settings", lambda: Settings(database_url=url))
        with TestClient(app) as client:
            response = client.get(f"/api/v1/integrations/{INTEGRATION_ID}/events")
            assert response.status_code == 503
            assert response.headers["X-Request-ID"]
            assert response.json() == {"detail": "Database temporarily unavailable"}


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


def test_async_connection_rejects_repeated_timeout_without_disclosing_dsn():
    from types import SimpleNamespace

    import pytest
    from app.db import build_async_engine
    from pydantic import SecretStr

    config = SimpleNamespace(
        database_url=SecretStr("postgresql+psycopg://user:dummy@127.0.0.1/db?connect_timeout=1&connect_timeout=2")
    )
    with pytest.raises(ValueError, match="^connect_timeout must occur once$"):
        build_async_engine(config)
