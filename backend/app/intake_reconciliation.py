from datetime import datetime

from app import models as m
from app.intake import DeferredProcessing, RetryableProcessingError, record_receipt
from app.services import INTEGRATION_ID, run_demo


def reconcile_intake(scenario, *, simulator_url=None, http_transport=None):
    """Use complete simulator snapshots as evidence for one queued deal."""
    def apply(db, event_id, now):
        event = db.get(m.IntakeEvent, event_id)
        if event.integration_id != INTEGRATION_ID:
            raise RetryableProcessingError("Unsupported simulator integration")
        result = run_demo(
            db, scenario=scenario, transport="http", now=now,
            source_external_id=event.payload["entity_id"], intake_event_id=event_id,
            simulator_url=simulator_url, http_transport=http_transport,
        )
        outcomes = result.get("outcomes", [])
        if outcomes and outcomes[0]["outcome"] == "pending":
            raise DeferredProcessing(datetime.fromisoformat(outcomes[0]["deadline"]))
        if not outcomes or outcomes[0]["outcome"] == "unknown":
            raise RetryableProcessingError("No definitive reconciliation")
        record_receipt(db, event_id, now)
    return apply
