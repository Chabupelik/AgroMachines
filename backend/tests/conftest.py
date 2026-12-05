from __future__ import annotations

import asyncio
import fnmatch
import os
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from typing import Any

# Configure deterministic test environment before importing app modules.
_TEST_ENV = {
    "POSTGRES_USER": "test_user",
    "POSTGRES_PASSWORD": "test_password",
    "POSTGRES_DB": "test_db",
    "POSTGRES_HOST": "localhost",
    "POSTGRES_PORT": "5432",
    "REDIS_HOST": "localhost",
    "REDIS_PORT": "6379",
    "SECRET_KEY": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "ALGORITHM": "HS256",
    "ACCESS_TOKEN_EXPIRE_MINUTES": "15",
    "REFRESH_TOKEN_EXPIRE_DAYS": "7",
    "TG_BOT_TOKEN": "123456:TEST_BOT_TOKEN",
    "TG_CHAT_ID": "-1001234567890",
    "TG_WEBHOOK_SECRET": "test-webhook-secret",
    "TURNSTILE_SECRET_KEY": "test-turnstile-secret",
    "MINIO_ENDPOINT": "localhost:9000",
    "MINIO_ACCESS_KEY": "test-minio-key",
    "MINIO_SECRET_KEY": "test-minio-secret",
    "MINIO_BUCKET_NAME": "test-bucket",
}
for _env_key, _env_value in _TEST_ENV.items():
    os.environ[_env_key] = _env_value

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from fastapi import UploadFile  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from redis.exceptions import LockError  # noqa: E402
from sqlalchemy import ARRAY as SA_ARRAY  # noqa: E402
from sqlalchemy import JSON, Uuid, event  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.postgresql import UUID as PG_UUID  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.api.v1.machines import get_machine_service  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.db.database import DbSession, get_db  # noqa: E402
from app.db.redis import RedisClient, get_redis  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base  # noqa: E402
from app.models.user import RoleEnum, User  # noqa: E402
from app.repositories.audit_repo import AuditRepository  # noqa: E402
from app.repositories.machine_repo import MachineRepository  # noqa: E402
from app.services.machine_service import MachineService  # noqa: E402

_SQLITE_ADAPTED = False


def _adapt_metadata_for_sqlite() -> None:
    """Adapt PostgreSQL-specific column types and partial indexes for SQLite tests."""
    global _SQLITE_ADAPTED
    if _SQLITE_ADAPTED:
        return

    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, JSONB | SA_ARRAY):
                col.type = JSON()
            elif isinstance(col.type, PG_UUID):
                col.type = Uuid(as_uuid=col.type.as_uuid)
        for idx in table.indexes:
            pg_where = idx.dialect_options["postgresql"].get("where")
            if pg_where is not None:
                idx.dialect_options["sqlite"]["where"] = pg_where

    _SQLITE_ADAPTED = True


_adapt_metadata_for_sqlite()


class FakeRedisLock:
    """Async distributed lock mock compatible with ``redis.asyncio.Redis.lock``."""

    def __init__(
        self,
        store: FakeAsyncRedis,
        name: str,
        timeout: float | None = None,
        blocking_timeout: float | None = None,
    ) -> None:
        self._store = store
        self._name = name
        self._timeout = timeout
        self._blocking_timeout = blocking_timeout
        self._mutex = store._lock_mutexes.setdefault(name, asyncio.Lock())
        self._acquired = False

    async def __aenter__(self) -> FakeRedisLock:
        if self._blocking_timeout is None:
            await self._mutex.acquire()
        else:
            try:
                await asyncio.wait_for(
                    self._mutex.acquire(),
                    timeout=self._blocking_timeout,
                )
            except TimeoutError as exc:
                raise LockError("Unable to acquire lock within timeout") from exc

        self._acquired = True
        self._store.kv[self._name] = "locked"
        return self

    async def __aexit__(self, *_args: Any) -> None:
        if self._acquired:
            self._store.kv.pop(self._name, None)
            self._mutex.release()
            self._acquired = False


class FakeRedisPipeline:
    """Minimal Redis pipeline mock for auth, rate limiting, and token revocation."""

    def __init__(self, store: FakeAsyncRedis) -> None:
        self._store = store
        self._ops: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def __aenter__(self) -> FakeRedisPipeline:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def exists(self, *keys: str) -> None:
        self._ops.append(("exists", keys, {}))

    def get(self, key: str) -> None:
        self._ops.append(("get", (key,), {}))

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self._ops.append(("set", (key, value), {"ex": ex}))

    def setex(self, key: str, time: int, value: str) -> None:
        self._ops.append(("setex", (key, time, value), {}))

    def delete(self, *keys: str) -> None:
        self._ops.append(("delete", keys, {}))

    def incr(self, key: str) -> None:
        self._ops.append(("incr", (key,), {}))

    def expire(self, key: str, seconds: int, nx: bool = False) -> None:
        self._ops.append(("expire", (key, seconds), {"nx": nx}))

    async def execute(self) -> list[Any]:
        results: list[Any] = []
        for op, args, kwargs in self._ops:
            fn = getattr(self._store, op)
            results.append(await fn(*args, **kwargs))
        self._ops.clear()
        return results


