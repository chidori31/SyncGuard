from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app import models as m


class EventConflict(Exception):
    pass


class RetryableProcessingError(Exception):
    pass


class DeferredProcessing(Exception):
    def __init__(self, available_at):
        self.available_at = available_at


def accept_event(db, integration_id, key, payload):
    """Call inside the request's transaction."""
    event_id = db.scalar(
        insert(m.IntakeEvent)
        .values(integration_id=integration_id, event_key=key, payload=payload)
        .on_conflict_do_nothing(index_elements=["integration_id", "event_key"])
        .returning(m.IntakeEvent.id)
    )
    if event_id is not None:
        db.add(m.IntakeDelivery(event_id=event_id, state="pending", attempts=0,
                                available_at=m.utcnow()))
        return event_id, True
    existing = db.scalar(select(m.IntakeEvent).where(
        m.IntakeEvent.integration_id == integration_id, m.IntakeEvent.event_key == key,
    ))
    if existing.payload != payload:
        raise EventConflict
    return existing.id, False


def record_receipt(db, event_id, now):
    db.execute(insert(m.IntakeReceipt).values(
        event_id=event_id, applied_at=now,
    ).on_conflict_do_nothing(index_elements=["event_id"]))


def process_one(db, now, apply=record_receipt):
    """Run one DB-only handler inside the caller's transaction."""
    row = db.scalar(select(m.IntakeDelivery).where(
        m.IntakeDelivery.state == "pending", m.IntakeDelivery.available_at <= now,
    ).order_by(m.IntakeDelivery.available_at, m.IntakeDelivery.event_id)
        .with_for_update(skip_locked=True).limit(1))
    if row is None:
        return None
    row.attempts += 1
    try:
        with db.begin_nested():
            apply(db, row.event_id, now)
    except DeferredProcessing as deferred:
        row.attempts -= 1
        row.available_at = max(deferred.available_at, now + timedelta(seconds=2))
    except RetryableProcessingError:
        row.state = "dead" if row.attempts >= 3 else "pending"
        row.available_at = now + timedelta(seconds=2 ** row.attempts)
    else:
        row.state = "processed"
    return row.event_id, row.state

def replay_dead(db, event_id, now):
    """Reset only the requested failed delivery, preserving the original event."""
    row = db.get(m.IntakeDelivery, event_id, with_for_update=True)
    if row is None or row.state != "dead" or db.get(m.IntakeReceipt, event_id):
        return False
    row.state = "pending"
    row.attempts = 0
    row.available_at = now
    return True
