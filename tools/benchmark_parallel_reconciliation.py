"""Run a closed-queue benchmark with real PostgreSQL and delayed loopback HTTP."""

import argparse
import json
import logging
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Lock, Thread
from time import perf_counter, sleep
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker


@contextmanager
def delayed_simulator(app, delay, stats):
    with TestClient(app) as client:
        lock = Lock()
        active = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def forward(self):
                nonlocal active
                with lock:
                    active += 1
                    stats["requests"] += 1
                    stats["peak_inflight"] = max(stats["peak_inflight"], active)
                try:
                    sleep(delay)
                    body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                    response = client.request(
                        self.command,
                        "http://" + self.headers["Host"] + self.path,
                        content=body,
                        headers=dict(self.headers),
                    )
                    self.send_response(response.status_code)
                    self.send_header("Content-Type", response.headers["Content-Type"])
                    self.send_header("Content-Length", str(len(response.content)))
                    self.end_headers()
                    self.wfile.write(response.content)
                finally:
                    with lock:
                        active -= 1

            do_GET = do_POST = forward

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                server.shutdown()
                thread.join()


def run(args):
    sys.path.insert(0, str(args.backend.resolve()))
    from unittest.mock import patch

    from app import intake_reconciliation, services

    # PostgreSQL advisory keys are database-wide even with an isolated search_path.
    # All threads in this standalone benchmark must share the same two keys.
    key = -(uuid4().int % (2**62) + 1)
    with (
        patch.object(services, "LOCK_ID", key),
        patch.object(intake_reconciliation, "DEMO_CAPTURE_LOCK_ID", key - 1, create=True),
    ):
        return run_isolated(args)


