from __future__ import annotations

import asyncio
import io
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException, UploadFile
from httpx import AsyncClient
from PIL import Image
from redis.exceptions import LockError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.integrations.storage.minio_client import MinioClient
from app.models.user import RoleEnum
from app.repositories.audit_repo import AuditRepository
from app.repositories.machine_repo import MachineRepository
from app.services.machine_service import MachineService
from tests.conftest import (
    FakeAsyncRedis,
    FakeStorageClient,
    login_user,
    seed_user,
)


def _make_png_bytes(color: str = "green") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_machines_crud_rbac_images_and_audit(
    api_client: AsyncClient,
    db_engine: AsyncEngine,
    fake_redis: FakeAsyncRedis,
    fake_storage: FakeStorageClient,
) -> None:
    await seed_user(db_engine, username="super", role=RoleEnum.SUPERADMIN)
    await seed_user(db_engine, username="editor", role=RoleEnum.EDITOR)
    await seed_user(db_engine, username="manager", role=RoleEnum.MANAGER)

    super_token = await login_user(api_client, "super", client_ip="10.3.0.1")
    editor_token = await login_user(api_client, "editor", client_ip="10.3.0.2")
    manager_token = await login_user(api_client, "manager", client_ip="10.3.0.3")

    # Public list is initially empty
    empty_res = await api_client.get("/api/v1/machines/")
    assert empty_res.status_code == 200
    assert empty_res.json()["total"] == 0
    assert empty_res.json()["data"] == []

    # Anonymous and MANAGER cannot mutate catalog
    assert (
        await api_client.post("/api/v1/machines/", data={"title": "Unauth"})
    ).status_code == 401
    assert (
        await api_client.post(
            "/api/v1/machines/",
            data={"title": "Manager Denied"},
            headers={"Authorization": f"Bearer {manager_token}"},
        )
    ).status_code == 403

    # Validation errors on specifications JSON
    bad_json = await api_client.post(
        "/api/v1/machines/",
        data={"title": "Bad JSON", "specifications": "{bad"},
        headers={"Authorization": f"Bearer {editor_token}"},
    )
    assert bad_json.status_code == 400

    non_dict = await api_client.post(
        "/api/v1/machines/",
        data={"title": "Non Dict", "specifications": '["a", "b"]'},
        headers={"Authorization": f"Bearer {editor_token}"},
    )
    assert non_dict.status_code == 400

    # Create machine with two images as EDITOR
    png_bytes = _make_png_bytes()
    create_res = await api_client.post(
        "/api/v1/machines/",
        data={
            "title": "Комбайн КЗС-1218",
            "description": "Зерноуборочный комбайн",
            "price": "12500000",
            "specifications": json.dumps({"Мощность": 330, "Бункер": "9 м3"}),
        },
        files=[
            ("files", ("img1.png", png_bytes, "image/png")),
            ("files", ("img2.png", png_bytes, "image/png")),
        ],
        headers={"Authorization": f"Bearer {editor_token}"},
    )
    assert create_res.status_code == 201, create_res.text
    created = create_res.json()["data"]
    machine_id = created["id"]
    assert created["title"] == "Комбайн КЗС-1218"
    assert len(created["image_urls"]) == 2
    assert len(fake_storage.uploaded) == 2
    first_img_url, second_img_url = created["image_urls"]

    # Public detail & missing detail
    detail_res = await api_client.get(f"/api/v1/machines/{machine_id}")
    assert detail_res.status_code == 200
    assert detail_res.json()["data"]["specifications"]["Мощность"] == 330
    assert f"machine:detail:{machine_id}" in fake_redis.kv

    assert (await api_client.get("/api/v1/machines/999999")).status_code == 404

    # Update machine: remove second image, keep first, add third
    upd_res = await api_client.put(
        f"/api/v1/machines/{machine_id}",
        data={
            "title": "Комбайн КЗС-1218 ПРО",
            "is_available": "false",
            "existing_image_urls": json.dumps([first_img_url]),
        },
        files=[("files", ("img3.png", png_bytes, "image/png"))],
        headers={"Authorization": f"Bearer {editor_token}"},
    )
    assert upd_res.status_code == 200, upd_res.text
    updated = upd_res.json()["data"]
    assert updated["title"] == "Комбайн КЗС-1218 ПРО"
    assert updated["is_available"] is False
    assert len(updated["image_urls"]) == 2
    assert updated["image_urls"][0] == first_img_url
    assert second_img_url in fake_storage.deleted
    assert f"machine:detail:{machine_id}" not in fake_redis.kv

    # Invalid existing_image_urls -> 400; missing machine -> 404
    assert (
        await api_client.put(
            f"/api/v1/machines/{machine_id}",
            data={"existing_image_urls": '{"not": "list"}'},
            headers={"Authorization": f"Bearer {editor_token}"},
        )
    ).status_code == 400
    assert (
        await api_client.put(
            "/api/v1/machines/999999",
            data={"title": "Missing"},
            headers={"Authorization": f"Bearer {editor_token}"},
        )
    ).status_code == 404

    # Delete machine deletes remaining images via storage_client and logs audit event
    del_res = await api_client.delete(
        f"/api/v1/machines/{machine_id}",
        headers={"Authorization": f"Bearer {editor_token}"},
    )
    assert del_res.status_code == 204
    assert (
        await api_client.delete(
            f"/api/v1/machines/{machine_id}",
            headers={"Authorization": f"Bearer {editor_token}"},
        )
    ).status_code == 404
    assert first_img_url in fake_storage.deleted
    assert updated["image_urls"][1] in fake_storage.deleted
    assert (await api_client.get(f"/api/v1/machines/{machine_id}")).status_code == 404

    # Verify audit entries recorded for machine lifecycle
    audit_res = await api_client.get(
        "/api/v1/audit/",
        params={"entity_type": "machine"},
        headers={"Authorization": f"Bearer {super_token}"},
    )
    assert audit_res.status_code == 200
    actions = {item["action"] for item in audit_res.json()["data"]}
    assert {"CREATE_MACHINE", "UPDATE_MACHINE", "DELETE_MACHINE"}.issubset(actions)


