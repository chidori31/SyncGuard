"""Compare reversed blocking locks with the queue's nonblocking claims."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from app import models as m
from app.intake import accept_event, claim_ready
from app.services import seed
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError


@pytest.mark.parametrize("nonblocking", [False, True])
def test_reversed_lock_control_and_real_claims(database, nonblocking):
    with database.begin() as db:
        integration, _ = seed(db)
        ids = [accept_event(db, integration.id, key, {})[0] for key in ("first", "second")]
    barrier = Barrier(2, timeout=8)
    now = m.utcnow()

    def worker(index):
        try:
            with database.begin() as db:
                db.execute(text("SET LOCAL statement_timeout = '6s'"))
                first = db.get(m.IntakeDelivery, ids[index], with_for_update=True)
                first.attempts += 1
                db.flush()
                barrier.wait()
                if nonblocking:
                    # The other transaction must stay open until both claims finish.
                    rows = claim_ready(db, now, limit=2)
                    assert [row.event_id for row in rows] == [first.event_id]
                    barrier.wait()
                else:
                    db.get(m.IntakeDelivery, ids[1 - index], with_for_update=True)
            return "commit"
        except OperationalError as error:
            if getattr(error.orig, "sqlstate", None) != "40P01":
                raise
            return "deadlock"

    with ThreadPoolExecutor(2) as pool:
        results = sorted(pool.map(worker, [0, 1]))
    assert results == (["commit", "commit"] if nonblocking else ["commit", "deadlock"])
    with database.begin() as db:
        attempts = sorted(db.scalars(select(m.IntakeDelivery.attempts)))
        assert attempts == ([1, 1] if nonblocking else [0, 1])
        assert len(claim_ready(db, now, limit=2)) == 2
