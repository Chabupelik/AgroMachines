from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.security import create_jwt_token
from app.models.user import RoleEnum
from tests.conftest import FakeAsyncRedis, login_user, seed_user


@pytest.mark.asyncio
async def test_health_and_ready_endpoints(
    api_client: AsyncClient,
    fake_redis: FakeAsyncRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    health = await api_client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "data": {"message": "API is alive"}}

    ready = await api_client.get("/ready")
    assert ready.status_code == 200
    assert ready.json() == {
        "status": "ok",
        "data": {"postgres": "connected", "redis": "connected"},
    }

    async def broken_ping() -> bool:
        raise ConnectionError("Redis unavailable")

    monkeypatch.setattr(fake_redis, "ping", broken_ping)
    not_ready = await api_client.get("/ready")
    assert not_ready.status_code == 503
    assert not_ready.json()["status"] == "error"


@pytest.mark.asyncio
async def test_login_refresh_rotation_and_logout_flow(
    api_client: AsyncClient,
    db_engine: AsyncEngine,
    fake_redis: FakeAsyncRedis,
) -> None:
    await seed_user(
        db_engine,
        username="manager1",
        password="Password123!",
        role=RoleEnum.MANAGER,
    )
    await seed_user(
        db_engine,
        username="blocked",
        password="Password123!",
        role=RoleEnum.MANAGER,
        is_active=False,
    )

    bad_pw = await api_client.post(
        "/api/v1/auth/login",
        data={"username": "manager1", "password": "WrongPassword"},
        headers={"X-Real-IP": "10.0.0.10"},
    )
    assert bad_pw.status_code == 401

    inactive = await api_client.post(
        "/api/v1/auth/login",
        data={"username": "blocked", "password": "Password123!"},
        headers={"X-Real-IP": "10.0.0.11"},
    )
    assert inactive.status_code == 401

    login_res = await api_client.post(
        "/api/v1/auth/login",
        data={"username": "manager1", "password": "Password123!"},
        headers={"X-Real-IP": "10.0.0.12"},
    )
    assert login_res.status_code == 200
    body = login_res.json()
    assert body["role"] == "MANAGER"
    assert body["token_type"] == "bearer"
    access_token_1 = body["access_token"]
    refresh_cookie_1 = login_res.cookies.get("refresh_token")
    assert refresh_cookie_1 is not None

    set_cookie = login_res.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie
    assert "secure" in set_cookie
    assert "samesite=strict" in set_cookie

    # Refresh rotates refresh token and blacklists the old refresh JTI
    refresh_res = await api_client.post("/api/v1/auth/refresh")
    assert refresh_res.status_code == 200
    access_token_2 = refresh_res.json()["access_token"]
    refresh_cookie_2 = refresh_res.cookies.get("refresh_token")
    assert access_token_2 != access_token_1
    assert refresh_cookie_2 is not None
    assert refresh_cookie_2 != refresh_cookie_1
    assert any(k.startswith("token_blacklist:") for k in fake_redis.kv)

    # Replaying old refresh token is rejected
    api_client.cookies.set("refresh_token", refresh_cookie_1)
    replay = await api_client.post("/api/v1/auth/refresh")
    assert replay.status_code == 401

    # Missing refresh cookie -> 401, wrong token type -> 401
    api_client.cookies.clear()
    assert (await api_client.post("/api/v1/auth/refresh")).status_code == 401
    api_client.cookies.set("refresh_token", access_token_2)
    assert (await api_client.post("/api/v1/auth/refresh")).status_code == 401

    # Logout blacklists both tokens and clears cookie
    api_client.cookies.set("refresh_token", refresh_cookie_2)
    logout_res = await api_client.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {access_token_2}"},
    )
    assert logout_res.status_code == 200
    assert (
        await api_client.get(
            "/api/v1/leads/",
            headers={"Authorization": f"Bearer {access_token_2}"},
        )
    ).status_code == 401

    api_client.cookies.set("refresh_token", refresh_cookie_2)
    assert (await api_client.post("/api/v1/auth/refresh")).status_code == 401


