from __future__ import annotations

from datetime import timedelta

import jwt
import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.api.dependencies import get_client_ip
from app.core.config import settings
from app.core.security import create_jwt_token, hash_password, verify_password
from app.integrations.telegram.formatters import escape_markdown_v2
from app.integrations.telegram.keyboards import build_lead_inline_keyboard
from app.schemas.lead.requests import LeadCreateRequest
from app.schemas.machine.requests import MachineCreateRequest, MachineUpdateRequest


def test_argon2_password_hashing_and_verification() -> None:
    hashed = hash_password("AgroSecret123!")
    assert hashed.startswith("$argon2id$")
    assert verify_password("AgroSecret123!", hashed) is True
    assert verify_password("WrongPassword!", hashed) is False


def test_create_jwt_token_claims_and_signature() -> None:
    token = create_jwt_token(
        {"sub": "user-123", "role": "ADMIN", "type": "access"},
        expires_delta=timedelta(minutes=10),
    )
    payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    assert payload["sub"] == "user-123"
    assert payload["role"] == "ADMIN"
    assert payload["type"] == "access"
    assert "iat" in payload
    assert "exp" in payload
    assert payload["exp"] > payload["iat"]


def test_lead_create_request_sanitizes_name_and_normalizes_phone() -> None:
    req = LeadCreateRequest(
        client_name='  <script>alert("xss")</script> Иван  ',
        client_phone="8 (999) 123-45-67",
        captcha_token="valid-token",
    )
    assert req.client_name == "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt; Иван"
    assert req.client_phone == "+79991234567"

    with pytest.raises(ValidationError):
        LeadCreateRequest(
            client_name="   ",
            client_phone="+79991234567",
            captcha_token="valid-token",
        )

    for bad_phone in ["123", "not-a-phone", "+70000000000"]:
        with pytest.raises(ValidationError):
            LeadCreateRequest(
                client_name="Иван",
                client_phone=bad_phone,
                captcha_token="valid-token",
            )


def test_machine_request_specifications_validation() -> None:
    valid = MachineCreateRequest(
        title="Трактор Агро-1",
        price=1500000.0,
        specifications={"Мощность": 150, "Полный привод": True, "Модель": "X1"},
    )
    assert valid.specifications["Мощность"] == 150

    with pytest.raises(ValidationError):
        MachineCreateRequest(title="Bad", price=-10.0)

    with pytest.raises(ValidationError):
        MachineCreateRequest(
            title="Too many specs",
            specifications={f"k{i}": i for i in range(51)},
        )

    with pytest.raises(ValidationError):
        MachineCreateRequest(title="Blank key", specifications={"   ": "value"})

    with pytest.raises(ValidationError):
        MachineCreateRequest(title="Long key", specifications={"k" * 101: "value"})

    with pytest.raises(ValidationError):
        MachineCreateRequest(title="Long val", specifications={"key": "v" * 256})

    upd_none = MachineUpdateRequest(title="Updated")
    assert upd_none.specifications is None
    with pytest.raises(ValidationError):
        MachineUpdateRequest(specifications={"": "bad"})


def test_get_client_ip_header_priority() -> None:
    def make_request(
        headers: dict[str, str],
        client_host: str | None = "127.0.0.1",
    ) -> Request:
        raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        scope: dict[str, object] = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": raw_headers,
        }
        if client_host is not None:
            scope["client"] = (client_host, 12345)
        return Request(scope)  # type: ignore[arg-type]

    req_cf = make_request(
        {
            "cf-connecting-ip": " 198.51.100.1 ",
            "x-real-ip": "198.51.100.2",
            "x-forwarded-for": "198.51.100.3, 198.51.100.4",
        }
    )
    assert get_client_ip(req_cf) == "198.51.100.1"

    req_real = make_request(
        {
            "x-real-ip": " 198.51.100.2 ",
            "x-forwarded-for": "198.51.100.3, 198.51.100.4",
        }
    )
    assert get_client_ip(req_real) == "198.51.100.2"

    req_xff = make_request({"x-forwarded-for": " 198.51.100.3 , 198.51.100.4"})
    assert get_client_ip(req_xff) == "198.51.100.3"

    assert get_client_ip(make_request({}, client_host="10.1.2.3")) == "10.1.2.3"
    assert get_client_ip(make_request({}, client_host=None)) == "unknown"


def test_telegram_markdown_escaping_and_keyboard() -> None:
    raw = "Иван_Петров [ООО]*+! (тест).#1"
    escaped = escape_markdown_v2(raw)
    for ch in "_*[]()~`>#+-=|{}.!":
        assert f"\\{ch}" in escape_markdown_v2(ch)
    assert escaped.startswith("Иван\\_Петров \\[ООО\\]\\*\\+\\!")

    kb = build_lead_inline_keyboard(42)
    assert kb == {
        "inline_keyboard": [
            [{"text": "✅ Взять в работу", "callback_data": "take_lead_42"}]
        ]
    }
