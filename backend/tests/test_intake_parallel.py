from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from time import monotonic

from app import models as m
from app.intake import accept_event, process_one, record_receipt
from app.services import LOCK_ID, lock_demo, seed
from sqlalchemy import select, text


def prepare(database, count):
    with database.begin() as db:
        integration, _ = seed(db)
        return {
            accept_event(db, integration.id, f"parallel-{index}", {"entity_id": "5821"})[0]
            for index in range(count)
        }


def test_parallel_workers_skip_locked_deliveries_without_duplicates(database):
    expected = prepare(database, 16)
    first_claims = Barrier(4, timeout=10)

    def consume():
        handled = []

        def hold_first_claim(db, event_id, now):
            first_claims.wait()
            record_receipt(db, event_id, now)

        with database.begin() as db:
            handled.append(process_one(db, m.utcnow(), apply=hold_first_claim)[0])
        while True:
            with database.begin() as db:
                result = process_one(db, m.utcnow())
            if not result:
                return handled
            handled.append(result[0])

    with ThreadPoolExecutor(max_workers=4) as pool:
        identities = [event for batch in pool.map(lambda _: consume(), range(4)) for event in batch]
    assert set(identities) == expected
    assert len(identities) == len(expected)
    with database.begin() as db:
        assert set(db.scalars(select(m.IntakeReceipt.event_id))) == expected


def test_reconciliation_advisory_lock_serializes_queue_workers(database):
    expected = prepare(database, 2)
    locked = Event()
    waiting = Event()
    release = Event()
    backend = {}

    def first():
        def apply(db, event_id, now):
            lock_demo(db)
            locked.set()
            assert release.wait(timeout=8)
            record_receipt(db, event_id, now)

        with database.begin() as db:
            return process_one(db, m.utcnow(), apply=apply)

    def second():
        def apply(db, event_id, now):
            backend["pid"] = db.scalar(text("select pg_backend_pid()"))
            waiting.set()
            lock_demo(db)
            record_receipt(db, event_id, now)

        with database.begin() as db:
            return process_one(db, m.utcnow(), apply=apply)

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(first)
        try:
            assert locked.wait(timeout=5)
            two = pool.submit(second)
            assert waiting.wait(timeout=5)
            with database.begin() as observer:
                assert not observer.scalar(text("select pg_try_advisory_xact_lock(:key)"), {"key": LOCK_ID})
                deadline = monotonic() + 2
                while monotonic() < deadline:
                    if observer.scalar(text("select cardinality(pg_blocking_pids(:pid))"),
                                       {"pid": backend["pid"]}):
                        break
                else:
                    raise AssertionError("PostgreSQL did not report the second worker as blocked")
            assert not two.done()
        finally:
            release.set()
        result = {one.result(timeout=5)[0], two.result(timeout=5)[0]}
    assert result == expected

def test_simulator_http_reads_release_demo_lock_but_keep_delivery_row(database):
    import httpx
    from app.intake_reconciliation import reconcile_intake
    from app.simulator import app
    from fastapi.testclient import TestClient

    with database.begin() as db:
        integration, _ = seed(db)
        event_id, _ = accept_event(db, integration.id, "network-lock", {"entity_id": "5821"})
    observed = []

    with TestClient(app) as service:
        def dispatch(request):
            with database.begin() as observer:
                advisory_free = observer.scalar(
                    text("select pg_try_advisory_xact_lock(:key)"), {"key": LOCK_ID}
                )
                another_claim = process_one(observer, m.utcnow())
            observed.append((advisory_free, another_claim))
            return service.request(request.method, str(request.url), content=request.content,
                                   headers=request.headers)

        job = reconcile_intake("baseline", simulator_url="http://testserver",
                               http_transport=httpx.MockTransport(dispatch))
        with database.begin() as db:
            assert process_one(db, m.utcnow(), apply=job) == (event_id, "processed")
    assert len(observed) >= 2
    assert all(item == (True, None) for item in observed)

