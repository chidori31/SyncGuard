from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from app import models as m
from app.db import get_session
from app.intake import RetryableProcessingError, process_one, record_receipt
from app.main import app
from app.services import seed
from fastapi.testclient import TestClient
from sqlalchemy import func, select


def test_retry_spread_after_shared_outage(database):
    from app.intake import accept_event, claim_ready, process_claimed, retry_delay

    def outage(*args):
        raise RetryableProcessingError

    with database.begin() as db:
        integration, _ = seed(db)
        for i in range(32):
            accept_event(db, integration.id, f"outage-{i}", {"entity_id": "5821"})
        db.flush()
        now = m.utcnow()
        rows = claim_ready(db, now, limit=32)
        assert len(rows) == 32
        for attempt in (1, 2):
            for row in rows:
                assert process_claimed(db, row, now, outage)[1:] == ("pending", "retry")
                assert row.available_at - now == retry_delay(row.event_id, attempt)
            delays = {(row.available_at - now).total_seconds() for row in rows}
            assert len(delays) >= 16
            assert min(delays) >= 0.75 * 2**attempt
            assert max(delays) <= 2**attempt
            now += timedelta(seconds=2**attempt)
        for row in rows:
            assert process_claimed(db, row, now, outage)[1] == "dead"


def test_http_backpressure_is_atomic_and_duplicates_are_free(database, monkeypatch):
    from app.core import settings

    monkeypatch.setattr(settings(), "intake_max_pending", 2)
    with database.begin() as db:
        integration, _ = seed(db)
        path = f"/api/v1/integrations/{integration.id}/events"

    def sessions():
        with database() as db:
            yield db

    app.dependency_overrides[get_session] = sessions
    bodies = [
        {
            "event_key": str(i),
            "entity_id": "invoice",
            "occurred_at": "2026-01-01T10:00:00Z",
            "amount": "17",
            "currency": "RUB",
        }
        for i in range(10)
    ]
    try:
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=5) as pool:
            responses = list(pool.map(lambda body: client.post(path, json=body), bodies))
            assert sorted(r.status_code for r in responses) == [201] * 2 + [429] * 8
            saved = next(body for body, r in zip(bodies, responses, strict=True) if r.status_code == 201)
            denied = next(body for body, r in zip(bodies, responses, strict=True) if r.status_code == 429)
            legacy = path.replace("/v1", "")
            assert client.post(legacy, json=saved).status_code == 200
            assert client.post(path, json=saved | {"amount": "90"}).status_code == 409
            rejected = client.post(legacy, json=denied)
            assert rejected.status_code == 429 and rejected.headers["Retry-After"] == "1"
            with database.begin() as db:
                for model in (m.IntakeEvent, m.IntakeDelivery, m.IntakeWakeup):
                    assert db.query(model).count() == 2
                process_one(db, m.utcnow())
            assert client.post(path, json=denied).status_code == 201
    finally:
        app.dependency_overrides.pop(get_session)


def test_rolling_window_is_per_integration_and_expires(database):
    import pytest
    from app.core import Settings
    from app.intake import IntakeLimit, admit_event

    config = Settings(intake_per_second=1)
    with database.begin() as db:
        integration, _ = seed(db)
        second = m.Integration(
            organization_id=integration.organization_id,
            name="Second",
            source_connector_id=integration.source_connector_id,
            target_connector_id=integration.target_connector_id,
        )
        db.add(second)
        db.flush()
        identity, _ = admit_event(db, integration.id, "first", {}, config)
        assert admit_event(db, second.id, "first", {}, config)[1]
        with pytest.raises(IntakeLimit, match="rate"):
            admit_event(db, integration.id, "next", {}, config)
        db.get(m.IntakeEvent, identity).accepted_at -= timedelta(seconds=2)
        db.flush()
        assert admit_event(db, integration.id, "next", {}, config)[1]


