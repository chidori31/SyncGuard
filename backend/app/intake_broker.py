"""Persistent wake-up hints; PostgreSQL remains the source of delivery state."""

import json
from contextlib import contextmanager
from uuid import UUID

import pika
from sqlalchemy import select

from app import models as m
from app.intake_reconciliation import process_reconciliation_batch

QUEUE = "syncguard.intake.wakeup.v1"


@contextmanager
def broker_channel(url, queue=QUEUE):
    parameters = pika.URLParameters(url)
    parameters.socket_timeout = 5
    parameters.blocked_connection_timeout = 10
    connection = pika.BlockingConnection(parameters)
    try:
        channel = connection.channel()
        channel.queue_declare(queue=queue, durable=True)
        channel.confirm_delivery()
        yield channel
    finally:
        if connection.is_open:
            connection.close()


def publish_one(db, channel, queue=QUEUE):
    row = db.scalar(
        select(m.IntakeWakeup)
        .where(m.IntakeWakeup.published_at.is_(None))
        .order_by(m.IntakeWakeup.event_id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if row is None:
        return None
    # Caller supplies a confirm-enabled channel. A failed or unroutable publish
    # raises; a crash before DB commit can only cause a duplicate hint.
    channel.basic_publish(
        exchange="",
        routing_key=queue,
        mandatory=True,
        body=json.dumps({"event_id": row.event_id}).encode(),
        properties=pika.BasicProperties(
            content_type="application/json",
            delivery_mode=2,
            message_id=row.event_id,
        ),
    )
    row.published_at = m.utcnow()
    return row.event_id


def receive_one(channel, sessions, scenario, *, queue=QUEUE, run_batch=process_reconciliation_batch):
    delivery, properties, body = channel.basic_get(queue, auto_ack=False)
    if delivery is None:
        return None
    try:
        payload = json.loads(body) if len(body) <= 128 else None
        if not isinstance(payload, dict) or set(payload) != {"event_id"}:
            raise ValueError("Invalid wake-up")
        event_id = str(UUID(payload["event_id"]))
        if properties.message_id != event_id:
            raise ValueError("Invalid message identity")
    except (ValueError, TypeError, AttributeError):
        channel.basic_reject(delivery.delivery_tag, requeue=False)
        return []

    try:
        with sessions.begin() as db:
            results = run_batch(db, m.utcnow(), scenario)
    except Exception:
        if channel.is_open:
            channel.basic_nack(delivery.delivery_tag, requeue=True)
        raise
    channel.basic_ack(delivery.delivery_tag)
    return results
