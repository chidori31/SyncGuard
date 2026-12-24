import json
import subprocess
import sys
import time
from pathlib import Path

import psutil
from sqlalchemy import text


def measure(path, db, schema, backend, env, vus):
    script = Path(__file__).with_name("intake.js")
    url = path.replace("127.0.0.1", "host.docker.internal")
    psutil.cpu_percent()
    proc = subprocess.Popen(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{script}:/test.js:ro",
            "-e",
            f"URL={url}",
            "grafana/k6:latest",
            "run",
            "-q",
            "--vus",
            str(vus),
            "--iterations",
            "200",
            "/test.js",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )

    def sample():
        cpu = psutil.cpu_percent(0.25)
        with db.connect() as conn:
            sessions, pending = conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                    "AND pid <> pg_backend_pid()), "
                    f"(SELECT count(*) FROM \"{schema}\".intake_deliveries WHERE state='pending')"
                )
            ).one()
        return [cpu, psutil.virtual_memory().used, sessions, pending]

    samples = []
    while proc.poll() is None:
        samples.append(sample())
    metrics = json.loads(proc.communicate()[0])
    print(json.dumps(metrics), flush=True)
    if proc.returncode:
        raise RuntimeError("k6 checks failed")
    samples.append(sample())
    assert samples[-1][-1] == 200
    start = time.perf_counter()
    code = """
from app.db import SessionLocal
from app.intake_reconciliation import process_reconciliation_batch
from app.models import utcnow
while True:
    with SessionLocal.begin() as db:
        if not process_reconciliation_batch(db, utcnow(), 'healthy'):
            break
"""
    drain_samples = []
    with subprocess.Popen([sys.executable, "-c", code], env=env, cwd=backend) as worker:
        try:
            while worker.poll() is None:
                if time.perf_counter() - start > 180:
                    raise TimeoutError("drain timeout")
                drain_samples.append(sample())
            if worker.returncode:
                raise RuntimeError("worker failed")
        finally:
            if worker.poll() is None:
                worker.terminate()
    drain = time.perf_counter() - start
    with db.connect() as conn:
        counts = dict(
            conn.execute(text(f'SELECT state,count(*) FROM "{schema}".intake_deliveries GROUP BY state')).all()
        )
    assert counts == {"processed": 200}, counts
    print(json.dumps(dict(vus=vus, drain_s=drain, eps=200 / drain, counts=counts, intake=samples, drain=drain_samples)))
