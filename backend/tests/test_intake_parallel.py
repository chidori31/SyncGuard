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

def test_simulator_http_reads_hold_demo_lock_and_delivery_row(database):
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
    assert all(item == (False, None) for item in observed)
