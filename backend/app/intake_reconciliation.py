from contextlib import ExitStack
from datetime import datetime

from sqlalchemy import select, text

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
        apply_snapshot(db, event_id, now)
    return apply


def process_reconciliation_batch(db, now, scenario, *, simulator_url=None, http_transport=None):
    """Claim only events present before a bounded, shared collection."""
    if not db.scalar(text("select pg_try_advisory_xact_lock(:key)"), {"key": DEMO_CAPTURE_LOCK_ID}):
        return []
    rows = claim_ready(db, now, integration_id=INTEGRATION_ID, limit=16)
    if not rows:
        return []
    apply_snapshot = prepare_snapshot(db, now, scenario, simulator_url, http_transport)
    return [process_claimed(db, row, now, apply_snapshot) for row in rows]


def prepare_snapshot(db, now, scenario, simulator_url, http_transport):
    # Read columns rather than caching the ORM integration before the write lock.
    connector_id, previous_anchor, previous_check = db.execute(select(
        m.Integration.source_connector_id, m.Integration.demo_anchor, m.Integration.last_check,
    ).where(m.Integration.id == INTEGRATION_ID)).one()
    anchor = demo_anchor_for(db, connector_id, previous_anchor, now)
    try:
        with ExitStack() as stack:
            source, target = open_http_demo_connectors(
                stack, scenario, anchor, now, simulator_url, http_transport
            )
            source_snapshot, target_snapshot = capture(source), capture(target)
    except ConnectorError:
        def unavailable(db, event_id, observed):
            raise RetryableProcessingError("Incomplete simulator snapshot")
        return unavailable

    def apply(db, event_id, observed):
        nonlocal previous_check
        event = db.get(m.IntakeEvent, event_id)
        try:
            result = run_demo(
                db, scenario=scenario, transport="http", now=observed,
                source_external_id=event.payload["entity_id"], intake_event_id=event_id,
                source_connector=source_snapshot, target_connector=target_snapshot,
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
