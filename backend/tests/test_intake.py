from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from app import models as m
from app.db import get_session
from app.intake import RetryableProcessingError, process_one, record_receipt
from app.main import app
from app.services import seed
from fastapi.testclient import TestClient
from sqlalchemy import func, select


def test_concurrent_intake_and_worker_recovery(database):
    with database.begin() as db:
        integration, _ = seed(db)
        integration_id = integration.id

    def sessions():
        with database() as db:
            yield db

    app.dependency_overrides[get_session] = sessions
    payload = {"event_key": "import-1", "entity_id": "invoice-1",
               "occurred_at": "2026-01-01T10:00:00+03:00", "amount": "17.00",
               "currency": "RUB"}
    path = f"/api/integrations/{integration_id}/events"
    try:
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda _: client.post(path, json=payload), range(4)))
            assert sorted(res.status_code for res in responses) == [200, 200, 200, 201]
            ids = {res.json()["event_id"] for res in responses}
            event_id, = ids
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
