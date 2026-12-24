from datetime import timedelta
from zlib import crc32

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app import models as m


class EventConflict(Exception):
    pass


class RetryableProcessingError(Exception):
    pass


class DeferredProcessing(Exception):
    def __init__(self, available_at, *, reason="deadline"):
        self.available_at = available_at
        self.reason = reason


def queue_health(db, integration_id, now):
    event, delivery = m.IntakeEvent, m.IntakeDelivery
    pending, known, oldest = db.execute(
        select(func.count(), func.count(event.accepted_at), func.min(event.accepted_at))
        .select_from(event)
        .join(delivery, delivery.event_id == event.id)
        .where(event.integration_id == integration_id, delivery.state == "pending")
    ).one()
    return {
        "pending": pending,
        "unknown_age": pending - known,
        "oldest_known_seconds": max(0, (now - oldest).total_seconds()) if oldest else None,
    }


class IntakeLimit(Exception):
    """Caller must roll back this admission transaction."""


def admit_event(db, integration_id, key, payload, config):
    rate, capacity = config.intake_per_second, config.intake_max_pending
    if not (rate or capacity):
        return accept_event(db, integration_id, key, payload)
    # Two-key PostgreSQL locks have a separate namespace from reconciliation.
    # READ COMMITTED gives each count a new snapshot after obtaining the lock.
    db.execute(select(func.pg_advisory_xact_lock(71005823, func.hashtext(integration_id))))
    event, delivery = m.IntakeEvent, m.IntakeDelivery
    scope = event.integration_id == integration_id
    existing = db.scalar(select(event).where(scope, event.event_key == key))
    if existing is not None:
        if existing.payload != payload:
            raise EventConflict
        return existing.id, False
    if capacity:
        pending = select(event.id).join(delivery).where(scope, delivery.state == "pending")
        if db.scalar(pending.offset(capacity - 1).limit(1)) is not None:
            raise IntakeLimit("Pending queue full")
    now = db.scalar(select(func.clock_timestamp()))
    if rate:
        recent = select(event.id).where(scope, event.accepted_at > now - timedelta(seconds=1))
        if db.scalar(recent.offset(rate - 1).limit(1)) is not None:
            raise IntakeLimit("Event rate exceeded")
    return accept_event(db, integration_id, key, payload, accepted_at=now)


def accept_event(db, integration_id, key, payload, *, accepted_at=None):
    """Call inside the request's transaction."""
    event_id = db.scalar(
        insert(m.IntakeEvent)
        .values(integration_id=integration_id, event_key=key, payload=payload, accepted_at=accepted_at or m.utcnow())
        .on_conflict_do_nothing(index_elements=["integration_id", "event_key"])
        .returning(m.IntakeEvent.id)
    )
    if event_id is not None:
        db.add(m.IntakeDelivery(event_id=event_id, state="pending", attempts=0, available_at=m.utcnow()))
        db.add(m.IntakeWakeup(event_id=event_id))
        return event_id, True
    existing = db.scalar(
        select(m.IntakeEvent).where(
            m.IntakeEvent.integration_id == integration_id,
            m.IntakeEvent.event_key == key,
        )
    )
    if existing.payload != payload:
        raise EventConflict
    return existing.id, False


def record_receipt(db, event_id, now):
    db.execute(
        insert(m.IntakeReceipt)
        .values(
            event_id=event_id,
            applied_at=now,
        )
        .on_conflict_do_nothing(index_elements=["event_id"])
    )


def claim_ready(db, now, *, integration_id=None, limit=1):
    query = select(m.IntakeDelivery).where(
        m.IntakeDelivery.state == "pending",
        m.IntakeDelivery.available_at <= now,
    )
    if integration_id is not None:
        query = query.join(m.IntakeEvent).where(m.IntakeEvent.integration_id == integration_id)
    return db.scalars(
        query.order_by(m.IntakeDelivery.available_at, m.IntakeDelivery.event_id)
        .with_for_update(of=m.IntakeDelivery, skip_locked=True)
        .limit(limit)
    ).all()


def process_one(db, now, apply=record_receipt):
    """Claim and process a delivery inside the caller's transaction."""
    rows = claim_ready(db, now)
    if not rows:
        return None
    return process_claimed(db, rows[0], now, apply)[:2]


def retry_delay(event_id, attempt):
    """Spread simultaneous failures over the final quarter of each retry window."""
    ceiling_ms = 1000 * (2**attempt)
    window = ceiling_ms // 4
    jitter = crc32(f"{event_id}:{attempt}".encode()) % (window + 1)
    return timedelta(milliseconds=ceiling_ms - jitter)


def process_claimed(db, row, now, apply):
    reason = None
    row.attempts += 1
    try:
        with db.begin_nested():
            apply(db, row.event_id, now)
    except DeferredProcessing as deferred:
        reason = deferred.reason
        row.attempts -= 1
        row.available_at = max(deferred.available_at, now + timedelta(seconds=2))
    except RetryableProcessingError:
        reason = "retry"
        row.state = "dead" if row.attempts >= 3 else "pending"
        row.available_at = now + retry_delay(row.event_id, row.attempts)
    else:
        row.state = "processed"
    return row.event_id, row.state, reason


def replay_dead(db, event_id, now):
    """Reset only the requested failed delivery, preserving the original event."""
    row = db.get(m.IntakeDelivery, event_id, with_for_update=True)
    if row is None or row.state != "dead" or db.get(m.IntakeReceipt, event_id):
        return False
    row.state = "pending"
    # Make the replay visible to the broker relay in the same transaction.
    wakeup = db.get(m.IntakeWakeup, event_id, with_for_update=True)
    if wakeup is None:
        db.add(m.IntakeWakeup(event_id=event_id))
    else:
        wakeup.published_at = None
    row.attempts = 0
    row.available_at = now
    return True
