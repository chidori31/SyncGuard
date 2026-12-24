from fastapi import Request
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core import settings


class Base(DeclarativeBase):
    pass


def build_engine(config, **options):
    return create_engine(
        config.database_url.get_secret_value(),
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=config.db_pool_size,
        max_overflow=config.db_max_overflow,
        pool_timeout=config.db_pool_timeout,
        **options,
    )


def build_async_engine(config):
    # Keep URI options (including search_path and TLS) for asyncpg's own DSN parser.
    url = make_url(config.database_url.get_secret_value())
    raw_timeout = url.query.get("connect_timeout", "5")
    if not isinstance(raw_timeout, str):
        raise ValueError("connect_timeout must occur once")
    timeout = float(raw_timeout)
    dsn = url.difference_update_query(["connect_timeout"]).set(drivername="postgresql")
    return create_async_engine(
        "postgresql+asyncpg://",
        hide_parameters=True,
        pool_pre_ping=True,
        connect_args={"dsn": dsn.render_as_string(hide_password=False), "timeout": timeout},
        pool_size=config.db_async_pool_size,
        max_overflow=0,
        pool_timeout=config.db_pool_timeout,
    )


async def get_async_session(request: Request):
    try:
        async with AsyncSession(request.app.state.intake_engine, expire_on_commit=False) as session:
            yield session
    except OSError as exc:
        # asyncpg can surface a TCP refusal before the dialect creates a connection.
        raise OperationalError(None, None, exc) from exc
    except DBAPIError as exc:
        if not exc.connection_invalidated:
            raise
        raise OperationalError(None, None, exc.orig if exc.orig is not None else exc) from exc


engine = build_engine(settings())
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def get_session():
    with SessionLocal() as session:
        yield session
