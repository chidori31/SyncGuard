from contextlib import ExitStack
from datetime import datetime

from sqlalchemy import select

from app import models as m
from app.connectors.base import ConnectorError, MemoryConnector
from app.intake import DeferredProcessing, RetryableProcessingError, record_receipt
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


def reconcile_intake(scenario, *, simulator_url=None, http_transport=None):
    """Collect snapshots without the demo advisory lock, then apply conditionally."""
    def apply(db, event_id, now):
        event = db.get(m.IntakeEvent, event_id)
        if event.integration_id != INTEGRATION_ID:
            raise RetryableProcessingError("Unsupported simulator integration")
        # Select columns rather than caching the ORM integration before the write lock.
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
        except ConnectorError as error:
            raise RetryableProcessingError("Incomplete simulator snapshot") from error

        try:
            result = run_demo(
                db, scenario=scenario, transport="http", now=now,
                source_external_id=event.payload["entity_id"], intake_event_id=event_id,
                source_connector=source_snapshot, target_connector=target_snapshot,
                expected_snapshot=(anchor, previous_check),
            )
        except SnapshotSuperseded:
            raise DeferredProcessing(m.utcnow()) from None

        outcomes = result.get("outcomes", [])
        if outcomes and outcomes[0]["outcome"] == "pending":
            raise DeferredProcessing(datetime.fromisoformat(outcomes[0]["deadline"]))
        if not outcomes or outcomes[0]["outcome"] == "unknown":
            raise RetryableProcessingError("No definitive reconciliation")
        record_receipt(db, event_id, now)
    return apply