def run_isolated(args):
    from app import intake_reconciliation, models
    from app.db import Base
    from app.intake import DeferredProcessing, accept_event, process_one
    from app.services import seed
    from app.simulator import app

    logging.getLogger("syncguard").setLevel(logging.WARNING)
    url = os.environ["TEST_DATABASE_URL"]
    schema = "bench_syncguard_" + uuid4().hex
    admin = create_engine(url, hide_parameters=True)
    stats = {"requests": 0, "peak_inflight": 0}
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        version = conn.scalar(text("SHOW server_version"))
    engine = create_engine(
        url, hide_parameters=True, pool_size=args.workers + 1, connect_args={"options": f"-csearch_path={schema}"}
    )
    sessions = sessionmaker(engine)
    try:
        Base.metadata.create_all(engine)
        with delayed_simulator(app, args.delay_ms / 1000, stats) as simulator:
            handler = intake_reconciliation.reconcile_intake("baseline", simulator_url=simulator)
            batch = getattr(intake_reconciliation, "process_reconciliation_batch", None)
            with sessions.begin() as db:
                integration, _ = seed(db)
                integration_id = integration.id
                accept_event(db, integration_id, "warmup", {"entity_id": "5821"})
            with sessions.begin() as db:
                if batch is not None:
                    assert batch(db, models.utcnow(), "baseline", simulator_url=simulator)[0][1] == "processed"
                else:
                    assert process_one(db, models.utcnow(), apply=handler)[1] == "processed"
            stats.update(requests=0, peak_inflight=0)
            if args.stream:
                from stream_recovery import measure

                return measure(args, sessions, integration_id, simulator, stats)

            with sessions.begin() as db:
                for index in range(args.events):
                    deal_id = ("5821", "5822", "5823")[index % 3]
                    accept_event(db, integration_id, f"bench-{index}", {"entity_id": deal_id})

            lock = Lock()
            recovery = {}
            if args.recover:
                # One failure per delivery. Freeze the claim cutoff so the
                # failure phase cannot consume a second attempt.
                cutoff = models.utcnow()
                failed = set()
                deferred = 0
                outage_start = perf_counter()
                while len(failed) < args.events:
                    with sessions.begin() as db:
                        rows = batch(db, cutoff, "outage", simulator_url=simulator)
                        assert rows and all(
                            state == "pending" and reason in {"retry", "circuit_open"} for _, state, reason in rows
                        )
                        deferred += sum(reason == "circuit_open" for _, _, reason in rows)
                        assert failed.isdisjoint(row[0] for row in rows)
                        failed.update(row[0] for row in rows)
                with sessions.begin() as db:
                    assert db.scalar(select(func.count()).select_from(models.IntakeReceipt)) == 1
                recovery = {
                    "outage_seconds": perf_counter() - outage_start,
                    "outage_requests": stats["requests"],
                    "retried_events": len(failed) - deferred,
                    "circuit_deferred": deferred,
                }
                stats.update(requests=0, peak_inflight=0)
            start_gate = Barrier(args.workers + 1, timeout=30)
            completed = {}
            stale_ids = set()
            attempts = stale = 0
            started = None
            deadline = None

            def apply(db, event_id, observed):
                nonlocal attempts, stale
                with lock:
                    attempts += 1
                try:
                    handler(db, event_id, observed)
                except DeferredProcessing as error:
                    if type(error.__context__).__name__ != "SnapshotSuperseded":
                        raise RuntimeError("Unexpected deferral in the fixed baseline scenario") from error
                    with lock:
                        stale += 1
                        stale_ids.add(event_id)
                    raise

            gated = 0

            def count_batch(results):
                nonlocal attempts, stale, gated
                for event_id, _, reason in results:
                    if reason == "circuit_open" and args.recover:
                        gated += 1
                        continue
                    attempts += 1
                    if reason == "stale":
                        stale += 1
                        stale_ids.add(event_id)

            def worker():
                start_gate.wait()
                while perf_counter() < deadline:
                    with lock:
                        if len(completed) == args.events:
                            return
                    with sessions.begin() as db:
                        if batch is not None:
                            results = batch(db, models.utcnow(), "baseline", simulator_url=simulator)
                        else:
                            result = process_one(db, models.utcnow(), apply=apply)
                            results = [(*result, None)] if result else []
                    if not results:
                        sleep(0.025)
                    with lock:
                        if batch is not None:
                            count_batch(results)
                        for event_id, state, _ in results:
                            if state == "processed":
                                if event_id in completed:
                                    raise RuntimeError("Duplicate completion")
                                completed[event_id] = perf_counter()
                            elif state != "pending":
                                raise RuntimeError(f"Unexpected delivery state: {state}")
                raise TimeoutError("Queue failed to drain")

            with ThreadPoolExecutor(args.workers) as pool:
                futures = [pool.submit(worker) for _ in range(args.workers)]
                started = perf_counter()
                deadline = started + args.timeout
                start_gate.wait()
                for future in futures:
                    future.result()
            drain = max(completed.values()) - started
            if attempts != args.events + stale:
                raise RuntimeError("Unexpected retry in the healthy simulator benchmark")
            with sessions.begin() as db:
                assert db.scalar(select(func.count()).select_from(models.IntakeReceipt)) == args.events + 1
                assert not db.scalar(
                    select(func.count())
                    .select_from(models.IntakeDelivery)
                    .where(models.IntakeDelivery.state != "processed")
                )
            return {
                "revision": subprocess.check_output(
                    ["git", "-C", str(args.backend), "rev-parse", "HEAD"], text=True
                ).strip(),
                "delivery_mode": "batch" if batch is not None else "single",
                "integration_count": 1,
                "entity_ids": ["5821", "5822", "5823"],
                "postgres": version,
                "workers": args.workers,
                "events": args.events,
                "delay_ms_per_http_request": args.delay_ms,
                "warmup_events": 1,
                "drain_seconds": drain,
                "events_per_second": args.events / drain,
                "handler_attempts": attempts,
                "stale_attempts": stale,
                "recovery_circuit_deferrals": gated,
                "stale_attempt_share": stale / attempts,
                "events_with_stale_snapshot": len(stale_ids),
                "event_stale_share": len(stale_ids) / args.events,
                "completion_seconds": sorted(stamp - started for stamp in completed.values()),
                **stats,
                **recovery,
            }
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", type=Path, required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--events", type=int, default=24)
    parser.add_argument("--delay-ms", type=float, default=100)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--stream", action="store_true", help="Deliver 5 events/s during an outage")
    parser.add_argument("--outage-seconds", type=int, default=18)
    parser.add_argument("--recover", action="store_true", help="Fail one CRM snapshot per batch before drain")
    args = parser.parse_args()
    if args.stream and not 0 <= args.outage_seconds < args.timeout:
        parser.error("Outage must be nonnegative and shorter than timeout")
    if args.stream and (args.recover or args.events < 100 or args.timeout < args.events / 5 + 15):
        parser.error("--stream requires >=100 events, sufficient timeout and no --recover")
    if args.workers < 1 or args.events < 1 or args.delay_ms < 0:
        parser.error("Use positive workers and events, and non-negative delay")
    print(json.dumps(run(args)))
