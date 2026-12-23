import json
import logging
from functools import lru_cache
from re import fullmatch
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ApiCredential(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    token: SecretStr
    user_id: UUID
    role: Literal["viewer", "operator"]

    @field_validator("token")
    @classmethod
    def validate_token(cls, token):
        if not fullmatch(r"[A-Za-z0-9_-]{32,256}", token.get_secret_value()):
            raise ValueError("Invalid API token format")
        return token


class Settings(BaseSettings):
    db_async_pool_size: int = Field(default=3, ge=1, le=100)
    intake_per_second: int = Field(default=0, ge=0)
    intake_max_pending: int = Field(default=0, ge=0)
    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_pool_timeout: float = Field(default=3, gt=0, le=60)
    database_url: SecretStr = SecretStr(
        "postgresql+psycopg://syncguard:syncguard_local_demo@127.0.0.1:55432/syncguard?connect_timeout=5"
    )
    model_config = SettingsConfigDict(env_file=None, extra="ignore", hide_input_in_errors=True)
    simulator_url: str = "http://127.0.0.1:8100"
    auth_mode: Literal["demo", "bearer"] = "demo"
    api_credentials: tuple[ApiCredential, ...] = ()

    @field_validator("api_credentials")
    @classmethod
    def distinct_tokens(cls, credentials):
        if len({item.token.get_secret_value() for item in credentials}) != len(credentials):
            raise ValueError("Duplicate API credentials")
        return credentials


@lru_cache
def settings():
    return Settings()


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({"level": record.levelname, **json.loads(record.getMessage())}, ensure_ascii=False)


logger = logging.getLogger("syncguard")
handler = logging.StreamHandler()
handler.setFormatter(JsonFormatter())
logger.addHandler(handler)
logger.setLevel(logging.INFO)
logger.propagate = False


def event(name: str, **safe_fields):
    # Callers supply IDs, counts and statuses only, never payloads or exceptions.
    logger.info(json.dumps({"name": name, **safe_fields}))
