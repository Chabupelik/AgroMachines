from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.config import settings
from app.integrations.captcha.turnstile import verify_turnstile_token
from app.integrations.telegram.client import (
    edit_telegram_message,
    send_telegram_message,
)
from app.models.lead import Lead, LeadStatus
from app.models.user import RoleEnum
from app.repositories.audit_repo import AuditRepository
from app.repositories.lead_repo import LeadRepository
from app.services.lead_service import LeadService
from app.workers.telegram_tasks import (
    task_notify_new_lead,
    task_update_lead_status_message,
    task_update_lead_taken_message,
)
from tests.conftest import FakeAsyncRedis, login_user, seed_user


@pytest.mark.asyncio
async def test_create_lead_turnstile_duplicate_and_rate_limit(
    api_client: AsyncClient,
    external_calls: dict[str, Any],
) -> None:
    # Failed captcha -> 400
    external_calls["turnstile_valid"] = False
    bad_captcha = await api_client.post(
        "/api/v1/leads/",
        json={
            "client_name": "Пётр",
            "client_phone": "+79991112233",
            "captcha_token": "bad",
        },
        headers={"X-Real-IP": "198.51.100.10"},
    )
    assert bad_captcha.status_code == 400

    # Valid lead -> 201, sanitized name, E.164 phone, background Telegram notification
    external_calls["turnstile_valid"] = True
    ok_res = await api_client.post(
        "/api/v1/leads/",
        json={
            "client_name": "  <b>Иван</b>  ",
            "client_phone": "8 (999) 111-22-33",
            "captcha_token": "good-token",
        },
        headers={"CF-Connecting-IP": "198.51.100.11"},
    )
    assert ok_res.status_code == 201, ok_res.text
    lead_data = ok_res.json()["data"]
    assert lead_data["client_name"] == "&lt;b&gt;Иван&lt;/b&gt;"
    assert lead_data["client_phone"] == "+79991112233"
    assert lead_data["status"] == "NEW"
    assert len(external_calls["tg_new_leads"]) == 1
    assert external_calls["turnstile_calls"][-1]["ip"] == "198.51.100.11"

    # Duplicate active phone in another format -> 409
    dup_res = await api_client.post(
        "/api/v1/leads/",
        json={
            "client_name": "Иван 2",
            "client_phone": "+79991112233",
            "captcha_token": "good-token",
        },
        headers={"CF-Connecting-IP": "198.51.100.12"},
    )
    assert dup_res.status_code == 409

    # Rate limit: 6th request from same IP -> 429
    for i in range(5):
        await api_client.post(
            "/api/v1/leads/",
            json={
                "client_name": f"Client {i}",
                "client_phone": f"+7999200000{i}",
                "captcha_token": "good-token",
            },
            headers={"X-Real-IP": "198.51.100.99"},
        )
    limited = await api_client.post(
        "/api/v1/leads/",
        json={
            "client_name": "Client 6",
            "client_phone": "+79992000009",
            "captcha_token": "good-token",
        },
        headers={"X-Real-IP": "198.51.100.99"},
    )
    assert limited.status_code == 429


