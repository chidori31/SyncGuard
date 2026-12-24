from datetime import timezone
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models as m
from app import services as svc
from app.access import DB, AsyncDB, AsyncIdentity, AsyncOperator, Identity, Operator, demo_only
from app.core import settings
from app.intake import EventConflict, IntakeLimit, admit_event
from app.scenarios import SCENARIOS, Scenario

router = APIRouter(prefix="/api")
intake_v1 = APIRouter(prefix="/api/v1", tags=["intake"])


def tenant_integration(db: Session, integration_id: str, organization_id: str):
    row = db.scalar(
        select(m.Integration).where(
            m.Integration.id == integration_id, m.Integration.organization_id == organization_id
        )
    )
    if row is None:
        raise HTTPException(404, "Integration not found")
    return row


def incident_data(row):
    return {
        name: getattr(row, name)
        for name in (
            "id",
            "organization_id",
            "integration_id",
            "rule_id",
            "source_external_id",
            "type",
            "severity",
            "status",
            "title",
            "description",
            "currency",
            "detected_at",
            "last_seen_at",
            "resolved_at",
            "timeline",
        )
    } | {"metadata": row.details, "business_value_at_risk": str(row.business_value_at_risk)}


def rule_data(row, integration):
    return {
        name: getattr(row, name)
        for name in (
            "id",
            "integration_id",
            "name",
            "source_entity_type",
            "target_entity_type",
            "source_condition",
            "match_strategy",
            "maximum_delay",
            "severity",
        )
    } | {"source_connector": integration.source_connector_id, "target_connector": integration.target_connector_id}


@router.get("/integrations")
def integrations(db: DB, principal: Identity):
    rows = db.scalars(select(m.Integration).where(m.Integration.organization_id == principal.organization_id)).all()
    if not rows:
        return []
    grouped = {}
    for incident in db.scalars(
        select(m.Incident).where(
            m.Incident.organization_id == principal.organization_id, m.Incident.status.in_(svc.ACTIVE)
        )
    ):
        grouped.setdefault(incident.integration_id, []).append(incident)
    return [svc.integration_summary(row, grouped.get(row.id, [])) for row in rows]


@router.get("/integrations/{integration_id}")
def integration(integration_id: str, db: DB, principal: Identity):
    return svc.integration_data(db, tenant_integration(db, integration_id, principal.organization_id))


