from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core import settings


class Base(DeclarativeBase):
    pass


def build_engine(config, **options):
    return create_engine(
        config.database_url.get_secret_value(), pool_pre_ping=True, hide_parameters=True,
        pool_size=config.db_pool_size, max_overflow=config.db_max_overflow,
        pool_timeout=config.db_pool_timeout, **options,
    )


engine = build_engine(settings())
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def get_session():
    with SessionLocal() as session:
        yield session
