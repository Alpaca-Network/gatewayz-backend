"""GET /admin/provider-outages, POST /admin/provider-outages/{provider}/clear."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config import Config
from src.main import app
from src.security.deps import require_admin_or_env_key

client = TestClient(app)

ROWS = [
    {
        "provider": "anthropic",
        "reason": "credit_balance_low",
        "first_seen_at": "2026-12-01T10:00:00+00:00",
        "last_seen_at": "2026-12-01T11:30:00+00:00",
        "occurrences": 40,
        "sample_model": "claude-sonnet-5",
        "cleared_at": None,
    },
    {
        "provider": "anthropic",
        "reason": "payment_required",
        "first_seen_at": "2026-12-01T09:00:00+00:00",
        "last_seen_at": "2026-12-01T11:00:00+00:00",
        "occurrences": 2,
        "sample_model": None,
        "cleared_at": None,
    },
    {
        "provider": "openrouter",
        "reason": "spend_limit_reached",
        "first_seen_at": "2026-12-01T08:00:00+00:00",
        "last_seen_at": "2026-12-01T08:05:00+00:00",
        "occurrences": 1,
        "sample_model": "openrouter/auto",
        "cleared_at": None,
    },
]

ADMIN = {"role": "admin", "auth": "env_key", "is_admin": True}


@pytest.fixture
def admin():
    app.dependency_overrides[require_admin_or_env_key] = lambda: ADMIN
    yield
    app.dependency_overrides.pop(require_admin_or_env_key, None)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/admin/provider-outages"),
        ("post", "/admin/provider-outages/anthropic/clear"),
    ],
)
def test_requires_a_credential(method, path):
    response = getattr(client, method)(path)
    assert response.status_code in (401, 403)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/admin/provider-outages"),
        ("post", "/admin/provider-outages/anthropic/clear"),
    ],
)
def test_a_regular_user_key_is_forbidden(method, path, monkeypatch):
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    with (
        patch("src.security.deps.get_api_key", AsyncMock(return_value="user-key")),
        patch(
            "src.security.deps.get_current_user",
            AsyncMock(return_value={"id": 5, "role": "user", "is_admin": False}),
        ),
        patch("src.db.provider_budget_events.clear_outage") as clear,
    ):
        response = getattr(client, method)(path, headers={"Authorization": "Bearer user-key"})
    assert response.status_code == 403
    clear.assert_not_called()


def test_lists_open_outages_grouped_by_provider(admin, monkeypatch):
    monkeypatch.setattr(Config, "SPEND_GUARD_ALERT_EMAIL", "ops@example.com")
    with patch("src.db.provider_budget_events.list_open_outages", return_value=ROWS) as read:
        response = client.get("/admin/provider-outages?window_hours=48")
    assert response.status_code == 200
    read.assert_called_once_with(48)
    data = response.json()["data"]
    assert data["window_hours"] == 48
    assert data["alert_email_configured"] is True
    first, second = data["outages"]
    assert first["provider"] == "anthropic"
    assert first["reasons"] == ["credit_balance_low", "payment_required"]
    assert first["first_seen"] == "2026-12-01T09:00:00+00:00"
    assert first["last_seen"] == "2026-12-01T11:30:00+00:00"
    assert first["occurrences"] == 42
    assert first["sample_model"] == "claude-sonnet-5"
    assert second["provider"] == "openrouter"


def test_a_failed_read_is_a_503_not_an_empty_list(admin):
    with patch(
        "src.db.provider_budget_events.list_open_outages", side_effect=RuntimeError("down")
    ):
        response = client.get("/admin/provider-outages")
    assert response.status_code == 503


def test_clear_marks_rows_rearms_alert_and_audits(admin):
    with (
        patch("src.db.provider_budget_events.clear_outage", return_value=2) as clear,
        patch("src.services.provider_budget_alerts.forget_alert") as forget,
        patch("src.db.audit.record_audit") as audit,
    ):
        response = client.post("/admin/provider-outages/anthropic/clear")
    assert response.status_code == 200
    assert response.json() == {"success": True, "provider": "anthropic", "cleared": 2}
    clear.assert_called_once_with("anthropic")
    forget.assert_called_once_with("anthropic")
    args = audit.call_args.args
    assert args[1] == "provider_outage.cleared"
    assert args[3] == "anthropic"


def test_clear_rejects_odd_provider_names(admin):
    with patch("src.db.provider_budget_events.clear_outage") as clear:
        response = client.post("/admin/provider-outages/bad%20name/clear")
    assert response.status_code == 422
    clear.assert_not_called()


def test_clear_failure_is_a_503(admin):
    with patch("src.db.provider_budget_events.clear_outage", side_effect=RuntimeError("x")):
        response = client.post("/admin/provider-outages/anthropic/clear")
    assert response.status_code == 503


def test_clear_outage_calls_the_rpc():
    from types import SimpleNamespace

    from src.db.provider_budget_events import clear_outage

    calls = []

    class _Client:
        def rpc(self, name, params):
            calls.append((name, params))
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=3))

    with patch("src.config.supabase_config.get_supabase_client", return_value=_Client()):
        assert clear_outage("anthropic") == 3
    assert calls == [("clear_provider_budget_events", {"p_provider": "anthropic"})]