def test_concurrent_intake_and_worker_recovery(database):
    with database.begin() as db:
        integration, _ = seed(db)
        integration_id = integration.id

    def sessions():
        with database() as db:
            yield db

    app.dependency_overrides[get_session] = sessions
    payload = {
        "event_key": "import-1",
        "entity_id": "invoice-1",
        "occurred_at": "2026-01-01T10:00:00+03:00",
        "amount": "17.00",
        "currency": "RUB",
    }
    path = f"/api/integrations/{integration_id}/events"
    try:
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda _: client.post(path, json=payload), range(4)))
            assert sorted(res.status_code for res in responses) == [200, 200, 200, 201]
            ids = {res.json()["event_id"] for res in responses}
            (event_id,) = ids
            equivalent = payload | {"amount": "17", "occurred_at": "2026-01-01T07:00:00Z"}
            assert client.post(path, json=equivalent).json() == {"event_id": event_id, "created": False}
            assert client.post(path, json=payload | {"amount": "18.00"}).status_code == 409

            zero = payload | {"event_key": "zero", "amount": "-0.00"}
            assert client.post(path, json=zero).status_code == 201
            assert client.post(path, json=zero | {"amount": "0"}).status_code == 200
            with database.begin() as db:
                zero_id = db.scalar(select(m.IntakeEvent.id).where(m.IntakeEvent.event_key == "zero"))
                db.delete(db.get(m.IntakeDelivery, zero_id))
                db.flush()
                db.delete(db.get(m.IntakeEvent, zero_id))
    finally:
        app.dependency_overrides.pop(get_session)

    now = m.utcnow()

    def fail_after_write(db, event_id, timestamp):
        record_receipt(db, event_id, timestamp)
        raise RetryableProcessingError

    with database.begin() as db:
        assert process_one(db, now, apply=fail_after_write) == (event_id, "pending")
    with database.begin() as db:
        assert db.scalar(select(func.count()).select_from(m.IntakeReceipt)) == 0
        assert process_one(db, now) is None
        assert process_one(db, now + timedelta(seconds=2)) == (event_id, "processed")
    with database.begin() as db:
        assert process_one(db, now + timedelta(seconds=10)) is None
        assert db.scalar(select(func.count()).select_from(m.IntakeReceipt)) == 1
        assert db.get(m.IntakeEvent, event_id).payload["occurred_at"].endswith("07:00:00+00:00")


def test_dead_delivery_replay_is_targeted_and_idempotent(database):
    from app.intake import accept_event, replay_dead

    with database.begin() as db:
        integration, _ = seed(db)
        event_id, _ = accept_event(db, integration.id, "exhausted", {"version": 1})
    now = m.utcnow()

    def fail(db, event_id, timestamp):
        raise RetryableProcessingError

    for offset, state in ((0, "pending"), (2, "pending"), (6, "dead")):
        with database.begin() as db:
            assert process_one(db, now + timedelta(seconds=offset), apply=fail) == (event_id, state)
    with database.begin() as db:
        assert process_one(db, now + timedelta(days=1)) is None
        assert replay_dead(db, event_id, now)
        assert not replay_dead(db, event_id, now)
    with database.begin() as db:
        assert process_one(db, now) == (event_id, "processed")
        assert not replay_dead(db, event_id, now)
        assert db.get(m.IntakeReceipt, event_id) is not None


