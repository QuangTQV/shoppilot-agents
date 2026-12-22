"""Password hashing (argon2id), Redis-backed server-side sessions, login rate limiting."""

from __future__ import annotations

import json
import secrets
import uuid
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import keyed_hash
from app.db.models import User

_hasher = PasswordHasher()  # argon2id by default
SESSION_COOKIE = "sp_session"
# Constant dummy hash used to keep timing similar for unknown emails.
_DUMMY_HASH = _hasher.hash("dummy-password-for-timing")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


@dataclass(frozen=True)
class SessionData:
    user_id: uuid.UUID
    email: str


class SessionStore:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self.ttl = get_settings().session_ttl_seconds

    @staticmethod
    def _key(token: str) -> str:
        # Only a keyed hash of the cookie is stored, so a Redis dump does not reveal live tokens.
        return f"session:{keyed_hash(token, purpose='session')}"

    async def create(self, user: User) -> str:
        token = secrets.token_urlsafe(32)
        await self.redis.set(self._key(token), json.dumps({"user_id": str(user.id), "email": user.email}), ex=self.ttl)
        return token

    async def get(self, token: str | None) -> SessionData | None:
        if not token:
            return None
        raw = await self.redis.get(self._key(token))
        if not raw:
            return None
        data = json.loads(raw)
        return SessionData(uuid.UUID(data["user_id"]), data["email"])

    async def delete(self, token: str) -> None:
        await self.redis.delete(self._key(token))


class LoginLimiter:
    def __init__(self, redis: Redis) -> None:
        s = get_settings()
        self.redis, self.max_attempts, self.window = redis, s.login_max_attempts, s.login_window_seconds

    def _key(self, email: str, ip: str) -> str:
        return f"login:{keyed_hash(email.lower() + '|' + ip, purpose='login')}"

    async def blocked(self, email: str, ip: str) -> bool:
        n = await self.redis.get(self._key(email, ip))
        return n is not None and int(n) >= self.max_attempts

    async def failure(self, email: str, ip: str) -> None:
        key = self._key(email, ip)
        n = await self.redis.incr(key)
        if n == 1:
            await self.redis.expire(key, self.window)

    async def reset(self, email: str, ip: str) -> None:
        await self.redis.delete(self._key(email, ip))


async def authenticate(db: AsyncSession, email: str, password: str) -> User | None:
    user = (await db.execute(select(User).where(User.email == email.lower()))).scalar_one_or_none()
    if user is None:
        verify_password(_DUMMY_HASH, password)
        return None
    if not user.is_active or not verify_password(user.password_hash, password):
        return None
    return user