@router.get("/incidents")
def incidents(
    db: DB,
    principal: Identity,
    status: Literal["OPEN", "ACKNOWLEDGED", "RESOLVED"] | None = None,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    query = select(m.Incident).where(m.Incident.organization_id == principal.organization_id)
    if status:
        query = query.where(m.Incident.status == status)
    return [
        incident_data(row)
        for row in db.scalars(query.order_by(m.Incident.detected_at.desc(), m.Incident.id).limit(limit).offset(offset))
    ]


@router.get("/incidents/{incident_id}")
def incident(incident_id: str, db: DB, principal: Identity):
    row = db.scalar(
        select(m.Incident).where(m.Incident.id == incident_id, m.Incident.organization_id == principal.organization_id)
    )
    if row is None:
        raise HTTPException(404, "Incident not found")
    data = incident_data(row)
    integration = db.get(m.Integration, row.integration_id)
    data["integration"] = svc.integration_data(db, integration)
    data["business_rule"] = rule_data(db.get(m.BusinessRule, row.rule_id), integration)
    evidence = db.scalars(
        select(m.IncidentEvidence)
        .join(m.Observation, m.Observation.id == m.IncidentEvidence.observation_id)
        .where(
            m.IncidentEvidence.incident_id == row.id,
            m.Observation.organization_id == principal.organization_id,
            m.Observation.integration_id == row.integration_id,
        )
        .order_by(m.IncidentEvidence.captured_at.desc(), m.IncidentEvidence.id)
        .limit(50)
    ).all()
    data["evidence"] = [{"id": e.id, "captured_at": e.captured_at, **e.data} for e in evidence]
    return data


class StatusUpdate(BaseModel):
    status: Literal["ACKNOWLEDGED"]


@router.patch("/incidents/{incident_id}")
def acknowledge(incident_id: str, body: StatusUpdate, db: DB, principal: Operator):
    if principal.organization_id == svc.ORG_ID:
        svc.lock_demo(db)
    row = db.scalar(
        select(m.Incident)
        .where(m.Incident.id == incident_id, m.Incident.organization_id == principal.organization_id)
        .with_for_update()
    )
    if row is None:
        raise HTTPException(404, "Incident not found")
    if row.status == "RESOLVED":
        raise HTTPException(409, "Resolved incident cannot be acknowledged")
    if row.status != body.status:
        row.status = body.status
        svc.timeline(row, body.status, m.utcnow())
    db.commit()
    return incident_data(row)


@router.get("/rules")
def rules(db: DB, principal: Identity):
    pairs = (
        select(m.BusinessRule, m.Integration)
        .join(
            m.Integration,
            (m.Integration.id == m.BusinessRule.integration_id)
            & (m.Integration.organization_id == m.BusinessRule.organization_id),
        )
        .where(m.BusinessRule.organization_id == principal.organization_id)
    )
    return [rule_data(rule, integration) for rule, integration in db.execute(pairs)]


class DemoRequest(BaseModel):
    scenario: Scenario = "baseline"
    transport: Literal["memory", "http"] = "memory"
    model_config = {"extra": "forbid"}


@router.get("/demo/scenarios", dependencies=[Depends(demo_only)])
def demo_scenarios():
    return SCENARIOS


@router.post("/demo/run", dependencies=[Depends(demo_only)])
def run_demo(db: DB, body: DemoRequest = Body(default_factory=DemoRequest)):
    return svc.run_demo(db, scenario=body.scenario, transport=body.transport)


@router.get("/integrations/{integration_id}/checks")
def checks(integration_id: str, db: DB, principal: Identity, limit: int = Query(10, ge=1, le=50)):
    tenant_integration(db, integration_id, principal.organization_id)
    rows = db.scalars(
        select(m.CheckRun)
        .where(m.CheckRun.organization_id == principal.organization_id, m.CheckRun.integration_id == integration_id)
        .order_by(m.CheckRun.completed_at.desc(), m.CheckRun.id)
        .limit(limit)
    ).all()
    result = []
    for row in rows:
        observations = db.scalars(
            select(m.Observation)
            .where(
                m.Observation.run_id == row.id,
                m.Observation.organization_id == principal.organization_id,
                m.Observation.integration_id == integration_id,
            )
            .order_by(m.Observation.source_external_id)
        ).all()
        result.append(
            {
                name: getattr(row, name)
                for name in (
                    "id",
                    "scenario",
                    "transport",
                    "status",
                    "started_at",
                    "completed_at",
                    "entities_checked",
                    "incidents_created",
                    "diagnostics",
                )
            }
            | {
                "observations": [
                    {
                        "id": obs.id,
                        "source_external_id": obs.source_external_id,
                        "outcome": obs.outcome,
                        "data": obs.data,
                    }
                    for obs in observations
                ]
            }
        )
    return result


@router.get("/dashboard")
def dashboard(db: DB, principal: Identity):
    integrations = db.scalars(
        select(m.Integration).where(m.Integration.organization_id == principal.organization_id)
    ).all()
    incidents = db.scalars(
        select(m.Incident).where(
            m.Incident.organization_id == principal.organization_id, m.Incident.status.in_(svc.ACTIVE)
        )
    ).all()
    return {
        "integrations": len(integrations),
        "healthy": sum(i.status == "HEALTHY" for i in integrations),
        "delayed": sum(i.status == "DELAYED" for i in integrations),
        "broken": sum(i.status == "BROKEN" for i in integrations),
        "unknown": sum(i.status == "UNKNOWN" for i in integrations),
        "open_incidents": len(incidents),
        "business_value_at_risk": str(svc.risk_total(incidents)),
        "currency": "RUB",
        "risk_by_currency": svc.risk_by_currency(incidents),
    }


class IntakeRequest(BaseModel):
    event_key: Annotated[str, Field(min_length=1, max_length=128)]
    entity_id: Annotated[str, Field(min_length=1, max_length=128)]
    occurred_at: AwareDatetime
    amount: Annotated[Decimal, Field(max_digits=18, decimal_places=2, allow_inf_nan=False)]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    version: Literal[1] = 1


def require_intake_access(db, integration_id, principal):
    if principal.demo and integration_id != svc.INTEGRATION_ID:
        raise HTTPException(404, "Integration not found")
    tenant_integration(db, integration_id, principal.organization_id)


@router.post("/integrations/{integration_id}/events")
def ingest_event(integration_id: str, body: IntakeRequest, db: DB, response: Response, principal: Operator):
    require_intake_access(db, integration_id, principal)
    payload = body.model_dump(mode="json", exclude={"event_key"})
    payload["occurred_at"] = body.occurred_at.astimezone(timezone.utc).isoformat()
    payload["amount"] = format(body.amount if body.amount else Decimal(0), ".2f")
    try:
        event_id, created = admit_event(db, integration_id, body.event_key, payload, settings())
    except IntakeLimit as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": "1"}) from None
    except EventConflict:
        raise HTTPException(409, "Event key already used with a different payload") from None
    db.commit()
    response.status_code = 201 if created else 200
    return {"event_id": event_id, "created": created}


@intake_v1.post("/integrations/{integration_id}/events")
async def ingest_event_v1(
    integration_id: UUID,
    body: IntakeRequest,
    db: AsyncDB,
    response: Response,
    principal: AsyncOperator,
):
    return await db.run_sync(lambda session: ingest_event(str(integration_id), body, session, response, principal))


@intake_v1.get("/integrations/{integration_id}/events/health")
async def intake_health_v1(integration_id: UUID, db: AsyncDB, principal: AsyncIdentity):
    from app.intake import queue_health

    await db.run_sync(require_intake_access, str(integration_id), principal)
    return await db.run_sync(queue_health, str(integration_id), m.utcnow())


@intake_v1.get("/integrations/{integration_id}/events")
async def list_events_v1(
    integration_id: UUID,
    db: AsyncDB,
    principal: AsyncIdentity,
    state: Literal["pending", "processed", "dead"] | None = None,
    order: Literal["asc", "desc"] = "asc",
    cursor: UUID | None = None,
    limit: int = Query(25, ge=1, le=100),
):
    """List event metadata for an integration visible to the current principal."""
    await db.run_sync(require_intake_access, str(integration_id), principal)
    event = m.IntakeEvent
    delivery = m.IntakeDelivery
    query = (
        select(event.id, event.event_key, delivery.state, delivery.attempts, delivery.available_at)
        .join(
            delivery,
            delivery.event_id == event.id,
        )
        .where(event.integration_id == str(integration_id))
    )
    if state is not None:
        query = query.where(delivery.state == state)
    if cursor is not None:
        query = query.where(event.id > str(cursor) if order == "asc" else event.id < str(cursor))
    query = query.order_by(event.id.asc() if order == "asc" else event.id.desc()).limit(limit + 1)
    rows = (await db.execute(query)).mappings().all()
    return {
        "items": [dict(row) for row in rows[:limit]],
        "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
    }


@intake_v1.post("/integrations/{integration_id}/events/{event_id}/replay")
async def replay_event_v1(integration_id: UUID, event_id: UUID, db: AsyncDB, principal: AsyncOperator):
    from app.intake import replay_dead

    await db.run_sync(require_intake_access, str(integration_id), principal)
    event = await db.get(m.IntakeEvent, str(event_id))
    if event is None or event.integration_id != str(integration_id):
        raise HTTPException(404, "Event not found")
    if not await db.run_sync(replay_dead, event.id, m.utcnow()):
        raise HTTPException(409, "Delivery not eligible for replay")
    await db.commit()
    return {"event_id": str(event_id), "state": "pending"}


@router.get("/session")
def session_info(principal: Identity, db: DB):
    org = db.get(m.Organization, principal.organization_id)
    return {"role": principal.role, "demo": principal.demo, "organization": org.name if org else "Демо-компания"}
