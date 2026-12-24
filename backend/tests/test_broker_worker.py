import json
import sys
from contextlib import nullcontext
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from app import broker_worker as worker
from app import models
from app.intake import accept_event, process_one
from app.intake_broker import receive_one
from app.services import seed
from app.simulator import app as simulator
from fastapi.testclient import TestClient
from pika.exceptions import AMQPConnectionError
from sqlalchemy.exc import OperationalError


def test_relay_backoff_is_bounded_and_resets_after_commit(monkeypatch):
    channel = Mock()
    channel.connection.sleep.side_effect = AMQPConnectionError()
    sessions = Mock()
    sessions.begin.side_effect = lambda: nullcontext(object())
    events = Mock()
    sleep = Mock()
    monkeypatch.setattr(worker, "SessionLocal", sessions)
    monkeypatch.setattr(worker, "broker_channel", lambda url: nullcontext(channel))
    monkeypatch.setattr(worker, "event", events)
    monkeypatch.setattr(worker, "sleep", sleep)
    publish = Mock(
        side_effect=[
            OperationalError("private query", {}, Exception("private host")),
            *[AMQPConnectionError("private address") for _ in range(6)],
            "confirmed",
            None,
            KeyboardInterrupt(),
        ]
    )
    monkeypatch.setattr(worker, "publish_one", publish)
    monkeypatch.setenv("RABBITMQ_URL", "private-address")
    monkeypatch.setattr(sys, "argv", ["worker", "relay"])
    worker.main()
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2, 4, 8, 16, 30, 30, 1]
    assert events.call_args_list[0].kwargs["dependency"] == "postgresql"
    assert all(call.kwargs["dependency"] == "rabbitmq" for call in events.call_args_list[1:])
    assert "private" not in repr(events.call_args_list)
    channel.connection.process_data_events.assert_called_once_with()
    channel.connection.sleep.assert_called_once_with(1)


def test_absent_broker_configuration_never_attempts_connection(monkeypatch):
    connection = Mock()
    monkeypatch.setattr(worker, "broker_channel", connection)
    monkeypatch.delenv("RABBITMQ_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["worker", "work"])
    with pytest.raises(SystemExit) as exc:
        worker.main()
    assert exc.value.code == 2
    connection.assert_not_called()


def test_outage_preserves_wakeup_but_worker_drains_committed_event(database, monkeypatch):
    with database.begin() as db:
        integration, _ = seed(db)
        event_id, _ = accept_event(db, integration.id, "worker-offline", {"entity_id": "5821"})
    monkeypatch.setattr(worker, "SessionLocal", database)
    monkeypatch.setattr(worker, "broker_channel", Mock(side_effect=AMQPConnectionError()))
    monkeypatch.setenv("RABBITMQ_URL", "unavailable")
    monkeypatch.setattr(sys, "argv", ["worker", "publish"])
    with pytest.raises(SystemExit) as exc:
        worker.main()
    assert exc.value.code == 1
    with database.begin() as db:
        assert db.get(models.IntakeWakeup, event_id).published_at is None
        assert db.get(models.IntakeDelivery, event_id).state == "pending"
    monkeypatch.setattr(sys, "argv", ["worker", "work"])
    with TestClient(simulator) as service:

        def dispatch(request):
            return service.request(request.method, str(request.url), content=request.content, headers=request.headers)

        monkeypatch.setattr(
            worker,
            "process_reconciliation_batch",
            partial(
                worker.process_reconciliation_batch,
                simulator_url="http://testserver",
                http_transport=httpx.MockTransport(dispatch),
            ),
        )
        worker.main()
    with database.begin() as db:
        assert db.get(models.IntakeDelivery, event_id).state == "processed"


def test_consumer_requeues_only_after_rollback(database):
    with database.begin() as db:
        integration, _ = seed(db)
        event_id, _ = accept_event(db, integration.id, "retry", {"entity_id": "5821"})
    channel = Mock(is_open=True)
    channel.basic_get.return_value = (
        SimpleNamespace(delivery_tag=7),
        SimpleNamespace(message_id=event_id),
        json.dumps({"event_id": event_id}).encode(),
    )

    def fail_after_receipt(db, now, scenario):
        assert process_one(db, now)
        db.flush()
        raise RuntimeError("before commit")

    with pytest.raises(RuntimeError, match="before commit"):
        receive_one(channel, database, "baseline", run_batch=fail_after_receipt)
    channel.basic_nack.assert_called_once_with(7, requeue=True)
    channel.basic_ack.assert_not_called()
    with database.begin() as db:
        assert db.get(models.IntakeDelivery, event_id).state == "pending"
    assert receive_one(channel, database, "baseline", run_batch=lambda db, now, _: [process_one(db, now)])
    channel.basic_ack.assert_called_once_with(7)


@pytest.mark.parametrize("body", [b"{}", b"[" * 129, b"not-json", b'{"event_id":null}'])
def test_invalid_wakeup_never_opens_database(body):
    channel, sessions = Mock(), Mock()
    channel.basic_get.return_value = (SimpleNamespace(delivery_tag=9), SimpleNamespace(message_id=str(uuid4())), body)
    assert receive_one(channel, sessions, "baseline") == []
    channel.basic_reject.assert_called_once_with(9, requeue=False)
    sessions.begin.assert_not_called()
