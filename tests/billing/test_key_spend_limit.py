"""Per-API-key dollar spending caps (src/services/billing/key_spend_limit.py).

Invariants:
* a key without a cap is never affected and costs no spend query;
* a capped key under its cap is allowed, and a chat request's max_tokens is
  lowered so its maximum cost fits what is left;
* at or over the cap -> 402 ``key_spend_limit_reached`` (terminal; on
  /v1/messages an Anthropic invalid_request_error, which SDKs do not retry);
* a capped key whose spend cannot be read is refused (fail closed, 503);
* the cap counts the ledger rows deduct_credits stamps with the key's id.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from fastapi import HTTPException

from src.services.billing import key_spend_limit as ksl


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _user(limit=20.0, period="monthly", key_id=31):
    return {
        "id": 5,
        "key_id": key_id,
        "key_spend_limit_usd": limit,
        "key_spend_limit_period": period,
    }


NOW = datetime(2026, 11, 30, 15, 42, 7, tzinfo=UTC)


class TestPeriodStart:
    def test_daily_is_today_midnight_utc(self):
        assert ksl.period_start("daily", NOW) == datetime(2026, 11, 30, tzinfo=UTC)

    def test_monthly_is_the_first_of_the_month(self):
        assert ksl.period_start("monthly", NOW) == datetime(2026, 11, 1, tzinfo=UTC)

    def test_total_has_no_lower_bound(self):
        assert ksl.period_start("total", NOW) is None

    def test_unknown_period_is_monthly(self):
        assert ksl.period_start("weekly", NOW) == datetime(2026, 11, 1, tzinfo=UTC)

    def test_non_utc_input_is_converted(self):
        from datetime import timedelta, timezone

        # 2026-12-01 01:00 at UTC+3 is still 2026-11-30 in UTC.
        local = datetime(2026, 12, 1, 1, 0, tzinfo=timezone(timedelta(hours=3)))
        assert ksl.period_start("monthly", local) == datetime(2026, 11, 1, tzinfo=UTC)


class TestKeyCap:
    def test_user_dict_and_raw_row(self):
        assert ksl.key_cap(_user(20, "daily")) == (20.0, "daily")
        assert ksl.key_cap({"spend_limit_usd": "7.5", "spend_limit_period": "total"}) == (
            7.5,
            "total",
        )

    @pytest.mark.parametrize("raw", [None, 0, -1, "abc", float("nan")])
    def test_missing_or_invalid_cap_is_no_cap(self, raw):
        assert ksl.key_cap({"key_spend_limit_usd": raw})[0] is None

    def test_none_row(self):
        assert ksl.key_cap(None) == (None, "monthly")


class TestValidation:
    @pytest.mark.parametrize("value", [0, -1, 100_000.01, float("inf"), "x", True])
    def test_bad_limits(self, value):
        with pytest.raises(ValueError):
            ksl.validate_spend_limit(value)

    def test_good_limits(self):
        assert ksl.validate_spend_limit(None) is None
        assert ksl.validate_spend_limit(20) == 20.0
        assert ksl.validate_spend_limit("0.5") == 0.5
        assert ksl.validate_spend_limit(100_000) == 100_000.0

    def test_periods(self):
        assert ksl.validate_spend_period(" Daily ") == "daily"
        for bad in ("weekly", "", None):
            with pytest.raises(ValueError):
                ksl.validate_spend_period(bad)


class TestRemainingBudget:
    def test_uncapped_key_makes_no_spend_query(self):
        with patch.object(ksl, "get_key_spend") as spend:
            assert ksl.remaining_key_budget(_user(limit=None)) is None
            assert _run(ksl.enforce_key_spend_limit(_user(limit=None))) is None
            assert _run(ksl.enforce_key_spend_limit({"id": 5})) is None
            _run(ksl.enforce_key_spend_for_cost({"id": 5}, 99.0))
        spend.assert_not_called()

    def test_under_cap_returns_what_is_left(self):
        with patch.object(ksl, "get_key_spend", return_value=12.5) as spend:
            assert _run(ksl.enforce_key_spend_limit(_user(20, "daily"))) == 7.5
        spend.assert_called_once_with(31, "daily")

    @pytest.mark.parametrize("spent", [20.0, 25.0])
    def test_at_or_over_cap_is_a_terminal_402(self, spent):
        with patch.object(ksl, "get_key_spend", return_value=spent):
            with pytest.raises(HTTPException) as exc:
                _run(ksl.enforce_key_spend_limit(_user(20, "monthly")))
        assert exc.value.status_code == 402
        err = exc.value.detail["error"]
        assert err["code"] == "key_spend_limit_reached"
        assert err["message"] == (
            "This API key has reached its $20.00 monthly spending limit. "
            "Raise the limit in your key settings, or use another key."
        )
        assert "retry" not in err["message"].lower()

    def test_total_period_wording(self):
        assert "$5.00 lifetime spending limit" in ksl.key_spend_limit_message(5, "total")

    def test_lookup_failure_fails_closed(self):
        with patch.object(ksl, "get_key_spend", side_effect=ksl.KeySpendUnavailable("db down")):
            with pytest.raises(HTTPException) as exc:
                _run(ksl.enforce_key_spend_limit(_user()))
        assert exc.value.status_code == 503
        assert exc.value.detail["error"]["code"] == "key_spend_check_unavailable"

    def test_capped_key_without_id_fails_closed(self):
        with pytest.raises(HTTPException) as exc:
            _run(ksl.enforce_key_spend_limit(_user(key_id=None)))
        assert exc.value.status_code == 503

    def test_flat_priced_request_above_what_is_left(self):
        with patch.object(ksl, "get_key_spend", return_value=19.0):
            _run(ksl.enforce_key_spend_for_cost(_user(20), 0.5))
            with pytest.raises(HTTPException) as exc:
                _run(ksl.enforce_key_spend_for_cost(_user(20), 1.5))
        assert exc.value.status_code == 402
        assert exc.value.detail["error"]["code"] == "key_spend_limit_reached"
        assert "$1.00 left" in exc.value.detail["error"]["message"]


class _Query:
    def __init__(self, pages, calls):
        self.pages, self.calls = pages, calls

    def __getattr__(self, name):
        def method(*args):
            self.calls.append((name, args))
            return self

        return method

    def execute(self):
        return SimpleNamespace(data=self.pages.pop(0) if self.pages else [])


class TestGetKeySpend:
    def test_rpc_with_period_start(self):
        client = MagicMock()
        client.rpc.return_value.execute.return_value = SimpleNamespace(data=3.25)
        with patch("src.config.supabase_config.get_supabase_client", return_value=client):
            assert ksl.get_key_spend(31, "monthly", NOW) == 3.25
            assert ksl.get_key_spend(31, "total", NOW) == 3.25
        first, second = client.rpc.call_args_list
        assert first.args == (
            "get_api_key_spend_total",
            {"p_api_key_id": 31, "p_since": "2026-11-01T00:00:00+00:00"},
        )
        assert second.args[1]["p_since"] is None

    def test_paginated_fallback_when_rpc_missing(self):
        calls: list = []
        client = MagicMock()
        client.rpc.side_effect = Exception("function does not exist")
        pages = [[{"amount": -1.0}] * 1000, [{"amount": "-0.5"}]]
        client.table.return_value = _Query(pages, calls)
        with patch("src.config.supabase_config.get_supabase_client", return_value=client):
            assert ksl.get_key_spend(31, "daily", NOW) == pytest.approx(1000.5)
        assert ("eq", ("metadata->>api_key_id", "31")) in calls
        assert ("eq", ("transaction_type", "api_usage")) in calls
        assert ("gte", ("created_at", "2026-11-30T00:00:00+00:00")) in calls

    def test_failure_is_never_a_false_zero(self):
        client = MagicMock()
        client.rpc.side_effect = Exception("rpc down")
        client.table.side_effect = Exception("db down")
        with patch("src.config.supabase_config.get_supabase_client", return_value=client):
            with pytest.raises(ksl.KeySpendUnavailable):
                ksl.get_key_spend(31, "daily", NOW)


class TestChatRouteBound:
    """src/routes/chat.py::_enforce_key_spend_limit"""

    def _req(self, max_tokens=4096):
        from src.schemas import ProxyRequest

        return ProxyRequest(
            model="openai/gpt-4o",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=max_tokens,
        )

    def test_max_tokens_lowered_to_what_is_left(self):
        from src.routes import chat

        req = self._req()
        check = Mock(
            return_value={"allowed": True, "capped_max_tokens": 300, "original_max_tokens": 4096}
        )
        with (
            patch.object(ksl, "enforce_key_spend_limit", AsyncMock(return_value=0.25)),
            patch("src.services.billing.credit_precheck.estimate_and_check_credits", check),
        ):
            _run(chat._enforce_key_spend_limit(_user(), req, None))
        assert req.max_tokens == 300
        assert check.call_args.kwargs["user_credits"] == 0.25

    def test_affordable_request_is_unchanged(self):
        from src.routes import chat

        req = self._req(1000)
        with (
            patch.object(ksl, "enforce_key_spend_limit", AsyncMock(return_value=10.0)),
            patch(
                "src.services.billing.credit_precheck.estimate_and_check_credits",
                Mock(return_value={"allowed": True}),
            ),
        ):
            _run(chat._enforce_key_spend_limit(_user(), req, None))
        assert req.max_tokens == 1000

    def test_no_output_affordable_is_402(self):
        from src.routes import chat

        with (
            patch.object(ksl, "enforce_key_spend_limit", AsyncMock(return_value=0.0001)),
            patch(
                "src.services.billing.credit_precheck.estimate_and_check_credits",
                Mock(return_value={"allowed": False}),
            ),
        ):
            with pytest.raises(HTTPException) as exc:
                _run(chat._enforce_key_spend_limit(_user(), self._req(), None))
        assert exc.value.status_code == 402
        assert exc.value.detail["error"]["code"] == "key_spend_limit_reached"

    def test_uncapped_key_skips_the_estimate(self):
        from src.routes import chat

        req = self._req()
        check = Mock()
        with (
            patch.object(ksl, "get_key_spend") as spend,
            patch("src.services.billing.credit_precheck.estimate_and_check_credits", check),
        ):
            _run(chat._enforce_key_spend_limit(_user(limit=None), req, None))
        spend.assert_not_called()
        check.assert_not_called()
        assert req.max_tokens == 4096


class TestAnthropicEnvelope:
    def test_maps_to_terminal_invalid_request_error(self):
        from src.services.anthropic_messages.errors import to_anthropic_error

        out = to_anthropic_error(ksl.key_spend_limit_error(20, "monthly"))
        assert out.status_code == 402
        assert out.detail["type"] == "error"
        assert out.detail["error"]["type"] == "invalid_request_error"
        assert "$20.00 monthly spending limit" in out.detail["error"]["message"]


class TestLedgerStamp:
    """deduct_credits puts the charging key's id on the ledger row."""

    @pytest.fixture(autouse=True)
    def _salt(self, monkeypatch):
        # Keys are found by key_hash only, which needs the salt.
        monkeypatch.setenv("KEY_HASH_SALT", "test-salt-0123456789abcdef")

    def _client(self, key_row):
        client = MagicMock()

        def table(name):
            t = MagicMock()
            res = MagicMock()
            if name == "api_keys_new":
                res.data = [key_row]
            elif name == "credit_transactions":
                res.data = []
            else:
                res.data = [
                    {"id": 7, "subscription_allowance": 0, "purchased_credits": 5, "tier": "pro"}
                ]
            t.select.return_value.eq.return_value.execute.return_value = res
            return t

        client.table.side_effect = table
        calls = []

        def rpc(name, params):
            calls.append((name, params))
            out = MagicMock()
            out.execute.return_value.data = {
                "success": True,
                "transaction_id": 1,
                "new_allowance": 0,
                "new_purchased": 4,
                "new_balance": 4,
            }
            return out

        client.rpc.side_effect = rpc
        client.calls = calls
        return client

    def _deduct(self, client, metadata):
        from src.db.users import deduct_credits

        with (
            patch("src.db.users.get_supabase_client", return_value=client),
            patch("src.db.plans.is_admin_tier_user", return_value=False),
            patch("src.services.daily_usage_limiter.enforce_daily_usage_limit"),
            patch("src.db.users.invalidate_user_cache"),
            patch(
                "src.db.credit_transactions.get_supabase_client",
                return_value=client,
                create=True,
            ),
        ):
            deduct_credits("key", 1.0, "API usage - m", metadata, None)
        return [p for n, p in client.calls if n == "atomic_deduct_credits"][0]["p_metadata"]

    def test_key_id_is_stamped(self):
        meta = self._deduct(self._client({"id": 31, "user_id": 7}), {"model": "m"})
        assert meta == {"model": "m", "api_key_id": 31}

    def test_caller_value_is_kept(self):
        meta = self._deduct(self._client({"id": 31, "user_id": 7}), {"api_key_id": 99})
        assert meta == {"api_key_id": 99}

    def test_resolve_key_owner(self):
        from src.db import api_key_lookup

        with patch.object(api_key_lookup, "find_key_row", return_value={"id": 3, "user_id": 8}):
            assert api_key_lookup.resolve_key_owner(object(), "k") == (8, 3)
            assert api_key_lookup.resolve_user_id(object(), "k") == 8
        # No plaintext fallback: a key missing from api_keys_new has no owner.
        with patch.object(api_key_lookup, "find_key_row", return_value=None):
            assert api_key_lookup.resolve_key_owner(object(), "k") == (None, None)
