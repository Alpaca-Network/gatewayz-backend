"""GET /admin/spend-guard (src/routes/admin_spend_guard.py)."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.config import Config
from src.main import app
from src.security.deps import require_admin_or_env_key

client = TestClient(app)

STATES = {
    "provider:anthropic": {
        "payload": {"provider": "anthropic", "status": "alert", "worst_gap_usd": 93.0},
        "updated_at": "2026-12-01T12:00:00+00:00",
    },
    "providers_unverifiable": {
        "payload": {"providers": [{"provider": "groq", "status": "unverifiable"}]},
        "updated_at": "2026-12-01T12:00:00+00:00",
    },
    "accounts": {
        "payload": {
            "accounts_checked": 3,
            "top_unbacked": [{"user_id": i, "unbacked_usd": 10 - i} for i in range(5)],
        },
        "updated_at": "2026-12-01T12:00:00+00:00",
    },
}


@pytest.fixture
def admin():
    app.dependency_overrides[require_admin_or_env_key] = lambda: {
        "role": "admin",
        "auth": "env_key",
        "is_admin": True,
    }
    yield
    app.dependency_overrides.pop(require_admin_or_env_key, None)


def test_requires_admin():
    response = client.get("/admin/spend-guard")
    assert response.status_code in (401, 403)


def test_returns_snapshots_and_never_secrets(admin, monkeypatch):
    monkeypatch.setattr(Config, "ANTHROPIC_ADMIN_KEY", "test-not-a-real-admin-key")
    monkeypatch.setattr(Config, "OPENAI_ADMIN_KEY", None)
    with patch("src.db.spend_guard.load_states", return_value=STATES):
        response = client.get("/admin/spend-guard?limit=2")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["providers"][0]["provider"] == "anthropic"
    assert data["unverifiable_providers"][0]["status"] == "unverifiable"
    assert [a["user_id"] for a in data["accounts"]["top_unbacked"]] == [0, 1]
    assert data["config"]["credentials"] == {
        "ANTHROPIC_ADMIN_KEY": True,
        "OPENAI_ADMIN_KEY": False,
    }
    assert "test-not-a-real-admin-key" not in response.text


def test_live_recomputes_accounts_without_alerting(admin):
    rows = [
        {"user_id": 5, "charged_usd": 20, "paid_usd": 0, "usage_before_usd": 0},
    ]
    with (
        patch("src.db.spend_guard.load_states", return_value={}),
        patch("src.db.spend_guard.account_usage", return_value=rows),
        patch("src.services.spend_guard.alerts.deliver") as deliver,
    ):
        response = client.get("/admin/spend-guard?live=true")
    assert response.status_code == 200
    accounts = response.json()["data"]["accounts"]
    assert accounts["live"] is True
    assert accounts["top_unbacked"][0]["user_id"] == 5
    assert accounts["over_unbacked_threshold"] == 1
    deliver.assert_not_called()


def test_state_read_failure_is_503(admin):
    with patch("src.db.spend_guard.load_states", side_effect=RuntimeError("db down")):
        response = client.get("/admin/spend-guard")
    assert response.status_code == 503


# --------------------------------------------------------------------------- provider stops

CLEAR = "/admin/spend-guard/provider-stops/anthropic/clear"


@pytest.fixture
def clean_stops():
    from src.services.spend_guard import emergency_stop

    emergency_stop._reset_for_tests()
    yield emergency_stop
    emergency_stop._reset_for_tests()


def test_get_lists_provider_stops(admin, clean_stops):
    clean_stops.mark_stopped("anthropic")
    stops = [{"provider": "anthropic", "active": True, "trigger_kind": "provider_gap"}]
    with (
        patch("src.db.spend_guard.load_states", return_value={}),
        patch("src.db.spend_guard.list_provider_stops", return_value=stops),
    ):
        response = client.get("/admin/spend-guard")
    data = response.json()["data"]
    assert data["provider_stops"] == stops
    assert data["this_replica"]["emergency_stop"]["stopped_providers"] == ["anthropic"]
    assert data["config"]["kill_switch"]["enabled"] is Config.SPEND_GUARD_KILL_SWITCH


def test_clear_requires_admin():
    response = client.post(CLEAR)
    assert response.status_code in (401, 403)


def test_clear_route_uses_admin_auth_dependency():
    from fastapi.routing import APIRoute

    path = "/admin/spend-guard/provider-stops/{provider}/clear"
    (route,) = [r for r in app.routes if isinstance(r, APIRoute) and r.path == path]
    assert route.methods == {"POST"}
    deps = {getattr(d.call, "__name__", "") for d in route.dependant.dependencies}
    assert "require_admin_or_env_key" in deps


def test_clear_lifts_stop_and_audits(admin, clean_stops, monkeypatch):
    monkeypatch.setattr(Config, "SPEND_GUARD_KILL_REARM_HOURS", 24.0)
    clean_stops.mark_stopped("anthropic")
    with (
        patch("src.db.spend_guard.clear_provider_stop", return_value=True) as clear,
        patch("src.db.audit.record_audit") as audit,
    ):
        response = client.post(CLEAR, json={"rearm_after_hours": 2})
    assert response.status_code == 200
    assert response.json()["data"]["rearm_after_hours"] == 2
    provider, cleared_by, rearm_seconds = clear.call_args.args
    assert provider == "anthropic" and cleared_by.startswith("admin:") and rearm_seconds == 7200
    assert not clean_stops.is_provider_stopped("anthropic")
    assert audit.call_args.kwargs["action"] == "spend_guard.provider_stop_cleared"


def test_clear_default_rearm_and_no_body(admin, clean_stops, monkeypatch):
    monkeypatch.setattr(Config, "SPEND_GUARD_KILL_REARM_HOURS", 24.0)
    with (
        patch("src.db.spend_guard.clear_provider_stop", return_value=True) as clear,
        patch("src.db.audit.record_audit"),
    ):
        response = client.post(CLEAR)
    assert response.status_code == 200
    assert clear.call_args.args[2] == 86400


def test_clear_without_active_stop_is_404(admin, clean_stops):
    clean_stops.mark_stopped("anthropic")
    with patch("src.db.spend_guard.clear_provider_stop", return_value=False):
        response = client.post(CLEAR)
    assert response.status_code == 404
    assert clean_stops.is_provider_stopped("anthropic")


def test_clear_rejects_bad_provider_slug(admin):
    response = client.post("/admin/spend-guard/provider-stops/Bad%20Slug/clear")
    assert response.status_code == 422
