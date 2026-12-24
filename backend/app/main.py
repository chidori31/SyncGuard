from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.api import intake_v1, router
from app.core import event, settings
from app.db import build_async_engine, engine


@asynccontextmanager
async def lifespan(application):
    application.state.intake_engine = build_async_engine(settings())
    try:
        yield
    finally:
        await application.state.intake_engine.dispose()


app = FastAPI(title="SyncGuard", version="0.3.0", lifespan=lifespan)
app.include_router(router)
app.include_router(intake_v1)


@app.middleware("http")
async def correlate_request(request: Request, call_next):
    request_id = str(uuid4())
    request.state.request_id = request_id
    started = perf_counter()
    try:
        response = await call_next(request)
    except PoolTimeout:
        response = JSONResponse(
            status_code=503,
            content={"detail": "Database capacity temporarily exhausted"},
            headers={"Retry-After": "1"},
        )
    except OperationalError:
        response = JSONResponse(status_code=503, content={"detail": "Database temporarily unavailable"})
    response.headers["X-Request-ID"] = request_id
    event(
        "http_request",
        request_id=request_id,
        method=request.method,
        status=response.status_code,
        elapsed_ms=round((perf_counter() - started) * 1000, 3),
    )
    return response


@app.get("/health")
def health():
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok", "database": "ready"}
    except SQLAlchemyError:
        return JSONResponse(status_code=503, content={"status": "unavailable", "database": "unavailable"})


@app.get("/ready")
def readiness():
    try:
        with engine.connect() as connection:
            connection.execute(
                text("""
                SELECT i.id, i.intake_retry_after, i.intake_failures, d.event_id, r.run_id, e.accepted_at
                FROM integrations AS i, intake_deliveries AS d, intake_wakeups AS w, intake_events AS e,
                     (SELECT id AS run_id FROM check_runs) AS r
                LIMIT 0
            """)
            )
        return {"status": "ready"}
    except SQLAlchemyError:
        return JSONResponse(status_code=503, content={"status": "not_ready"})


@app.exception_handler(Exception)
async def api_error(request, exc):
    request_id = request.state.request_id
    event("api_error", method=request.method, request_id=request_id)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal service error"},
        headers={"X-Request-ID": request_id},
    )
