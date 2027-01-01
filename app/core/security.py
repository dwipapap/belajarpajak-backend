"""Password hashing and JWT creation/verification."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from passlib.context import CryptContext

from app.core.config import settings


def _build_pwd_context() -> CryptContext:
    raw = os.environ.get("PAJAKSIM_BCRYPT_ROUNDS")
    if raw is None or raw.strip() == "":
        return CryptContext(schemes=["bcrypt"], deprecated="auto")
    rounds = int(raw)
    if not 4 <= rounds <= 12:
        raise ValueError("PAJAKSIM_BCRYPT_ROUNDS must be between 4 and 12")
    return CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=rounds)


pwd_context = _build_pwd_context()

TOKEN_TYPE_ACCESS = "access"
TOKEN_TYPE_REFRESH = "refresh"

#: Shared bootstrap password for bulk-provisioned accounts. Every such account
#: carries ``must_change_password`` so recipients must pick a personal one at
#: first login — this value only gets them through the door once.
DEFAULT_PASSWORD = "Password123!"


def hash_password(plain: str) -> str:
    return pwd_context.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def _create_token(claims: dict[str, Any], expires_delta: timedelta, token_type: str) -> str:
    now = datetime.now(UTC)
    to_encode = {
        **claims,
        "iat": now,
        "exp": now + expires_delta,
        "type": token_type,
    }
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def create_access_token(*, user_id: int, role: str, tenant_id: int | None) -> str:
    return _create_token(
        {"sub": str(user_id), "role": role, "tenant_id": tenant_id},
        timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
        TOKEN_TYPE_ACCESS,
    )


def create_refresh_token(*, user_id: int) -> str:
    return _create_token(
        {"sub": str(user_id)},
        timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        TOKEN_TYPE_REFRESH,
    )


def decode_token(token: str) -> dict[str, Any]:
    """Decode and validate a JWT. Raises jwt.PyJWTError on failure."""
    return jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
