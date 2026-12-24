from contextlib import ExitStack
from datetime import datetime, timedelta

from sqlalchemy import select, text, update

from app import models as m
from app.connectors.base import ConnectorError, MemoryConnector
from app.intake import DeferredProcessing, RetryableProcessingError, claim_ready, process_claimed, record_receipt
from app.services import (
    INTEGRATION_ID,
    SnapshotSuperseded,
    demo_anchor_for,
    open_http_demo_connectors,
    require_complete,
    run_demo,
)


def capture(connector):
    if not connector.healthcheck():
        raise ConnectorError("Connector unavailable")
    entities = connector.fetch_entities()
    require_complete(connector)
    snapshot = MemoryConnector(entities)
    snapshot.metrics = dict(connector.metrics)
    return snapshot


DEMO_CAPTURE_LOCK_ID = 71005822


def reconcile_intake(scenario, *, simulator_url=None, http_transport=None):
    """Collect and apply a fresh snapshot for a single delivery."""

    def apply(db, event_id, now):
        event = db.get(m.IntakeEvent, event_id)
        if event.integration_id != INTEGRATION_ID:
            raise RetryableProcessingError("Unsupported simulator integration")
        apply_snapshot = prepare_snapshot(db, now, scenario, simulator_url, http_transport)
        if apply_snapshot is None:
            raise RetryableProcessingError("Incomplete simulator snapshot")
        apply_snapshot(db, event_id, now)

    return apply


def process_reconciliation_batch(db, now, scenario, *, simulator_url=None, http_transport=None):
    """Claim only events present before a bounded, shared collection."""
    if not db.scalar(text("select pg_try_advisory_xact_lock(:key)"), {"key": DEMO_CAPTURE_LOCK_ID}):
        return []
    rows = claim_ready(db, now, integration_id=INTEGRATION_ID, limit=16)
    if not rows:
        return []
    # The transaction advisory lock admits exactly one probe after the cooldown.
    retry_after, failures = db.execute(
        select(
            m.Integration.intake_retry_after,
            m.Integration.intake_failures,
        ).where(m.Integration.id == INTEGRATION_ID)
    ).one()
    if retry_after and now < retry_after:
        for row in rows:
            row.available_at = retry_after
        return [(row.event_id, "pending", "circuit_open") for row in rows]

    apply_snapshot = prepare_snapshot(db, now, scenario, simulator_url, http_transport)
    if apply_snapshot is None:
        # Count failed captures, not the number of deliveries sharing one capture.
        delay = min(60, 2 ** min(failures, 6))
        next_probe = max(now, m.utcnow()) + timedelta(seconds=delay)
        db.execute(
            update(m.Integration)
            .where(m.Integration.id == INTEGRATION_ID)
            .values(
                intake_failures=min(7, failures + 1),
                intake_retry_after=next_probe,
            )
        )

        # No delivery has been evaluated yet. A shared outage must not
        # exhaust per-event retries merely because a row led the probe.
        for row in rows:
            row.available_at = next_probe
        return [(row.event_id, "pending", "retry") for row in rows]
    elif failures:
        db.execute(
            update(m.Integration)
            .where(m.Integration.id == INTEGRATION_ID)
            .values(
                intake_failures=0,
                intake_retry_after=None,
            )
        )
    return [process_claimed(db, row, now, apply_snapshot) for row in rows]


def prepare_snapshot(db, now, scenario, simulator_url, http_transport):
    # Read columns rather than caching the ORM integration before the write lock.
    connector_id, previous_anchor, previous_check = db.execute(
        select(
            m.Integration.source_connector_id,
            m.Integration.demo_anchor,
            m.Integration.last_check,
        ).where(m.Integration.id == INTEGRATION_ID)
    ).one()
    anchor = demo_anchor_for(db, connector_id, previous_anchor, now)
    try:
        with ExitStack() as stack:
            source, target = open_http_demo_connectors(stack, scenario, anchor, now, simulator_url, http_transport)
            source_snapshot, target_snapshot = capture(source), capture(target)
    except ConnectorError:
        return None

    def apply(db, event_id, observed):
        nonlocal previous_check
        event = db.get(m.IntakeEvent, event_id)
        try:
            result = run_demo(
                db,
                scenario=scenario,
                transport="http",
                now=observed,
                source_external_id=event.payload["entity_id"],
                intake_event_id=event_id,
                source_connector=source_snapshot,
                target_connector=target_snapshot,
                expected_snapshot=(anchor, previous_check),
            )
        except SnapshotSuperseded:
            raise DeferredProcessing(m.utcnow(), reason="stale") from None

        outcomes = result.get("outcomes", [])
        if outcomes and outcomes[0]["outcome"] == "pending":
            raise DeferredProcessing(datetime.fromisoformat(outcomes[0]["deadline"]))
        if not outcomes or outcomes[0]["outcome"] == "unknown":
            raise RetryableProcessingError("No definitive reconciliation")
        record_receipt(db, event_id, observed)
        # Our own writes do not age this snapshot; the write lock lasts through batch commit.
        previous_check = observed

    return apply