@pytest.mark.asyncio
async def test_machine_cache_stampede_protection_and_lock_fallback(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake_redis: FakeAsyncRedis,
    fake_storage: FakeStorageClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await seed_user(db_engine, username="cache_editor", role=RoleEnum.EDITOR)
    repo = MachineRepository(db_session)
    audit_repo = AuditRepository(db_session)
    service = MachineService(
        machine_repo=repo,
        audit_repo=audit_repo,
        storage_client=fake_storage,  # type: ignore[arg-type]
        redis=fake_redis,  # type: ignore[arg-type]
    )

    from app.schemas.machine.requests import MachineCreateRequest

    created = await service.create_machine(
        MachineCreateRequest(title="Сеялка СЗ-5.4", price=850000.0),
        files=None,
        user_id=user.id,
    )

    list_queries = 0
    detail_queries = 0
    orig_get_all = repo.get_all_descending
    orig_get_by_id = repo.get_by_id

    async def tracked_get_all(limit: int = 10, offset: int = 0) -> list[Any]:
        nonlocal list_queries
        list_queries += 1
        await asyncio.sleep(0.03)
        return await orig_get_all(limit, offset)

    async def tracked_get_by_id(machine_id: Any) -> Any:
        nonlocal detail_queries
        detail_queries += 1
        await asyncio.sleep(0.03)
        return await orig_get_by_id(machine_id)

    monkeypatch.setattr(repo, "get_all_descending", tracked_get_all)
    monkeypatch.setattr(repo, "get_by_id", tracked_get_by_id)

    # 8 concurrent cache misses collapse to 1 DB query via Redis lock + double-check
    list_results = await asyncio.gather(
        *[service.get_machines(limit=10, offset=0) for _ in range(8)]
    )
    assert list_queries == 1
    assert all(r.total == 1 for r in list_results)

    detail_results = await asyncio.gather(
        *[service.get_machine_detail(created.id) for _ in range(8)]
    )
    assert detail_queries == 1
    assert all(d.title == "Сеялка СЗ-5.4" for d in detail_results)

    # Warm cache hit does not query DB
    await service.get_machines(limit=10, offset=0)
    await service.get_machine_detail(created.id)
    assert list_queries == 1
    assert detail_queries == 1

    # LockError fallback still queries DB gracefully
    await fake_redis.delete("machines:list:10:0", f"machine:detail:{created.id}")

    class FailingLock:
        async def __aenter__(self) -> None:
            raise LockError("Lock busy")

        async def __aexit__(self, *_args: Any) -> None:
            return None

    monkeypatch.setattr(fake_redis, "lock", lambda *_a, **_kw: FailingLock())
    fallback_list = await service.get_machines(limit=10, offset=0)
    fallback_detail = await service.get_machine_detail(created.id)
    assert fallback_list.total == 1
    assert fallback_detail.id == created.id
    assert list_queries == 2
    assert detail_queries == 2


@pytest.mark.asyncio
async def test_minio_client_webp_conversion_and_s3_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MinioClient()
    png_bytes = _make_png_bytes("blue")
    webp_bytes = client._convert_image_to_webp(png_bytes)

    converted = Image.open(io.BytesIO(webp_bytes))
    assert converted.format == "WEBP"
    assert converted.size == (32, 32)

    with pytest.raises(HTTPException) as bad_img_exc:
        client._convert_image_to_webp(b"not-an-image")
    assert bad_img_exc.value.status_code == 400

    mock_s3 = AsyncMock()
    mock_s3.head_bucket.side_effect = ClientError(
        {"Error": {"Code": "404", "Message": "Not Found"}},
        "HeadBucket",
    )

    class _S3Ctx:
        async def __aenter__(self) -> AsyncMock:
            return mock_s3

        async def __aexit__(self, *_args: Any) -> None:
            return None

    monkeypatch.setattr(client, "_get_client", lambda: _S3Ctx())

    upload = UploadFile(file=io.BytesIO(png_bytes), filename="tractor.png")
    media_url = await client.upload_file(upload)
    assert media_url.startswith("/media/")
    assert media_url.endswith(".webp")
    mock_s3.create_bucket.assert_awaited_once()
    mock_s3.put_bucket_policy.assert_awaited_once()
    mock_s3.put_object.assert_awaited_once()
    put_kwargs = mock_s3.put_object.await_args.kwargs
    assert put_kwargs["ContentType"] == "image/webp"

    await client.delete_file(media_url)
    mock_s3.delete_object.assert_awaited_once_with(
        Bucket=client.bucket_name,
        Key=media_url.split("/")[-1],
    )

    mock_s3.delete_object.reset_mock()
    await client.delete_file("")
    mock_s3.delete_object.assert_not_awaited()
