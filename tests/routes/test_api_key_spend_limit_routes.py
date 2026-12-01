"""Dollar spending caps through POST/PUT/GET /user/api-keys and GET /user/balance."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from src.routes import api_keys as routes
from src.schemas import CreateApiKeyRequest, UpdateApiKeyRequest
from src.services.billing import key_spend_limit as ksl


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


CALLER_KEY = "gw_live_caller_key_A"
TARGET_KEY = "gw_live_target_key_B"
USER = {"id": 5, "is_primary": True}


def _key(limit=None, period="monthly"):
    return {
        "id": 22,
        "key_name": "agent",
        "api_key": "gw_test_...abcd",
        "environment_tag": "test",
        "scope_permissions": {},
        "is_active": True,
        "is_primary": False,
        "requests_used": 0,
        "ip_allowlist": [],
        "domain_referrers": [],
        "spend_limit_usd": limit,
        "spend_limit_period": period,
    }


@pytest.fixture
def create_env():
    create = Mock(return_value=("gw_test_new", 22))
    with (
        patch.object(routes, "get_user", return_value=USER),
        patch.object(
            routes, "check_auth_rate_limit", AsyncMock(return_value=SimpleNamespace(allowed=True))
        ),
        patch.object(routes, "create_api_key", create),
        patch("src.services.payment_gate.check_live_key_allowed", return_value=(True, None)),
    ):
        yield create


def _create(**body):
    req = CreateApiKeyRequest(key_name="agent", environment_tag="test", **body)
    return _run(routes.create_user_api_key(req, api_key=CALLER_KEY))


class TestCreate:
    def test_cap_is_stored_and_returned(self, create_env):
        out = _create(spend_limit_usd=20, spend_limit_period="daily")
        assert create_env.call_args.kwargs["spend_limit_usd"] == 20.0
        assert create_env.call_args.kwargs["spend_limit_period"] == "daily"
        assert out["spend_limit_usd"] == 20.0
        assert out["spend_limit_period"] == "daily"
        assert out["spend_used_usd"] == 0.0

    def test_no_cap_keeps_the_storage_call_unchanged(self, create_env):
        out = _create()
        assert "spend_limit_usd" not in create_env.call_args.kwargs
        assert "spend_limit_period" not in create_env.call_args.kwargs
        assert out["spend_limit_usd"] is None
        assert out["spend_used_usd"] is None

    @pytest.mark.parametrize(
        "body",
        [
            {"spend_limit_usd": 0},
            {"spend_limit_usd": -5},
            {"spend_limit_usd": 100_001},
            {"spend_limit_usd": 10, "spend_limit_period": "weekly"},
        ],
    )
    def test_invalid_cap_is_a_400_and_nothing_is_created(self, create_env, body):
        with pytest.raises(HTTPException) as exc:
            _create(**body)
        assert exc.value.status_code == 400
        assert create_env.call_count == 0


class TestUpdate:
    def _update(self, body, row=None):
        update = Mock(return_value=True)
        with (
            patch.object(routes, "get_user", return_value=USER),
            patch.object(routes, "get_api_key_by_id", return_value=row or _key()),
            patch.object(routes, "get_api_key_secret_by_id", return_value=TARGET_KEY),
            patch.object(routes, "update_api_key", update),
            patch.object(ksl, "get_key_spend", return_value=4.5),
        ):
            out = _run(
                routes.update_user_api_key_endpoint(
                    22, UpdateApiKeyRequest(**body), api_key=CALLER_KEY
                )
            )
        return update, out

    def test_set_cap_and_period(self):
        update, out = self._update(
            {"spend_limit_usd": 50, "spend_limit_period": "total"}, row=_key(50, "total")
        )
        assert update.call_args.args[2] == {"spend_limit_usd": 50.0, "spend_limit_period": "total"}
        assert out.updated_key.spend_limit_usd == 50.0
        assert out.updated_key.spend_limit_period == "total"
        assert out.updated_key.spend_used_usd == 4.5

    def test_explicit_null_clears_the_cap(self):
        update, out = self._update({"spend_limit_usd": None})
        assert update.call_args.args[2] == {"spend_limit_usd": None}
        assert out.updated_key.spend_used_usd is None

    def test_omitted_cap_is_left_alone(self):
        update, _ = self._update({"key_name": "renamed"})
        assert "spend_limit_usd" not in update.call_args.args[2]

    @pytest.mark.parametrize(
        "body", [{"spend_limit_usd": 0}, {"spend_limit_period": "hourly"}, {"spend_limit_usd": -1}]
    )
    def test_invalid_is_a_400(self, body):
        with pytest.raises(HTTPException) as exc:
            self._update(body)
        assert exc.value.status_code == 400


class TestList:
    def test_spend_used_only_for_capped_keys(self):
        capped = {**_key(20), "id": 1}
        uncapped = {**_key(None), "id": 2}
        with (
            patch.object(routes, "get_user", return_value=USER),
            patch.object(routes, "get_user_api_keys", return_value=[capped, uncapped]),
            patch.object(ksl, "get_key_spend", return_value=3.42) as spend,
        ):
            out = _run(routes.list_user_api_keys(api_key=CALLER_KEY))
        spend.assert_called_once_with(1, "monthly")
        first, second = out["keys"]
        assert first["spend_used_usd"] == 3.42
        assert first["security_status"]["has_spend_limit"] is True
        assert second["spend_used_usd"] is None
        assert second["security_status"]["has_spend_limit"] is False

    def test_spend_lookup_failure_does_not_fail_the_list(self):
        with (
            patch.object(routes, "get_user", return_value=USER),
            patch.object(routes, "get_user_api_keys", return_value=[_key(20)]),
            patch.object(ksl, "get_key_spend", side_effect=ksl.KeySpendUnavailable("x")),
        ):
            out = _run(routes.list_user_api_keys(api_key=CALLER_KEY))
        assert out["keys"][0]["spend_limit_usd"] == 20.0
        assert out["keys"][0]["spend_used_usd"] is None


class TestDbRows:
    def test_key_rows_carry_the_cap(self):
        from src.db.api_keys import _spend_limit_fields

        row = {"spend_limit_usd": "12.5000", "spend_limit_period": "daily"}
        assert _spend_limit_fields(row) == {"spend_limit_usd": 12.5, "spend_limit_period": "daily"}
        # Before the migration the columns are absent: no cap.
        assert _spend_limit_fields({}) == {"spend_limit_usd": None, "spend_limit_period": "monthly"}


class TestBalance:
    def _balance(self, user):
        from src.routes import users

        with (
            patch.object(users, "get_user", return_value=user),
            patch.object(users, "validate_trial_access", return_value={"is_trial": False}),
            patch.object(ksl, "get_key_spend", return_value=1.25) as spend,
        ):
            out = _run(users.get_user_balance(api_key=CALLER_KEY, _rl=None))
        return out, spend

    def test_capped_key_sees_its_cap(self):
        user = {
            "id": 5,
            "key_id": 22,
            "purchased_credits": 10,
            "subscription_allowance": 0,
            "key_spend_limit_usd": 20,
            "key_spend_limit_period": "daily",
        }
        out, spend = self._balance(user)
        assert out["credits"] == 10.0
        assert out["key_spend_limit_usd"] == 20.0
        assert out["key_spend_limit_period"] == "daily"
        assert out["key_spend_used_usd"] == 1.25
        spend.assert_called_once_with(22, "daily")

    def test_uncapped_key_has_null_fields_and_no_lookup(self):
        user = {"id": 5, "key_id": 22, "purchased_credits": 10, "subscription_allowance": 0}
        out, spend = self._balance(user)
        assert out["key_spend_limit_usd"] is None
        assert out["key_spend_used_usd"] is None
        assert out["status"] == "active"
        spend.assert_not_called()
