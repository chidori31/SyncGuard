"""Run PostgreSQL and broker tests without reusing any developer services."""

import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    key = secrets.token_hex(24)
    project = "syncguard-middle-broker-" + secrets.token_hex(6)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(
        os.environ,
        POSTGRES_PASSWORD=key,
        SYNCGUARD_RABBITMQ_LAB_PASSWORD=key,
        SYNCGUARD_RABBITMQ_LAB_PORT=str(port),
        SYNCGUARD_BROKER_PROJECT=project,
        RUN_RABBITMQ_RESTART="1",
        RABBITMQ_TEST_URL=f"amqp://lab:{key}@127.0.0.1:{port}/%2F",
    )
    compose = ["docker", "compose", "-p", project, "-f", "compose.rabbitmq.lab.yaml"]

    def run(*cmd, capture=False, timeout=150):
        return subprocess.run(
            cmd, check=True, env=env, cwd=ROOT, timeout=timeout, text=True, stdout=subprocess.PIPE if capture else None
        ).stdout

    cid = run(
        "docker", "run", "-d", "-e", "POSTGRES_PASSWORD", "-p", "127.0.0.1::5432", "postgres:17-alpine", capture=True
    ).strip()
    try:
        run(*compose, "up", "-d", "--wait")
        for _ in range(45):
            try:
                run("docker", "exec", cid, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres")
                break
            except subprocess.CalledProcessError:
                time.sleep(1)
        else:
            raise TimeoutError("PostgreSQL")
        address = run("docker", "port", cid, "5432/tcp", capture=True).strip()
        if not address.startswith("127.0.0.1:"):
            raise RuntimeError("Unexpected database binding")
        env["TEST_DATABASE_URL"] = f"postgresql+psycopg://postgres:{key}@{address}/postgres"
        run(sys.executable, "-m", "pytest", "-q", "--tb=short", timeout=600)
    finally:
        try:
            run(*compose, "down", "-v")
        finally:
            run("docker", "rm", "-fv", cid)


if __name__ == "__main__":
    main()
