"""Timed producer and bounded workers for the disposable reconciliation lab."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from time import perf_counter, sleep


def measure(args, sessions, integration_id, simulator, stats):
    from app import models as m
    from app.intake import accept_event, queue_health, replay_dead
    from app.intake_reconciliation import process_reconciliation_batch

    stop = Event()
    lock = Lock()
    outcomes = Counter()
    done, dead, accepted = set(), set(), set()
    started = perf_counter()
    probes = []
    restored = started + args.outage_seconds
    samples = []

    def sample():
        with sessions.begin() as db:
            samples.append(dict(elapsed_s=round(perf_counter() - started, 3),
                                **queue_health(db, integration_id, m.utcnow())))

    def worker():
        while not stop.is_set():
            moment = perf_counter()
            if moment - started > args.timeout:
                raise TimeoutError("Stream did not drain")
            outage = moment < restored
            with sessions.begin() as db:
                rows = process_reconciliation_batch(
                    db, m.utcnow(), "outage" if outage else "baseline", simulator_url=simulator
                )
            if not rows:
                sleep(0.025)
                continue
            with lock:
                if any(reason == "retry" for _, _, reason in rows):
                    probes.append(round(moment - started, 3))
                for identity, state, reason in rows:
                    outcomes[reason or state] += 1
                    if state == "dead":
                        dead.add(identity)
                    if state == "processed":
                        assert identity not in done
                        done.add(identity)

    with ThreadPoolExecutor(args.workers) as pool:
        futures = [pool.submit(worker) for _ in range(args.workers)]
        try:
            for i in range(args.events):
                sleep(max(0, started + i / 5 - perf_counter()))
                with sessions.begin() as db:
                    identity, created = accept_event(db, integration_id, f"stream-{i}", {"entity_id": "5821"})
                    assert created
                    accepted.add(identity)
                if i % 25 == 0:
                    sample()
            last = perf_counter()
            while True:
                for future in futures:
                    if future.done():
                        future.result()
                with lock:
                    if done | dead == accepted:
                        break
                if perf_counter() - started - samples[-1]["elapsed_s"] >= 5:
                    sample()
                sleep(0.05)
            drained = perf_counter()
        finally:
            stop.set()
        for future in futures:
            future.result()
    with sessions.begin() as db:
        assert db.query(m.IntakeReceipt).count() == len(done) + 1
        for identity in dead:
            assert replay_dead(db, identity, m.utcnow())
    if dead:
        with sessions.begin() as db:
            while process_reconciliation_batch(db, m.utcnow(), "baseline", simulator_url=simulator):
                pass
    with sessions.begin() as db:
        assert db.query(m.IntakeReceipt).count() == args.events + 1
        assert not db.query(m.IntakeDelivery).filter(m.IntakeDelivery.state != "processed").count()
    sample()
    return dict(
        queue_samples=samples,
        events=args.events,
        workers=args.workers,
        delay_ms=args.delay_ms,
        outage_s=args.outage_seconds,
        arrival_rate=5,
        producer_s=last - started,
        drain_after_last_s=drained - last,
        probes_s=probes,
        outcomes=dict(outcomes),
        manual_replays=len(dead),
        receipts=args.events,
        **stats,
    )