@dataclass
class FakeAsyncRedis:
    """In-memory async Redis client mock for isolated unit and API tests."""

    kv: dict[str, str] = field(default_factory=dict)
    ttls: dict[str, int] = field(default_factory=dict)
    _lock_mutexes: dict[str, asyncio.Lock] = field(default_factory=dict)

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def exists(self, *keys: str) -> int:
        return sum(1 for k in keys if k in self.kv)

    async def set(
        self,
        key: str,
        value: str,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def setex(self, key: str, time: int, value: str) -> bool:
        self.kv[key] = value
        self.ttls[key] = time
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.kv:
                del self.kv[key]
                removed += 1
            self.ttls.pop(key, None)
        return removed

    async def incr(self, key: str) -> int:
        val = int(self.kv.get(key, "0")) + 1
        self.kv[key] = str(val)
        return val

    async def expire(self, key: str, seconds: int, nx: bool = False) -> bool:
        if nx and key in self.ttls:
            return False
        self.ttls[key] = seconds
        return True

    async def scan_iter(self, match: str | None = None) -> AsyncIterator[str]:
        keys = list(self.kv.keys())
        for key in keys:
            if match is None or fnmatch.fnmatch(key, match):
                yield key

    def pipeline(self, transaction: bool = True) -> FakeRedisPipeline:
        _ = transaction
        return FakeRedisPipeline(self)

    def lock(
        self,
        name: str,
        timeout: float | None = None,
        blocking_timeout: float | None = None,
    ) -> FakeRedisLock:
        return FakeRedisLock(
            self,
            name=name,
            timeout=timeout,
            blocking_timeout=blocking_timeout,
        )


@dataclass
class FakeStorageClient:
    """In-memory storage client replacing MinIO in API and service tests."""

    uploaded: list[tuple[str, bytes]] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    async def upload_file(self, file: UploadFile) -> str:
        content = await file.read()
        url = f"/media/{uuid.uuid4()}.webp"
        self.uploaded.append((url, content))
        await file.close()
        return url

    async def delete_file(self, file_url: str) -> None:
        if file_url:
            self.deleted.append(file_url)


@pytest_asyncio.fixture
async def db_engine() -> AsyncGenerator[AsyncEngine, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fks(dbapi_conn: Any, _conn_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    session_maker = async_sessionmaker(
        bind=db_engine,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    async with session_maker() as session:
        yield session


@pytest.fixture
def fake_redis() -> FakeAsyncRedis:
    return FakeAsyncRedis()


@pytest.fixture
def fake_storage() -> FakeStorageClient:
    return FakeStorageClient()


@pytest.fixture
def external_calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stub Turnstile and Telegram background tasks to avoid external I/O."""
    state: dict[str, Any] = {
        "turnstile_valid": True,
        "turnstile_calls": [],
        "tg_new_leads": [],
        "tg_status_updates": [],
        "tg_taken_updates": [],
    }

    async def fake_verify_turnstile(token: str, ip: str | None = None) -> bool:
        state["turnstile_calls"].append({"token": token, "ip": ip})
        return bool(state["turnstile_valid"])

    async def fake_notify_new_lead(lead_id: int, name: str, phone: str) -> None:
        state["tg_new_leads"].append({"lead_id": lead_id, "name": name, "phone": phone})

    async def fake_update_lead_status_message(**kwargs: Any) -> None:
        state["tg_status_updates"].append(kwargs)

    async def fake_update_lead_taken_message(**kwargs: Any) -> None:
        state["tg_taken_updates"].append(kwargs)

    monkeypatch.setattr(
        "app.services.lead_service.verify_turnstile_token",
        fake_verify_turnstile,
    )
    monkeypatch.setattr(
        "app.services.lead_service.task_notify_new_lead",
        fake_notify_new_lead,
    )
    monkeypatch.setattr(
        "app.services.lead_service.task_update_lead_status_message",
        fake_update_lead_status_message,
    )
    monkeypatch.setattr(
        "app.services.lead_service.task_update_lead_taken_message",
        fake_update_lead_taken_message,
    )
    return state


@pytest_asyncio.fixture
async def api_client(
    db_engine: AsyncEngine,
    fake_redis: FakeAsyncRedis,
    fake_storage: FakeStorageClient,
    external_calls: dict[str, Any],
) -> AsyncGenerator[AsyncClient, None]:
    _ = external_calls
    session_maker = async_sessionmaker(
        bind=db_engine,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_maker() as session:
            yield session

    async def override_get_redis() -> AsyncGenerator[FakeAsyncRedis, None]:
        yield fake_redis

    def _machine_service_override(
        db: DbSession,
        redis: RedisClient,
    ) -> MachineService:
        return MachineService(
            machine_repo=MachineRepository(db),
            audit_repo=AuditRepository(db),
            storage_client=fake_storage,  # type: ignore[arg-type]
            redis=redis,
        )

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = override_get_redis
    app.dependency_overrides[get_machine_service] = _machine_service_override

    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="https://testserver",
    ) as client:
        yield client

    app.dependency_overrides.clear()


async def seed_user(
    db_engine: AsyncEngine,
    *,
    username: str,
    password: str = "StrongPass123!",
    role: RoleEnum = RoleEnum.MANAGER,
    telegram_username: str | None = None,
    is_active: bool = True,
) -> User:
    session_maker = async_sessionmaker(
        bind=db_engine,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    async with session_maker() as session:
        user = User(
            username=username,
            password_hash=hash_password(password),
            role=role,
            telegram_username=telegram_username,
            is_active=is_active,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def login_user(
    client: AsyncClient,
    username: str,
    password: str = "StrongPass123!",
    *,
    client_ip: str = "10.0.0.1",
) -> str:
    res = await client.post(
        "/api/v1/auth/login",
        data={"username": username, "password": password},
        headers={"X-Real-IP": client_ip},
    )
    assert res.status_code == 200, res.text
    return res.json()["access_token"]
