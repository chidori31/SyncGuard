from dataclasses import dataclass
from hmac import compare_digest
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core import Settings, settings
from app.db import get_async_session, get_session
from app.models import User
from app.services import ORG_ID

DB = Annotated[Session, Depends(get_session)]
Bearer = Annotated[HTTPAuthorizationCredentials | None, Security(HTTPBearer(auto_error=False))]


@dataclass(frozen=True)
class Principal:
    organization_id: str
    role: Literal["viewer", "operator"]
    demo: bool = False


def current_principal(db: DB, bearer: Bearer, config: Annotated[Settings, Depends(settings)]) -> Principal:
    if config.auth_mode == "demo":
        return Principal(ORG_ID, "operator", demo=True)
    if bearer is not None:
        supplied = bearer.credentials.encode()
        for credential in config.api_credentials:
            if compare_digest(supplied, credential.token.get_secret_value().encode()):
                user = db.get(User, str(credential.user_id))
                if user is not None:
                    return Principal(user.organization_id, credential.role)
                break
    raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Bearer"})


Identity = Annotated[Principal, Depends(current_principal)]
AsyncDB = Annotated[AsyncSession, Depends(get_async_session)]


async def async_principal(db: AsyncDB, bearer: Bearer, config: Annotated[Settings, Depends(settings)]) -> Principal:
    return await db.run_sync(current_principal, bearer, config)


AsyncIdentity = Annotated[Principal, Depends(async_principal)]


def require_operator(principal: Identity) -> Principal:
    if principal.role != "operator":
        raise HTTPException(403, "Operator role required")
    return principal


def demo_only(principal: Identity) -> None:
    if not principal.demo:
        raise HTTPException(404, "Demo route unavailable")


Operator = Annotated[Principal, Depends(require_operator)]


async def async_operator(principal: AsyncIdentity) -> Principal:
    return require_operator(principal)


AsyncOperator = Annotated[Principal, Depends(async_operator)]