def test_versioned_queue_filters_and_paginates_without_exposing_other_integrations(database):
    from app.db import get_session
    from app.intake import accept_event, process_one
    from app.main import app
    from app.services import INTEGRATION_ID, seed
    from fastapi.testclient import TestClient

    with database.begin() as db:
        integration, _ = seed(db)
        foreign = m.Integration(
            organization_id=integration.organization_id,
            name="Other integration",
            source_connector_id=integration.source_connector_id,
            target_connector_id=integration.target_connector_id,
        )
        db.add(foreign)
        db.flush()
        foreign_id = foreign.id
        accept_event(db, foreign_id, "isolated-entry", {"entity_id": "private"})
        for key in ["first", "second", "third"]:
            accept_event(db, integration.id, key, {"entity_id": "5821"})
        process_one(db, m.utcnow())
        process_one(db, m.utcnow())

    def sessions():
        with database() as db:
            yield db

    app.dependency_overrides[get_session] = sessions
    try:
        with TestClient(app) as client:
            path = f"/api/v1/integrations/{INTEGRATION_ID}/events"
            first = client.get(path, params={"limit": 1}).json()
            second = client.get(path, params={"limit": 2, "cursor": first["next_cursor"]}).json()
            combined = first["items"] + second["items"]
            assert len({item["id"] for item in combined}) == 3
            assert second["next_cursor"] is None
            assert {item["event_key"] for item in combined} == {"first", "second", "third"}
            assert all("payload" not in item for item in combined)
            inverse = client.get(path, params={"order": "desc"}).json()["items"]
            assert inverse == list(reversed(combined))
            processed = client.get(path, params={"state": "processed"}).json()["items"]
            assert len(processed) == 1
            assert client.get(path, params={"limit": 101}).status_code == 422
            other_path = f"/api/v1/integrations/{foreign_id}/events"
            assert client.get(other_path).status_code == 404
            assert client.get(other_path + "/health").status_code == 404
            health = client.get(path + "/health").json()
            assert health["pending"] == 2 and health["unknown_age"] == 0
            assert health["oldest_known_seconds"] >= 0
    finally:
        app.dependency_overrides.pop(get_session)


def test_queue_age_survives_deferral_and_unknown_legacy_dates(database):
    from datetime import timedelta

    from app.intake import accept_event, queue_health
    from app.services import seed

    with database.begin() as db:
        integration, _ = seed(db)
        now = m.utcnow()
        for key, stamp in (("legacy", None), ("fresh", now - timedelta(seconds=90))):
            identity, _ = accept_event(db, integration.id, key, {})
            db.flush()
            db.get(m.IntakeEvent, identity).accepted_at = stamp
            db.get(m.IntakeDelivery, identity).available_at = now + timedelta(hours=1)
        db.flush()
        assert queue_health(db, integration.id, now) == {
            "pending": 2,
            "unknown_age": 1,
            "oldest_known_seconds": 90,
        }


def test_replay_requires_operator_scope_and_dead_state(database):
    from uuid import uuid4

    from app.access import Principal, async_principal

    with database.begin() as db:
        integration, _ = seed(db)
        iid, org = integration.id, integration.organization_id

    def sessions():
        with database() as db:
            yield db

    app.dependency_overrides[get_session] = sessions
    try:
        with TestClient(app) as client:
            base = f"/api/v1/integrations/{iid}/events"
            created = client.post(
                base,
                json={
                    "event_key": "browser-replay",
                    "entity_id": "5821",
                    "occurred_at": "2026-01-01T10:00:00Z",
                    "amount": "17.00",
                    "currency": "RUB",
                },
            )
            event_id = created.json()["event_id"]
            path = f"{base}/{event_id}/replay"
            assert client.post(path).status_code == 409
            with database.begin() as db:
                db.get(m.IntakeDelivery, event_id).state = "dead"
                db.get(m.IntakeWakeup, event_id).published_at = m.utcnow()
            app.dependency_overrides[async_principal] = lambda: Principal(org, "viewer")
            assert client.post(path).status_code == 403
            app.dependency_overrides[async_principal] = lambda: Principal(str(uuid4()), "operator")
            assert client.post(path).status_code == 404
            app.dependency_overrides[async_principal] = lambda: Principal(org, "operator")
            assert client.post(path).json() == {"event_id": event_id, "state": "pending"}
            with database.begin() as db:
                assert db.get(m.IntakeWakeup, event_id).published_at is None
            assert client.post(path).status_code == 409
    finally:
        app.dependency_overrides.pop(async_principal, None)
        app.dependency_overrides.pop(get_session, None)
