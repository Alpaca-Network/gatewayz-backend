"""A temporarily blocked API key gets 429 ``key_temporarily_blocked`` on inference routes.

Redis and the database are faked; the key checks that run before the gate are
stubbed. No network.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from starlette.requests import Request

import src.db.abuse_guard as db
from src.main import app
from src.security import deps
from src.services.abuse_guard import blocks, enforcement

client = TestClient(app)

KEY_ID = 4711
USER = {"id": 88, "key_id": KEY_ID, "role": "user", "is_admin": False}
# Built at runtime so no key-shaped literal sits in the repository.
API_KEY = "gw_" + "live_" + "Zz9Yy8Xx" * 4
BEARER = {"Authorization": f"Bearer {API_KEY}"}

CHAT_BODY = {"model": "test/model", "messages": [{"role": "user", "content": "hi"}]}
MESSAGES_BODY = {**CHAT_BODY, "max_tokens": 16}
ROUTES = [
    ("/v1/chat/completions", CHAT_BODY),
    ("/v1/messages", MESSAGES_BODY),
    ("/v1/messages/count_tokens", MESSAGES_BODY),
    ("/v1/completions", {"model": "test/model", "prompt": "hi"}),
    ("/v1/embeddings", {"model": "test/embedding", "input": "hi"}),
    ("/v1/tools/execute", {"name": "calculator", "parameters": {}}),
]


class FakeRedis:
    def __init__(self):
        self.values: dict[str, str] = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ex=None):
        self.values[key] = value

    def delete(self, key):
        self.values.pop(key, None)


def _raise(exc):
    def _fn(*_a, **_k):
        raise exc

    return _fn


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("ABUSE_GUARD_ENABLED", raising=False)
    blocks.reset_caches()
    yield
    blocks.reset_caches()


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(blocks, "_redis", lambda: fake)
    return fake


@pytest.fixture
def authed(monkeypatch):
    """The key passes the ordinary key checks and resolves to USER."""
    monkeypatch.setattr(deps, "validate_api_key_security", lambda **kw: kw["api_key"])
    monkeypatch.setattr(deps, "get_user", lambda _key: dict(USER))
    monkeypatch.setattr("src.routes.messages.validate_api_key_security", lambda key, **_kw: key)
    monkeypatch.setattr("src.services.user_lookup_cache.get_user", lambda _key: dict(USER))
    # The security middleware looks the key up too (before authentication).
    monkeypatch.setattr("src.db.users.get_user", lambda _key: dict(USER))


def _block(redis, seconds=600.0) -> float:
    expiry = time.time() + seconds
    redis.values[blocks.redis_key(KEY_ID)] = repr(expiry)
    return expiry


def _request(path="/v1/chat/completions", method="POST") -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [],
            "query_string": b"",
            "client": ("203.0.113.9", 4000),
        }
    )


def _assert_blocked(response, expiry):
    assert response.status_code == 429
    until = datetime.fromtimestamp(int(expiry) + 1, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert response.json() == {
        "error": {
            "type": "key_temporarily_blocked",
            "code": "key_temporarily_blocked",
            "message": (
                "This API key is temporarily blocked because of unusual request volume. "
                f"It unblocks automatically at {until}. Contact support if this is unexpected."
            ),
        }
    }
    assert 590 <= int(response.headers["retry-after"]) <= 600


@pytest.mark.parametrize(("path", "body"), ROUTES)
def test_blocked_key_gets_429_with_retry_after(authed, redis, path, body):
    expiry = _block(redis)
    _assert_blocked(client.post(path, json=body, headers=BEARER), expiry)


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
def test_blocked_key_sent_as_x_api_key_gets_the_same_429(authed, redis, path):
    expiry = _block(redis)
    response = client.post(path, json=MESSAGES_BODY, headers={"x-api-key": API_KEY})
    _assert_blocked(response, expiry)


def test_error_body_never_contains_the_key(authed, redis):
    _block(redis)
    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=BEARER)
    assert API_KEY not in response.text and API_KEY[-8:] not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/v1/chat/completions",
        "/v1/messages",
        "/v1/responses",
        "/v1/embeddings",
        "/v1/images/generations",
        "/v1/audio/transcriptions",
        "/v1/completions",
        "/v1/tools/execute",
    ],
)
def test_inference_route_families_are_gated(path):
    assert enforcement.is_inference_path(path) is True


@pytest.mark.parametrize(
    "path", ["/v1/models", "/user/api-keys", "/api/payments", "/v1/messagesx", "/admin/users", None]
)
def test_other_routes_are_not_gated(path):
    assert enforcement.is_inference_path(path) is False


def test_blocked_requests_write_no_request_rows_and_one_log_line(
    authed, redis, monkeypatch, caplog
):
    _block(redis)
    save_failed = AsyncMock()
    save_row = MagicMock()
    monkeypatch.setattr("src.routes.chat.save_failed_request", save_failed)
    monkeypatch.setattr(
        "src.db.chat_completion_requests.save_chat_completion_request_with_cost", save_row
    )
    monkeypatch.setattr("src.db.chat_completion_requests.save_chat_completion_request", save_row)
    with caplog.at_level(logging.WARNING, logger=blocks.logger.name):
        statuses = {
            client.post("/v1/chat/completions", json=CHAT_BODY, headers=BEARER).status_code
            for _ in range(40)
        }
    assert statuses == {429}
    save_failed.assert_not_called()
    save_row.assert_not_called()
    lines = [r for r in caplog.records if "ABUSE_GUARD_BLOCKED_REQUEST" in r.getMessage()]
    assert len(lines) == 1


async def _get_api_key(path="/v1/chat/completions", method="POST"):
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=API_KEY)
    return await deps.get_api_key(credentials, _request(path, method))


async def test_key_that_is_not_blocked_passes(authed, redis):
    assert await _get_api_key() == API_KEY


async def test_expired_block_passes(authed, redis):
    _block(redis, seconds=-5)
    assert await _get_api_key() == API_KEY


async def test_lifted_block_passes_once_the_local_cache_is_cleared(authed, redis):
    _block(redis)
    with pytest.raises(HTTPException) as exc:
        await _get_api_key()
    assert exc.value.status_code == 429
    assert exc.value.detail["error"]["code"] == "key_temporarily_blocked"
    # What the lift endpoint does: remove the Redis key and this replica's entry.
    assert blocks.clear_redis(KEY_ID) is True
    assert await _get_api_key() == API_KEY


async def test_blocked_key_still_reaches_non_inference_routes(authed, redis):
    _block(redis)
    assert await _get_api_key("/user/api-keys", "GET") == API_KEY
    assert await _get_api_key("/api/payments/checkout") == API_KEY
    assert await _get_api_key("/v1/chat/completions", "GET") == API_KEY


async def test_redis_down_uses_the_database(authed, monkeypatch):
    monkeypatch.setattr(blocks, "_redis", _raise(blocks.RedisUnavailable("down")))
    expires_at = datetime.now(UTC) + timedelta(minutes=10)
    active = MagicMock(return_value=[{"api_key_id": KEY_ID, "expires_at": expires_at.isoformat()}])
    monkeypatch.setattr(db, "active_blocks", active)
    monkeypatch.setattr(blocks, "LOCAL_CACHE_SECONDS", 0.0)
    for _ in range(5):
        with pytest.raises(HTTPException) as exc:
            await _get_api_key()
        assert exc.value.status_code == 429
        assert 590 <= int(exc.value.headers["Retry-After"]) <= 600
    active.assert_called_once_with(KEY_ID)


async def test_redis_and_database_down_fails_open(authed, monkeypatch, caplog):
    monkeypatch.setattr(blocks, "_redis", _raise(blocks.RedisUnavailable("down")))
    monkeypatch.setattr(db, "active_blocks", _raise(RuntimeError("db down")))
    with caplog.at_level(logging.WARNING, logger=blocks.logger.name):
        assert await _get_api_key() == API_KEY
    assert any("allowing the request" in r.getMessage() for r in caplog.records)


async def test_unexpected_lookup_error_fails_open(authed, monkeypatch):
    monkeypatch.setattr(blocks, "lookup", _raise(ValueError("bug")))
    assert await _get_api_key() == API_KEY


async def test_guard_switched_off_does_not_block(authed, redis, monkeypatch):
    _block(redis)
    monkeypatch.setenv("ABUSE_GUARD_ENABLED", "false")
    assert await _get_api_key() == API_KEY


async def test_user_without_a_key_id_is_not_checked(redis, monkeypatch):
    lookup = MagicMock()
    monkeypatch.setattr(blocks, "lookup", lookup)
    for user in (None, {"id": 1}, {"id": 1, "key_id": None}, {"id": 1, "key_id": MagicMock()}):
        await enforcement.enforce_key_not_blocked(user, _request())
    lookup.assert_not_called()


async def test_other_auth_errors_keep_their_status(monkeypatch):
    monkeypatch.setattr(deps, "validate_api_key_security", _raise(ValueError("Invalid API key")))
    with pytest.raises(HTTPException) as exc:
        await _get_api_key()
    assert exc.value.status_code == 401
