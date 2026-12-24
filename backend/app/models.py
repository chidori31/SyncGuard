from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def uid():
    return str(uuid4())


def utcnow():
    return datetime.now(timezone.utc)


class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(200), nullable=False)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    email: Mapped[str] = mapped_column(String(200), nullable=False)
    __table_args__ = (UniqueConstraint("organization_id", "email"),)


class Connector(Base):
    __tablename__ = "connectors"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    type: Mapped[str] = mapped_column(String(40), nullable=False)
    __table_args__ = (UniqueConstraint("organization_id", "id"),)


class Integration(Base):
    __tablename__ = "integrations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    source_connector_id: Mapped[str] = mapped_column(String(36), nullable=False)
    target_connector_id: Mapped[str] = mapped_column(String(36), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="UNKNOWN")
    last_check: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_successful_sync: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    entities_checked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    demo_anchor: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    intake_retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    intake_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        ForeignKeyConstraint(
            ["organization_id", "source_connector_id"], ["connectors.organization_id", "connectors.id"]
        ),
        ForeignKeyConstraint(
            ["organization_id", "target_connector_id"], ["connectors.organization_id", "connectors.id"]
        ),
        CheckConstraint("status IN ('UNKNOWN','HEALTHY','DELAYED','BROKEN')"),
    )


class BusinessRule(Base):
    __tablename__ = "business_rules"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    integration_id: Mapped[str] = mapped_column(String(36), nullable=False)
    name: Mapped[str] = mapped_column(String(250), nullable=False)
    source_entity_type: Mapped[str] = mapped_column(String(40), nullable=False, default="deal")
    target_entity_type: Mapped[str] = mapped_column(String(40), nullable=False, default="customer_order")
    source_condition: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=lambda: {"status": "WON"})
    match_strategy: Mapped[str] = mapped_column(String(60), nullable=False, default="external_reference")
    maximum_delay: Mapped[int] = mapped_column(Integer, nullable=False, default=300)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="CRITICAL")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    __table_args__ = (
        UniqueConstraint("organization_id", "integration_id", "id"),
        ForeignKeyConstraint(
            ["organization_id", "integration_id"], ["integrations.organization_id", "integrations.id"]
        ),
        CheckConstraint("maximum_delay >= 0"),
        CheckConstraint("severity IN ('INFO','WARNING','CRITICAL')"),
    )


class ExternalEntity(Base):
    __tablename__ = "external_entities"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    connector_id: Mapped[str] = mapped_column(String(36), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(40), nullable=False)
    external_id: Mapped[str] = mapped_column(String(100), nullable=False)
    normalized_data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        ForeignKeyConstraint(["organization_id", "connector_id"], ["connectors.organization_id", "connectors.id"]),
        UniqueConstraint("organization_id", "connector_id", "entity_type", "external_id"),
    )


class Observation(Base):
    __tablename__ = "observations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("check_runs.id"), nullable=True, index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    integration_id: Mapped[str] = mapped_column(String(36), nullable=False)
    source_external_id: Mapped[str] = mapped_column(String(100), nullable=False)
    outcome: Mapped[str] = mapped_column(String(40), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "integration_id"], ["integrations.organization_id", "integrations.id"]
        ),
    )


class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    integration_id: Mapped[str] = mapped_column(String(36), nullable=False)
    rule_id: Mapped[str] = mapped_column(String(36), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    source_external_id: Mapped[str] = mapped_column(String(100), nullable=False)
    type: Mapped[str] = mapped_column(String(40), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="OPEN", index=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(String(1000), nullable=False)
    business_value_at_risk: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="RUB")
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    details: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)
    timeline: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "integration_id", "rule_id"],
            ["business_rules.organization_id", "business_rules.integration_id", "business_rules.id"],
        ),
        CheckConstraint("status IN ('OPEN','ACKNOWLEDGED','RESOLVED')"),
        CheckConstraint("severity IN ('INFO','WARNING','CRITICAL')"),
        CheckConstraint("business_value_at_risk >= 0"),
    )


class IncidentEvidence(Base):
    __tablename__ = "incident_evidence"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False, index=True)
    observation_id: Mapped[str] = mapped_column(ForeignKey("observations.id"), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    __table_args__ = (UniqueConstraint("incident_id", "observation_id"),)


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(20), nullable=False, default="in_app")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="RECORDED")


class CheckRun(Base):
    __tablename__ = "check_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    integration_id: Mapped[str] = mapped_column(String(36), nullable=False)
    scenario: Mapped[str] = mapped_column(String(30), nullable=False)
    transport: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    entities_checked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    incidents_created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    diagnostics: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "integration_id"], ["integrations.organization_id", "integrations.id"]
        ),
        CheckConstraint("status IN ('UNKNOWN','HEALTHY','DELAYED','BROKEN')"),
        CheckConstraint("transport IN ('memory','http')"),
    )


class IntakeEvent(Base):
    __tablename__ = "intake_events"
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    integration_id: Mapped[str] = mapped_column(ForeignKey("integrations.id"), nullable=False)
    event_key: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    __table_args__ = (
        UniqueConstraint("integration_id", "event_key"),
        Index("ix_intake_acceptance", integration_id, accepted_at),
    )


class IntakeDelivery(Base):
    __tablename__ = "intake_deliveries"
    event_id: Mapped[str] = mapped_column(ForeignKey("intake_events.id"), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        Index("ix_intake_deliveries_pending", available_at, event_id, postgresql_where=(state == "pending")),
    )


class IntakeReceipt(Base):
    __tablename__ = "intake_receipts"
    event_id: Mapped[str] = mapped_column(ForeignKey("intake_events.id"), primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class IntakeWakeup(Base):
    __tablename__ = "intake_wakeups"
    event_id: Mapped[str] = mapped_column(ForeignKey("intake_events.id", ondelete="CASCADE"), primary_key=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (Index("ix_intake_wakeups_unsent", event_id, postgresql_where=published_at.is_(None)),)