@pytest.mark.asyncio
async def test_login_rate_limiting_per_ip(
    api_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    await seed_user(
        db_engine,
        username="ratelimit_user",
        password="Password123!",
        role=RoleEnum.MANAGER,
    )

    for _ in range(5):
        res = await api_client.post(
            "/api/v1/auth/login",
            data={"username": "ratelimit_user", "password": "WrongPassword"},
            headers={"X-Real-IP": "192.0.2.50"},
        )
        assert res.status_code == 401

    blocked = await api_client.post(
        "/api/v1/auth/login",
        data={"username": "ratelimit_user", "password": "Password123!"},
        headers={"X-Real-IP": "192.0.2.50"},
    )
    assert blocked.status_code == 429

    other_ip = await api_client.post(
        "/api/v1/auth/login",
        data={"username": "ratelimit_user", "password": "Password123!"},
        headers={"X-Real-IP": "192.0.2.51"},
    )
    assert other_ip.status_code == 200


@pytest.mark.asyncio
async def test_users_crud_rbac_and_token_revocation(
    api_client: AsyncClient,
    db_engine: AsyncEngine,
    fake_redis: FakeAsyncRedis,
) -> None:
    superadmin = await seed_user(
        db_engine,
        username="root_admin",
        role=RoleEnum.SUPERADMIN,
    )
    other_superadmin = await seed_user(
        db_engine,
        username="second_root",
        role=RoleEnum.SUPERADMIN,
    )
    admin = await seed_user(
        db_engine,
        username="regular_admin",
        role=RoleEnum.ADMIN,
    )
    _ = admin

    root_token = await login_user(api_client, "root_admin", client_ip="10.1.0.1")
    admin_token = await login_user(api_client, "regular_admin", client_ip="10.1.0.2")

    # Unauthenticated and non-superadmin users cannot manage users
    assert (await api_client.get("/api/v1/auth/users")).status_code == 401
    assert (
        await api_client.get(
            "/api/v1/auth/users",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    ).status_code == 403
    assert (
        await api_client.post(
            "/api/v1/auth/users",
            json={"username": "x", "password": "pw", "role": "MANAGER"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    ).status_code == 403

    # Creating SUPERADMIN or duplicate username is rejected
    bad_super = await api_client.post(
        "/api/v1/auth/users",
        json={"username": "badroot", "password": "pw", "role": "SUPERADMIN"},
        headers={"Authorization": f"Bearer {root_token}"},
    )
    assert bad_super.status_code == 400

    # Create editor user
    create_res = await api_client.post(
        "/api/v1/auth/users",
        json={
            "username": "editor_user",
            "password": "EditorPass123!",
            "role": "EDITOR",
            "telegram_username": "  @editor_tg  ",
        },
        headers={"Authorization": f"Bearer {root_token}"},
    )
    assert create_res.status_code == 201
    editor_id = create_res.json()["data"]["id"]
    assert create_res.json()["data"]["telegram_username"] == "@editor_tg"

    dup_res = await api_client.post(
        "/api/v1/auth/users",
        json={"username": "editor_user", "password": "pw", "role": "MANAGER"},
        headers={"Authorization": f"Bearer {root_token}"},
    )
    assert dup_res.status_code == 400

    # List users
    users_list = await api_client.get(
        "/api/v1/auth/users",
        headers={"Authorization": f"Bearer {root_token}"},
    )
    assert users_list.status_code == 200
    assert len(users_list.json()["data"]) >= 4

    # Superadmin protections: cannot self-demote, self-delete, or edit/delete peer superadmin
    assert (
        await api_client.put(
            f"/api/v1/auth/users/{superadmin.id}",
            json={"role": "ADMIN"},
            headers={"Authorization": f"Bearer {root_token}"},
        )
    ).status_code == 400
    assert (
        await api_client.delete(
            f"/api/v1/auth/users/{superadmin.id}",
            headers={"Authorization": f"Bearer {root_token}"},
        )
    ).status_code == 400
    assert (
        await api_client.put(
            f"/api/v1/auth/users/{other_superadmin.id}",
            json={"is_active": False},
            headers={"Authorization": f"Bearer {root_token}"},
        )
    ).status_code == 403
    assert (
        await api_client.delete(
            f"/api/v1/auth/users/{other_superadmin.id}",
            headers={"Authorization": f"Bearer {root_token}"},
        )
    ).status_code == 403

    # Log in as editor and populate Redis user_cache
    editor_token = await login_user(
        api_client,
        "editor_user",
        "EditorPass123!",
        client_ip="10.1.0.3",
    )
    assert (
        await api_client.post(
            "/api/v1/machines/",
            data={"title": "Трактор", "specifications": "{}"},
            headers={"Authorization": f"Bearer {editor_token}"},
        )
    ).status_code == 201
    assert f"user_cache:{editor_id}" in fake_redis.kv

    # Role change sets user_revoked:{id} and clears user_cache:{id}
    # Simulate a token issued earlier (iat < revoked_ts) to verify revocation boundary
    older_token = create_jwt_token(
        {
            "sub": editor_id,
            "role": "EDITOR",
            "type": "access",
            "jti": str(uuid4()),
        },
        expires_delta=timedelta(minutes=15),
    )
    # Manually backdate user_revoked via update + ensure timestamp > older iat
    upd_role = await api_client.put(
        f"/api/v1/auth/users/{editor_id}",
        json={"role": "MANAGER"},
        headers={"Authorization": f"Bearer {root_token}"},
    )
    assert upd_role.status_code == 200
    assert f"user_cache:{editor_id}" not in fake_redis.kv
    assert f"user_revoked:{editor_id}" in fake_redis.kv

    await fake_redis.set(
        f"user_revoked:{editor_id}",
        str(int(datetime.now(UTC).timestamp()) + 5),
    )
    assert (
        await api_client.get(
            "/api/v1/leads/",
            headers={"Authorization": f"Bearer {older_token}"},
        )
    ).status_code == 401

    # Disabling user prevents accessing protected endpoints even with valid fresh token
    fresh_editor_token = await login_user(
        api_client,
        "editor_user",
        "EditorPass123!",
        client_ip="10.1.0.4",
    )
    disable_res = await api_client.put(
        f"/api/v1/auth/users/{editor_id}",
        json={"is_active": False},
        headers={"Authorization": f"Bearer {root_token}"},
    )
    assert disable_res.status_code == 200
    assert (
        await api_client.get(
            "/api/v1/leads/",
            headers={"Authorization": f"Bearer {fresh_editor_token}"},
        )
    ).status_code == 401

    # Deleting user succeeds and missing user returns 404
    del_res = await api_client.delete(
        f"/api/v1/auth/users/{editor_id}",
        headers={"Authorization": f"Bearer {root_token}"},
    )
    assert del_res.status_code == 204
    missing_del = await api_client.delete(
        f"/api/v1/auth/users/{uuid4()}",
        headers={"Authorization": f"Bearer {root_token}"},
    )
    assert missing_del.status_code == 404


@pytest.mark.asyncio
async def test_user_cache_serves_cached_user_without_db_hit(
    api_client: AsyncClient,
    db_engine: AsyncEngine,
    fake_redis: FakeAsyncRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await seed_user(
        db_engine,
        username="cached_manager",
        role=RoleEnum.MANAGER,
    )
    token = await login_user(api_client, "cached_manager", client_ip="10.2.0.1")

    first = await api_client.get(
        "/api/v1/leads/",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert first.status_code == 200
    assert f"user_cache:{user.id}" in fake_redis.kv

    from app.repositories.user_repo import UserRepository

    async def fail_get_by_id(_self: Any, _user_id: Any) -> Any:
        raise AssertionError("DB should not be queried when user_cache is warm")

    monkeypatch.setattr(UserRepository, "get_by_id", fail_get_by_id)
    second = await api_client.get(
        "/api/v1/leads/",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert second.status_code == 200
