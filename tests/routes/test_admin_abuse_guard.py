"""Key abuse guard admin routes (src/routes/admin_abuse_guard.py)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import src.db.abuse_guard as db
from src.main import app
from src.security import deps
from src.security.deps import require_admin_or_env_key
from src.services.abuse_guard import blocks

client = TestClient(app)

KEY_ID = 4711
EXPIRES = (datetime.now(UTC) + timedelta(minutes=45)).isoformat()
ACTIVE = [
    {
        "id": 9,
        "api_key_id": KEY_ID,
        "user_id": 88,
        "rule": "flood",
        "reason": {"failed_60m": 650},
        "blocked_at": datetime.now(UTC).isoformat(),
        "expires_at": EXPIRES,
        "lifted_at": None,
        "lifted_by": None,
    }
]
STATES = {
    "abuse_guard": {
        "payload": {
            "ran_at": "2026-12-01T12:00:00+00:00",
            "detected": 1,
            "blocked": 1,
            "detections": [{"api_key_id": KEY_ID, "rules": ["flood"], "action": "blocked"}],
        },
        "updated_at": "2026-12-01T12:00:01+00:00",
    }
}


class FakeRedis:
    def __init__(self):
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ex=None):
        self.values[key] = value
        self.ttls[key] = ex

    def delete(self, key):
        self.values.pop(key, None)


@pytest.fixture(autouse=True)
def clean():
    blocks.reset_caches()
    yield
    blocks.reset_caches()


@pytest.fixture
def admin():
    app.dependency_overrides[require_admin_or_env_key] = lambda: {
        "role": "admin",
        "auth": "env_key",
        "is_admin": True,
    }
    yield
    app.dependency_overrides.pop(require_admin_or_env_key, None)


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(blocks, "_redis", lambda: fake)
    return fake


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/admin/abuse-guard", None),
        ("POST", f"/admin/abuse-guard/blocks/{KEY_ID}/lift", None),
        ("POST", f"/admin/abuse-guard/blocks/{KEY_ID}", {"minutes": 30, "reason": "test"}),
    ],
)
def test_routes_require_admin(method, path, body, monkeypatch):
    ordinary_user = {"id": 88, "key_id": KEY_ID, "role": "user", "is_admin": False}
    monkeypatch.setattr(deps, "validate_api_key_security", lambda **kw: kw["api_key"])
    monkeypatch.setattr(deps, "get_user", lambda _key: dict(ordinary_user))
    monkeypatch.setattr("src.db.users.get_user", lambda _key: dict(ordinary_user))
    with (
        patch.object(db, "lift_blocks") as lift,
        patch.object(db, "place_block") as place,
        patch.object(db, "active_blocks") as active,
    ):
        assert client.request(method, path, json=body).status_code in (401, 403)
        user_key = {"Authorization": "Bearer ordinary-user-key-0000000000"}
        assert client.request(method, path, json=body, headers=user_key).status_code == 403
    lift.assert_not_called()
    place.assert_not_called()
    active.assert_not_called()


def test_get_returns_blocks_thresholds_detections_and_last_run(admin):
    with (
        patch.object(db, "active_blocks", return_value=ACTIVE),
        patch("src.db.spend_guard.load_states", return_value=STATES),
    ):
        response = client.get("/admin/abuse-guard")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["active_blocks"][0]["api_key_id"] == KEY_ID
    assert data["config"]["thresholds"] == {
        "flood_fails_per_hour": 600,
        "flood_fail_share": 0.8,
        "token_burst_15m": 5_000_000,
        "request_burst_15m": 3000,
    }
    assert data["config"]["auto_block"] is True and data["config"]["block_minutes"] == 60
    assert data["detections"][0]["action"] == "blocked" and data["detections_live"] is False
    assert data["last_run_time"] == "2026-12-01T12:00:00+00:00"
    assert "detections" not in data["last_run"]


def test_get_live_recomputes_without_blocking_or_alerting(admin):
    rows = [{"api_key_id": KEY_ID, "user_id": 88, "requests_60m": 700, "failed_60m": 650}]
    with (
        patch.object(db, "active_blocks", return_value=[]),
        patch("src.db.spend_guard.load_states", return_value={}),
        patch.object(db, "key_activity", return_value=rows),
        patch.object(db, "place_block") as place,
        patch("src.services.spend_guard.alerts.deliver") as deliver,
    ):
        response = client.get("/admin/abuse-guard?live=true")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["detections_live"] is True
    assert data["detections"][0]["rules"] == ["flood"]
    place.assert_not_called()
    deliver.assert_not_called()


def test_get_reports_503_when_blocks_cannot_be_read(admin):
    with patch.object(db, "active_blocks", side_effect=RuntimeError("db down")):
        assert client.get("/admin/abuse-guard").status_code == 503


def test_lift_marks_the_block_lifted_and_removes_the_redis_key(admin, redis):
    redis.values[blocks.redis_key(KEY_ID)] = repr(time.time() + 600)
    assert blocks.blocked_until(KEY_ID) is not None
    audit = MagicMock(return_value=True)
    with (
        patch.object(db, "active_blocks", return_value=ACTIVE),
        patch.object(db, "lift_blocks", return_value=1) as lift,
        patch.object(db, "write_key_audit", audit),
        patch("src.db.audit.record_audit") as record_audit,
    ):
        response = client.post(f"/admin/abuse-guard/blocks/{KEY_ID}/lift")
    assert response.status_code == 200
    assert response.json()["data"] == {
        "api_key_id": KEY_ID,
        "lifted": 1,
        "redis_cleared": True,
        "other_replicas_within_seconds": blocks.LOCAL_CACHE_SECONDS,
    }
    lift.assert_called_once_with(KEY_ID, "admin:env_key")
    assert blocks.redis_key(KEY_ID) not in redis.values
    assert blocks.blocked_until(KEY_ID) is None
    assert audit.call_args.args[:3] == (88, KEY_ID, "abuse_block_lifted")
    assert record_audit.call_args.kwargs["action"] == "abuse_guard.block_lifted"


def test_lift_without_an_active_block_is_404_and_still_clears_redis(admin, redis):
    redis.values[blocks.redis_key(KEY_ID)] = repr(time.time() + 600)
    with (
        patch.object(db, "active_blocks", return_value=[]),
        patch.object(db, "lift_blocks", return_value=0),
    ):
        response = client.post(f"/admin/abuse-guard/blocks/{KEY_ID}/lift")
    assert response.status_code == 404
    assert redis.values == {}


def test_manual_block_places_a_block_and_writes_redis(admin, redis):
    expires = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    placed = {"placed": True, "block_id": 12, "blocked_at": "now", "expires_at": expires}
    audit = MagicMock(return_value=True)
    with (
        patch.object(db, "key_info", return_value={KEY_ID: {"last4": "wxyz", "user_id": 88}}),
        patch.object(db, "place_block", return_value=placed) as place,
        patch.object(db, "write_key_audit", audit),
        patch("src.db.audit.record_audit"),
    ):
        response = client.post(
            f"/admin/abuse-guard/blocks/{KEY_ID}", json={"minutes": 30, "reason": "load test"}
        )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["block_id"] == 12 and data["key_last4"] == "wxyz" and data["redis_written"] is True
    args, kwargs = place.call_args
    assert args[:3] == (KEY_ID, 88, "manual") and args[4] == 30
    assert args[3] == {"note": "load test", "blocked_by": "admin:env_key"}
    assert kwargs["observed_at"] is None  # manual: always placed, never escalated
    assert 1795 <= redis.ttls[blocks.redis_key(KEY_ID)] <= 1800
    assert audit.call_args.args[:3] == (88, KEY_ID, "abuse_block_placed")


def test_manual_block_validates_input_and_the_key(admin, redis):
    path = f"/admin/abuse-guard/blocks/{KEY_ID}"
    assert client.post(path, json={"minutes": 0, "reason": "x"}).status_code == 422
    assert client.post(path, json={"minutes": 30}).status_code == 422
    with patch.object(db, "key_info", return_value={}), patch.object(db, "place_block") as place:
        assert client.post(path, json={"minutes": 30, "reason": "x"}).status_code == 404
    place.assert_not_called()


def test_spend_guard_page_has_a_key_blocks_line(admin):
    with (
        patch("src.db.spend_guard.load_states", return_value={}),
        patch("src.db.spend_guard.list_provider_stops", return_value=[]),
        patch.object(db, "active_blocks", return_value=ACTIVE),
    ):
        response = client.get("/admin/spend-guard")
    assert response.status_code == 200
    assert response.json()["data"]["key_blocks"] == {"active": 1, "api_key_ids": [KEY_ID]}