def test_concurrent_newer_snapshot_prevents_stale_incident(database):
    from datetime import timedelta

    import httpx
    from app.intake_reconciliation import reconcile_intake
    from app.simulator import app
    from fastapi.testclient import TestClient

    event_id, = prepare(database, 1)
    now = m.utcnow()
    completed_newer = False

    with TestClient(app) as service:
        def dispatch(request):
            nonlocal completed_newer
            if request.url.path.startswith("/one-c/") and not completed_newer:
                from app.services import run_demo

                with database() as other_worker:
                    result = run_demo(other_worker, scenario="healthy", now=now + timedelta(seconds=1))
                assert result["status"] == "HEALTHY"
                completed_newer = True
            return service.request(request.method, str(request.url), content=request.content,
                                   headers=request.headers)

        job = reconcile_intake("baseline", simulator_url="http://testserver",
                               http_transport=httpx.MockTransport(dispatch))
        with database.begin() as db:
            assert process_one(db, now, apply=job) == (event_id, "pending")
            assert db.get(m.IntakeDelivery, event_id).attempts == 0
            assert db.get(m.IntakeReceipt, event_id) is None
            assert db.scalars(select(m.Incident)).all() == []
            runs = db.scalars(select(m.CheckRun)).all()
            assert [run.scenario for run in runs] == ["healthy"]
    assert completed_newer

def test_batch_shares_http_snapshot_and_excludes_late_arrivals(database):
    import httpx
    from app.intake_reconciliation import process_reconciliation_batch
    from app.simulator import app
    from fastapi.testclient import TestClient

    expected = prepare(database, 4)
    calls = []
    late = None

    with TestClient(app) as service:
        def dispatch(request):
            nonlocal late
            calls.append(request.url.path)
            if late is None:
                with database.begin() as other:
                    assert process_reconciliation_batch(other, m.utcnow(), "baseline") == []
                    late, _ = accept_event(other, integration_id,
                                           "arrived-during-read", {"entity_id": "5821"})
            return service.request(request.method, str(request.url), content=request.content,
                                   headers=request.headers)

        with database.begin() as db:
            integration_id = seed(db)[0].id
            results = process_reconciliation_batch(
                db, m.utcnow(), "baseline", simulator_url="http://testserver",
                http_transport=httpx.MockTransport(dispatch),
            )
        assert {event_id for event_id, state, reason in results
                if state == "processed" and reason is None} == expected
        assert calls.count("/bitrix/rest/crm.item.list") == 2
        assert calls.count("/one-c/odata/Document_CustomerOrder") == 1
        with database.begin() as db:
            assert db.get(m.IntakeDelivery, late).state == "pending"
            assert db.get(m.IntakeReceipt, late) is None
            assert set(db.scalars(select(m.IntakeReceipt.event_id))) == expected


def test_batch_rejects_all_rows_when_manual_reconciliation_supersedes_snapshot(database):
    import httpx
    from app.intake_reconciliation import process_reconciliation_batch
    from app.services import run_demo
    from app.simulator import app
    from fastapi.testclient import TestClient

    expected = prepare(database, 3)
    updated = False

    with TestClient(app) as service:
        def dispatch(request):
            nonlocal updated
            if not updated and request.url.path.startswith("/one-c/"):
                with database() as other:
                    assert run_demo(other, scenario="healthy")["status"] == "HEALTHY"
                updated = True
            return service.request(request.method, str(request.url), content=request.content,
                                   headers=request.headers)

        with database.begin() as db:
            results = process_reconciliation_batch(
                db, m.utcnow(), "baseline", simulator_url="http://testserver",
                http_transport=httpx.MockTransport(dispatch),
            )
            assert {event_id for event_id, state, reason in results
                    if state == "pending" and reason == "stale"} == expected
            assert db.scalars(select(m.IntakeReceipt)).all() == []
            assert db.scalars(select(m.Incident)).all() == []
            assert all(row.attempts == 0 for row in db.scalars(select(m.IntakeDelivery)))
    assert updated

def test_batch_failure_uses_one_connector_retry_budget_for_the_shared_read(database):
    import httpx
    from app.intake_reconciliation import process_reconciliation_batch

    expected = prepare(database, 4)
    attempts = []

    def unavailable(request):
        attempts.append(request.url.path)
        return httpx.Response(503, json={"error": "temporary"})

    with database.begin() as db:
        result = process_reconciliation_batch(
            db, m.utcnow(), "baseline", simulator_url="http://testserver",
            http_transport=httpx.MockTransport(unavailable),
        )
        assert {event_id for event_id, state, reason in result
                if state == "pending" and reason == "retry"} == expected
        assert all(row.attempts == 0 for row in db.scalars(select(m.IntakeDelivery)))
        assert db.scalars(select(m.IntakeReceipt)).all() == []
    assert attempts == ["/bitrix/rest/crm.item.list"] * 3
