import os
from uuid import uuid4

import pytest
from app import models as m
from app.intake import accept_event, process_one
from app.intake_broker import broker_channel, publish_one, receive_one
from app.services import seed
from sqlalchemy import func, select


def add_event(db, key):
    integration, _ = seed(db)
    return accept_event(db, integration.id, key, {"entity_id": "5821"})[0]


def run_receipt(db, now, scenario):
    result = process_one(db, now)
    return [result] if result else []


def test_outbox_is_atomic_and_failed_publish_keeps_row(database):
    class RejectingChannel:
        def basic_publish(self, **kwargs):
            raise OSError("no confirm")

    with pytest.raises(RuntimeError, match="abort"):
        with database.begin() as db:
            add_event(db, "aborted")
            raise RuntimeError("abort")
    with database.begin() as db:
        assert db.scalar(select(func.count()).select_from(m.IntakeWakeup)) == 0
        event_id = add_event(db, "committed")
    with pytest.raises(OSError, match="no confirm"):
        with database.begin() as db:
            publish_one(db, RejectingChannel())
    with database.begin() as db:
        assert db.get(m.IntakeWakeup, event_id).published_at is None


@pytest.mark.skipif(not os.getenv("RABBITMQ_TEST_URL"), reason="requires dedicated RabbitMQ")
def test_real_broker_replay_after_publish_and_consumer_ack_loss(database):
    url = os.environ["RABBITMQ_TEST_URL"]
    queue = "syncguard.test." + uuid4().hex

    class LostAck:
        def __init__(self, channel):
            self.channel = channel

        def basic_get(self, *args, **kwargs):
            return self.channel.basic_get(*args, **kwargs)

        def basic_ack(self, delivery_tag):
            raise ConnectionError("committed, ack deliberately omitted")

    with database.begin() as db:
        event_id = add_event(db, "duplicate-hints")

    try:
        with broker_channel(url, queue) as channel:
            # The broker confirms publication, but PostgreSQL loses the marker.
            with pytest.raises(RuntimeError, match="marker lost"):
                with database.begin() as db:
                    assert publish_one(db, channel, queue) == event_id
                    raise RuntimeError("marker lost")
            with database.begin() as db:
                assert db.get(m.IntakeWakeup, event_id).published_at is None
                assert publish_one(db, channel, queue) == event_id

            # Commit the business effect, then drop the AMQP channel without ack.
            with pytest.raises(ConnectionError, match="ack deliberately omitted"):
                receive_one(LostAck(channel), database, "baseline", queue=queue, run_batch=run_receipt)
            with database.begin() as db:
                assert db.get(m.IntakeReceipt, event_id) is not None

        with broker_channel(url, queue) as channel:
            observed = []

            class RecordRedelivery:
                def basic_get(self, *args, **kwargs):
                    result = channel.basic_get(*args, **kwargs)
                    observed.append(result[0].redelivered)
                    return result

                def basic_ack(self, delivery_tag):
                    return channel.basic_ack(delivery_tag)

            assert receive_one(RecordRedelivery(), database, "baseline",
                               queue=queue, run_batch=run_receipt) == []
            assert observed == [True]
            assert receive_one(channel, database, "baseline", queue=queue, run_batch=run_receipt) == []
            assert receive_one(channel, database, "baseline", queue=queue, run_batch=run_receipt) is None
            with database.begin() as db:
                assert db.scalar(select(func.count()).select_from(m.IntakeReceipt)) == 1
                assert db.get(m.IntakeDelivery, event_id).state == "processed"
    finally:
        with broker_channel(url, queue) as channel:
            channel.queue_delete(queue)

@pytest.mark.skipif(os.getenv("RUN_RABBITMQ_RESTART") != "1",
                    reason="requires the isolated Compose broker")
def test_confirmed_message_survives_restart_and_receipt_is_not_reapplied(database):
    import subprocess
    from pathlib import Path
    from urllib.parse import urlsplit

    import pika

    url = os.environ["RABBITMQ_TEST_URL"]
    port = int(os.getenv("SYNCGUARD_RABBITMQ_LAB_PORT", "55672"))
    assert (urlsplit(url).hostname, urlsplit(url).port) == ("127.0.0.1", port)
    root = Path(__file__).resolve().parents[2]
    project = os.getenv("SYNCGUARD_BROKER_PROJECT", "syncguard-middle-broker")
    if not project.startswith("syncguard-middle-broker"):
        raise ValueError("Expected dedicated test project")
    compose = ["docker", "compose", "-f", "compose.rabbitmq.lab.yaml", "-p", project]
    bound = subprocess.check_output([*compose, "port", "rabbitmq", "5672"], cwd=root, text=True, timeout=15)
    if bound.strip() != f"127.0.0.1:{port}":
        raise ValueError("Test broker binding differs from the target")
    queue = "syncguard.restart." + uuid4().hex
    with database.begin() as db:
        event_id = add_event(db, "restart")
    with broker_channel(url, queue) as channel, database.begin() as db:
        assert publish_one(db, channel, queue) == event_id

    subprocess.run([*compose, "stop", "rabbitmq"], cwd=root, check=True, timeout=30)
    try:
        with pytest.raises(pika.exceptions.AMQPConnectionError), broker_channel(url, queue):
            pytest.fail("the isolated broker should be offline")
        # Same PostgreSQL handler the CLI dispatches to when RabbitMQ is offline.
        with database.begin() as db:
            assert run_receipt(db, m.utcnow(), "baseline") == [(event_id, "processed")]
    finally:
        subprocess.run([*compose, "up", "-d", "--wait", "rabbitmq"], cwd=root, check=True, timeout=65)

    with broker_channel(url, queue) as channel:
        try:
            assert channel.queue_declare(queue=queue, passive=True).method.message_count == 1
            assert receive_one(channel, database, "baseline", queue=queue, run_batch=run_receipt) == []
            assert receive_one(channel, database, "baseline", queue=queue, run_batch=run_receipt) is None
            with database.begin() as db:
                assert db.scalar(select(func.count()).select_from(m.IntakeReceipt)) == 1
        finally:
            channel.queue_delete(queue)
