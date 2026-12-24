"""Contention lab. Hold an idle transaction for 100 ms without touching any tables."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import perf_counter, sleep

from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout


def measure(size):
    from app.core import Settings
    from app.db import build_engine

    pool = build_engine(
        Settings(
            database_url=os.environ["TEST_DATABASE_URL"], db_pool_size=size, db_max_overflow=0, db_pool_timeout=0.25
        )
    )
    barrier = Barrier(12, timeout=10)

    def request(_):
        barrier.wait()
        start = perf_counter()
        try:
            with pool.begin() as conn:
                wait = perf_counter() - start
                conn.execute(text("SELECT 1"))
                sleep(0.1)
                return wait
        except PoolTimeout:
            return None

    try:
        from contextlib import ExitStack

        with ExitStack() as stack:
            for _ in range(size):
                stack.enter_context(pool.connect())
        with ThreadPoolExecutor(12) as executor:
            results = list(executor.map(request, range(12)))
        waits = [value for value in results if value is not None]
        with pool.connect() as conn:
            assert conn.scalar(text("SELECT 1")) == 1
        assert pool.pool.checkedout() == 0
        return {
            "size": size,
            "completed": len(waits),
            "timeouts": results.count(None),
            "max_success_wait_ms": round(max(waits) * 1000, 2),
            "recovered": True,
        }
    finally:
        pool.dispose()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    print(json.dumps([measure(size) for size in (2, 4, 6) for _ in range(3)]))