@pytest.mark.asyncio
async def test_leads_rbac_transitions_recreate_after_done_and_delete(
    api_client: AsyncClient,
    db_engine: AsyncEngine,
    external_calls: dict[str, Any],
) -> None:
    await seed_user(db_engine, username="super", role=RoleEnum.SUPERADMIN)
    await seed_user(db_engine, username="admin", role=RoleEnum.ADMIN)
    await seed_user(db_engine, username="manager", role=RoleEnum.MANAGER)
    await seed_user(db_engine, username="editor", role=RoleEnum.EDITOR)

    super_token = await login_user(api_client, "super", client_ip="10.4.0.1")
    admin_token = await login_user(api_client, "admin", client_ip="10.4.0.2")
    manager_token = await login_user(api_client, "manager", client_ip="10.4.0.3")
    editor_token = await login_user(api_client, "editor", client_ip="10.4.0.4")

    create_res = await api_client.post(
        "/api/v1/leads/",
        json={
            "client_name": "Сергей",
            "client_phone": "+79995554433",
            "captcha_token": "ok",
        },
        headers={"X-Real-IP": "10.4.0.10"},
    )
    assert create_res.status_code == 201
    lead_id = create_res.json()["data"]["id"]

    # Attach tg_message_id directly in DB to verify status update notifications
    session_maker = async_sessionmaker(db_engine, expire_on_commit=False)
    async with session_maker() as session:
        lead_obj = await session.get(Lead, lead_id)
        assert lead_obj is not None
        lead_obj.tg_message_id = 777
        await session.commit()

    # EDITOR forbidden on leads endpoints
    assert (
        await api_client.get(
            "/api/v1/leads/",
            headers={"Authorization": f"Bearer {editor_token}"},
        )
    ).status_code == 403

    # MANAGER lists leads
    list_res = await api_client.get(
        "/api/v1/leads/",
        headers={"Authorization": f"Bearer {manager_token}"},
    )
    assert list_res.status_code == 200
    assert list_res.json()["total"] == 1

    # Invalid transition NEW -> DONE -> 409
    bad_done = await api_client.put(
        f"/api/v1/leads/{lead_id}",
        params={"new_status": "DONE"},
        headers={"Authorization": f"Bearer {manager_token}"},
    )
    assert bad_done.status_code == 409

    # Valid NEW -> IN_PROGRESS
    take_res = await api_client.put(
        f"/api/v1/leads/{lead_id}",
        params={"new_status": "IN_PROGRESS"},
        headers={"Authorization": f"Bearer {manager_token}"},
    )
    assert take_res.status_code == 200
    assert take_res.json()["data"]["status"] == "IN_PROGRESS"
    assert take_res.json()["data"]["processed_by"] == "manager"

    # Taking already IN_PROGRESS lead again -> 409
    double_take = await api_client.put(
        f"/api/v1/leads/{lead_id}",
        params={"new_status": "IN_PROGRESS"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert double_take.status_code == 409

    # Returning IN_PROGRESS -> NEW clears processed_by, then re-take and complete
    reset_res = await api_client.put(
        f"/api/v1/leads/{lead_id}",
        params={"new_status": "NEW"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert reset_res.status_code == 200
    assert reset_res.json()["data"]["processed_by"] is None

    re_take = await api_client.put(
        f"/api/v1/leads/{lead_id}",
        params={"new_status": "IN_PROGRESS"},
        headers={"Authorization": f"Bearer {manager_token}"},
    )
    assert re_take.status_code == 200

    # Valid IN_PROGRESS -> DONE
    done_res = await api_client.put(
        f"/api/v1/leads/{lead_id}",
        params={"new_status": "DONE"},
        headers={"Authorization": f"Bearer {manager_token}"},
    )
    assert done_res.status_code == 200
    assert done_res.json()["data"]["status"] == "DONE"
    assert len(external_calls["tg_status_updates"]) == 4

    # After DONE, creating a new lead for the same phone succeeds (partial unique index)
    recreate_res = await api_client.post(
        "/api/v1/leads/",
        json={
            "client_name": "Сергей повторно",
            "client_phone": "+79995554433",
            "captcha_token": "ok",
        },
        headers={"X-Real-IP": "10.4.0.11"},
    )
    assert recreate_res.status_code == 201

    # Only SUPERADMIN can delete leads
    assert (
        await api_client.delete(
            f"/api/v1/leads/{lead_id}",
            headers={"Authorization": f"Bearer {manager_token}"},
        )
    ).status_code == 403
    assert (
        await api_client.delete(
            f"/api/v1/leads/{lead_id}",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    ).status_code == 403
    assert (
        await api_client.delete(
            f"/api/v1/leads/{lead_id}",
            headers={"Authorization": f"Bearer {super_token}"},
        )
    ).status_code == 204
    assert (
        await api_client.delete(
            f"/api/v1/leads/{lead_id}",
            headers={"Authorization": f"Bearer {super_token}"},
        )
    ).status_code == 404


@pytest.mark.asyncio
async def test_telegram_webhook_and_concurrent_take_lead(
    api_client: AsyncClient,
    db_engine: AsyncEngine,
    fake_redis: FakeAsyncRedis,
    external_calls: dict[str, Any],
) -> None:
    await seed_user(
        db_engine,
        username="tg_mgr_1",
        role=RoleEnum.MANAGER,
        telegram_username="mgr_one",
    )
    await seed_user(
        db_engine,
        username="tg_mgr_2",
        role=RoleEnum.MANAGER,
        telegram_username="mgr_two",
    )

    lead_res = await api_client.post(
        "/api/v1/leads/",
        json={
            "client_name": "Алексей",
            "client_phone": "+79997778899",
            "captcha_token": "ok",
        },
        headers={"X-Real-IP": "10.5.0.1"},
    )
    lead_id = lead_res.json()["data"]["id"]

    # Wrong Telegram secret -> 403
    bad_secret = await api_client.post(
        "/api/v1/telegram/webhook",
        json={"callback_query": {}},
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
    )
    assert bad_secret.status_code == 403

    # Unlinked Telegram user -> TG_NOT_LINKED
    unlinked = await api_client.post(
        "/api/v1/telegram/webhook",
        json={
            "callback_query": {
                "data": f"take_lead_{lead_id}",
                "from": {"username": "stranger_tg"},
                "message": {"message_id": 500, "text": "🔥 НОВАЯ ЗАЯВКА"},
            }
        },
        headers={"X-Telegram-Bot-Api-Secret-Token": settings.TG_WEBHOOK_SECRET},
    )
    assert unlinked.status_code == 200
    assert external_calls["tg_taken_updates"][-1]["result"] == "TG_NOT_LINKED"

    # Concurrent take_lead_from_tg calls -> only one succeeds
    session_maker = async_sessionmaker(db_engine, expire_on_commit=False)

    async def take_worker(tg_username: str) -> str:
        async with session_maker() as session:
            srv = LeadService(
                lead_repo=LeadRepository(session),
                audit_repo=AuditRepository(session),
                redis=fake_redis,  # type: ignore[arg-type]
            )
            return await srv.take_lead_from_tg(lead_id, tg_username)

    r1, r2 = await asyncio.gather(take_worker("mgr_one"), take_worker("mgr_two"))
    assert sorted([r1, r2]) == ["ALREADY_TAKEN", "SUCCESS"]

    # Missing lead -> NOT_FOUND
    missing = await take_worker("mgr_one")
    assert missing == "ALREADY_TAKEN"
    async with session_maker() as session:
        srv = LeadService(
            lead_repo=LeadRepository(session),
            audit_repo=AuditRepository(session),
            redis=fake_redis,  # type: ignore[arg-type]
        )
        assert await srv.take_lead_from_tg(999999, "mgr_one") == "NOT_FOUND"


@pytest.mark.asyncio
async def test_turnstile_and_telegram_integrations_and_workers(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Empty token fails immediately
    assert await verify_turnstile_token("") is False

    real_async_client = httpx.AsyncClient

    def make_httpx_client(status_code: int, payload: dict[str, Any]) -> Any:
        transport = httpx.MockTransport(
            lambda _req: httpx.Response(status_code, json=payload)
        )

        def _client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            return real_async_client(*args, transport=transport, **kwargs)

        return _client

    monkeypatch.setattr(
        "app.integrations.captcha.turnstile.httpx.AsyncClient",
        make_httpx_client(200, {"success": True}),
    )
    assert await verify_turnstile_token("tok", ip="1.2.3.4") is True

    monkeypatch.setattr(
        "app.integrations.captcha.turnstile.httpx.AsyncClient",
        make_httpx_client(200, {"success": False}),
    )
    assert await verify_turnstile_token("tok") is False

    # Telegram sendMessage & editMessageText
    monkeypatch.setattr(
        "app.integrations.telegram.client.httpx.AsyncClient",
        make_httpx_client(200, {"ok": True, "result": {"message_id": 888}}),
    )
    assert await send_telegram_message("hello", {"inline_keyboard": []}) == 888
    assert await edit_telegram_message(888, "edited") is True

    monkeypatch.setattr(
        "app.integrations.telegram.client.httpx.AsyncClient",
        make_httpx_client(
            400, {"ok": False, "description": "Bad Request: message is not modified"}
        ),
    )
    assert await edit_telegram_message(888, "edited") is True

    # Worker task_notify_new_lead updates tg_message_id in DB
    session_maker = async_sessionmaker(db_engine, expire_on_commit=False)
    async with session_maker() as session:
        lead = Lead(client_name="Олег", client_phone="+79998887766")
        session.add(lead)
        await session.commit()
        await session.refresh(lead)
        lead_id = lead.id

    monkeypatch.setattr("app.workers.telegram_tasks.AsyncSessionLocal", session_maker)
    monkeypatch.setattr(
        "app.workers.telegram_tasks.send_telegram_message",
        AsyncMock(return_value=999),
    )
    edit_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "app.workers.telegram_tasks.edit_telegram_message",
        edit_mock,
    )

    await task_notify_new_lead(lead_id, "Олег", "+79998887766")
    async with session_maker() as session:
        updated = (
            await session.execute(select(Lead).where(Lead.id == lead_id))
        ).scalar_one()
        assert updated.tg_message_id == 999

    await task_update_lead_status_message(
        999,
        "Олег",
        "+79998887766",
        "admin",
        LeadStatus.DONE,
        lead_id,
    )
    await task_update_lead_taken_message(
        999,
        "🔥 НОВАЯ ЗАЯВКА\n\n👨‍💼 старое",
        "mgr_one",
        "SUCCESS",
        lead_id,
    )
    assert edit_mock.await_count == 2


@pytest.mark.asyncio
async def test_audit_logs_filtering_and_rbac(
    api_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    admin = await seed_user(db_engine, username="audit_admin", role=RoleEnum.ADMIN)
    await seed_user(db_engine, username="audit_mgr", role=RoleEnum.MANAGER)

    admin_token = await login_user(api_client, "audit_admin", client_ip="10.6.0.1")
    mgr_token = await login_user(api_client, "audit_mgr", client_ip="10.6.0.2")

    # Manager cannot view audit logs
    assert (
        await api_client.get(
            "/api/v1/audit/",
            headers={"Authorization": f"Bearer {mgr_token}"},
        )
    ).status_code == 403

    # Create a machine and a lead to generate distinct audit entries
    await api_client.post(
        "/api/v1/machines/",
        data={"title": "Опрыскиватель", "specifications": "{}"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    await api_client.post(
        "/api/v1/leads/",
        json={
            "client_name": "Дмитрий",
            "client_phone": "+79990001122",
            "captcha_token": "ok",
        },
        headers={"X-Real-IP": "10.6.0.10"},
    )

    by_user = await api_client.get(
        "/api/v1/audit/",
        params={"user_id": str(admin.id), "action": "CREATE_MACHINE"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert by_user.status_code == 200
    body = by_user.json()
    assert body["total"] == 1
    assert body["data"][0]["username"] == "audit_admin"
    assert body["data"][0]["entity_type"] == "machine"

    by_lead = await api_client.get(
        "/api/v1/audit/",
        params={"entity_type": "lead"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert by_lead.status_code == 200
    assert by_lead.json()["total"] == 1
    assert by_lead.json()["data"][0]["username"] is None
