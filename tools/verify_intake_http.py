import os
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Event, Thread
from uuid import uuid4

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


@contextmanager
def failed_crm(mode):
    seen, stop = Event(), Event()

    class Handler(BaseRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            if self.request.recv(8192):
                seen.set()
                if mode == "timeout":
                    stop.wait(60)

    with ThreadingTCPServer(("127.0.0.1", 0), Handler, bind_and_activate=False) as server:
        server.server_bind()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        if mode == "refused":
            yield url
            return
        if mode not in {"disconnect", "timeout"}:
            raise ValueError("Unknown fault")
        server.server_activate()
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield url
            assert seen.is_set(), "CRM request missing"
        finally:
            stop.set()
            server.shutdown()
            thread.join()


def main():
    root = make_url(os.environ["TEST_DATABASE_URL"])
    backend = Path(__file__).resolve().parents[1] / "backend"
    restart_database = os.getenv("SYNCGUARD_SMOKE_DB_RESTART") == "1"
    run_relay = os.getenv("SYNCGUARD_SMOKE_RELAY") == "1"
    if restart_database and (root.host, root.port, root.database) != ("127.0.0.1", 55432, "syncguard"):
        raise ValueError("Database restart smoke requires the dedicated local Compose instance")
    if run_relay and not os.getenv("RABBITMQ_URL"):
        raise ValueError("Relay smoke requires RABBITMQ_URL")
    schema = "smoke_syncguard_" + uuid4().hex
    db = create_engine(root, hide_parameters=True)
    with db.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    env = dict(
        os.environ,
        DATABASE_URL=root.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
            hide_password=False
        ),
    )
    try:
        with ExitStack() as stack, httpx.Client(timeout=5, trust_env=False) as http:
            relay = None

            def terminate(proc):
                proc.terminate()
                proc.wait(timeout=10)

            def serve(module):
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                proc = subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", module, "--port", str(port), "--no-access-log"],
                    env=env,
                    cwd=backend,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

                stack.callback(terminate, proc)
                url = f"http://127.0.0.1:{port}"
                for _ in range(50):
                    if proc.poll() is not None:
                        raise RuntimeError(f"{module} exited")
                    try:
                        if http.get(url + "/health").status_code == 200:
                            return url
                    except httpx.TransportError:
                        pass
                    time.sleep(0.15)
                raise RuntimeError("Readiness timeout")

            def worker(scenario):
                if relay is not None:
                    for _ in range(50):
                        if relay.poll() is not None:
                            raise RuntimeError("The outbox relay exited")
                        with db.connect() as conn:
                            pending = conn.scalar(
                                text(
                                    f'SELECT EXISTS (SELECT 1 FROM "{schema}".intake_wakeups WHERE published_at IS NULL)'
                                )
                            )
                        if not pending:
                            break
                        time.sleep(0.15)
                    else:
                        raise RuntimeError("The relay did not publish the wake-ups")
                    subprocess.run(
                        [sys.executable, "-m", "app.broker_worker", "work", "--scenario", scenario],
                        env=env,
                        cwd=backend,
                        check=True,
                    )
                    return
                if env.get("RABBITMQ_URL"):
                    for command in (["publish"], ["work", "--scenario", scenario]):
                        subprocess.run(
                            [sys.executable, "-m", "app.broker_worker", *command], env=env, cwd=backend, check=True
                        )
                    return
                subprocess.run(
                    [sys.executable, "-m", "app.intake_worker", "--reconcile-demo", scenario],
                    env=env,
                    cwd=backend,
                    check=True,
                )

            env["SIMULATOR_URL"] = serve("app.simulator:app")
            api = serve("app.main:app")
            assert http.get(api + "/ready").status_code == 503
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, cwd=backend, check=True)
            if run_relay:
                relay = subprocess.Popen([sys.executable, "-m", "app.broker_worker", "relay"], env=env, cwd=backend)
                stack.callback(terminate, relay)
            assert http.get(api + "/ready").status_code == 200
            setup = http.post(api + "/api/demo/run", json={"scenario": "healthy", "transport": "http"})
            setup.raise_for_status()
            path = api + f"/api/v1/integrations/{setup.json()['integration_id']}/events"
            data = {
                "event_key": "smoke-v1",
                "entity_id": "5821",
                "occurred_at": "2026-01-01T10:00:00Z",
                "amount": "184000",
                "currency": "RUB",
            }
            if vus := os.getenv("SYNCGUARD_LOAD_VUS"):
                from load_intake import measure

                if root.host != "127.0.0.1" or root.port != 55432:
                    raise ValueError("Use local test database")
                return measure(path, db, schema, backend, env, int(vus))
            first = http.post(path, json=data)
            replay = http.post(path, json=data)
            assert first.status_code == 201 and replay.status_code == 200
            assert first.json()["event_id"] == replay.json()["event_id"]
            assert first.headers["X-Request-ID"] != replay.headers["X-Request-ID"]
            if restart_database:
                compose = ["docker", "compose", "-p", "syncguard-middle"]
                try:
                    subprocess.run([*compose, "stop", "postgres"], cwd=backend.parent, check=True, timeout=30)
                    assert http.get(api + "/ready").status_code == 503
                    assert http.get(path).status_code == 503
                finally:
                    subprocess.run(
                        [*compose, "up", "-d", "--wait", "postgres"], cwd=backend.parent, check=True, timeout=60
                    )
                db.dispose()
                assert http.get(api + "/ready").status_code == 200
                after_restart = http.post(path, json=data)
                assert after_restart.status_code == 200
                assert after_restart.json()["event_id"] == first.json()["event_id"]
                print("PostgreSQL restart OK: readiness 503 -> 200 and committed event preserved")
            outage_started = time.perf_counter()
            fault = os.getenv("SYNCGUARD_NETWORK_FAULT")
            if fault:
                original = env["SIMULATOR_URL"]
                with failed_crm(fault) as url:
                    env["SIMULATOR_URL"] = url
                    worker("baseline")
                env["SIMULATOR_URL"] = original
                print(f"{fault} worker duration {time.perf_counter() - outage_started:.3f}s")
            else:
                worker("outage")
            assert [x["state"] for x in http.get(path).json()["items"]] == ["pending"]
            assert http.get(api + "/api/incidents", params={"status": "OPEN"}).json() == []
            retry_started = time.perf_counter()
            time.sleep(2.1)
            worker("baseline")
            assert [x["state"] for x in http.get(path).json()["items"]] == ["processed"]
            incident = next(
                row for row in http.get(api + "/api/incidents").json() if row["source_external_id"] == "5821"
            )
            assert incident["status"] == "OPEN"
            recovered = time.perf_counter()
            print(
                f"CRM outage start to OPEN: {recovered - outage_started:.3f}s, "
                f"pending to OPEN including backoff: {recovered - retry_started:.3f}s"
            )
            assert http.post(path, json=data | {"event_key": "smoke-recovery"}).status_code == 201
            worker("healthy")
            assert http.get(api + f"/api/incidents/{incident['id']}").json()["status"] == "RESOLVED"
            queue = "RabbitMQ with PostgreSQL" if env.get("RABBITMQ_URL") else "PostgreSQL"
            print(f"Real HTTP via {queue}: readiness 503 then 200; event 201/replay 200; incident OPEN then RESOLVED")
    finally:
        with db.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        db.dispose()


if __name__ == "__main__":
    main()
