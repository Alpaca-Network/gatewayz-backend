"""POST /auth/register is off by default.

It minted an API key and sent a welcome email for any unverified address. No
first-party client calls it; accounts come from Privy or wallet sign-in.
"""

import os
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config import Config

BODY = {"username": "someone", "email": "someone@example.com"}


@pytest.fixture(scope="module")
def client():
    from src.main import app

    return TestClient(app)


def test_registration_is_disabled_by_default(client, monkeypatch):
    monkeypatch.setattr(Config, "ENABLE_PUBLIC_EMAIL_REGISTRATION", False, raising=False)
    with (
        patch("src.routes.auth.check_auth_rate_limit") as rate_limit,
        patch("src.routes.auth.supabase_config.get_supabase_client") as db,
        patch(
            "src.routes.auth.notif_module.enhanced_notification_service.send_welcome_email"
        ) as send_welcome,
    ):
        r = client.post("/auth/register", json=BODY)

    assert r.status_code == 410
    err = r.json()["error"]
    assert err["code"] == "registration_disabled"
    assert "api_key" not in r.text
    rate_limit.assert_not_called()
    db.assert_not_called()
    send_welcome.assert_not_called()


def test_flag_default_is_off():
    if "ENABLE_PUBLIC_EMAIL_REGISTRATION" in os.environ:
        pytest.skip("flag set in this environment")
    assert Config.ENABLE_PUBLIC_EMAIL_REGISTRATION is False


def test_registration_is_hidden_from_public_openapi(client):
    assert "/auth/register" not in client.get("/openapi.json").json()["paths"]


def test_flag_re_enables_the_handler(client, monkeypatch):
    """With the flag on, the old flow runs again (stopped here at the rate limit)."""
    monkeypatch.setattr(Config, "ENABLE_PUBLIC_EMAIL_REGISTRATION", True, raising=False)
    limited = AsyncMock(return_value=type("R", (), {"allowed": False, "retry_after": 60})())
    with patch("src.routes.auth.check_auth_rate_limit", limited):
        r = client.post("/auth/register", json=BODY)
    assert r.status_code == 429
    limited.assert_awaited_once()
