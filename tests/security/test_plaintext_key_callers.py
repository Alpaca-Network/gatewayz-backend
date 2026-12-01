"""Callers converted off the plaintext API-key columns (stage 3).

The database keeps no plaintext keys (20261201173100_null_plaintext_api_keys.sql),
so these code paths must work from user_id / key_hash / encrypted_key only and
never send the key to the database.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.db import users as users_db
from src.main import app
from src.security.deps import require_admin

KEY = "gw_live_" + "q" * 39 + "9z9z"


class TestUserUsageMetrics:
    def _client(self, rpc_rows):
        client = MagicMock()
        users_table = MagicMock()
        users_table.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(
            data=[{"purchased_credits": 3, "subscription_allowance": 2}]
        )
        client.table.return_value = users_table
        client.rpc.return_value.execute.return_value = SimpleNamespace(data=rpc_rows)
        return client

    def _metrics(self, client):
        with (
            patch.object(users_db, "get_supabase_client", return_value=client),
            patch.object(users_db, "resolve_user_id", return_value=7) as resolve,
        ):
            result = users_db.get_user_usage_metrics(KEY)
        resolve.assert_called_once_with(client, KEY)
        return result

    def test_calls_the_user_id_function_without_the_key(self):
        client = self._client(
            [
                {
                    "total_requests": 3,
                    "total_tokens": 600,
                    "total_cost": "3.000000",
                    "requests_today": 2,
                    "tokens_today": 400,
                    "cost_today": "2.0",
                    "requests_this_month": 2,
                    "tokens_this_month": 400,
                    "cost_this_month": "2.0",
                    "average_tokens_per_request": "200.00",
                    "most_used_model": "model-a",
                    "last_request_time": "2026-12-01T10:00:00+00:00",
                }
            ]
        )

        result = self._metrics(client)

        client.rpc.assert_called_once_with("get_user_usage_metrics_by_user_id", {"p_user_id": 7})
        assert KEY not in repr(client.rpc.call_args)
        assert result["user_id"] == 7
        assert result["current_credits"] == 5.0
        assert result["usage_metrics"] == {
            "total_requests": 3,
            "total_tokens": 600,
            "total_cost": 3.0,
            "requests_today": 2,
            "tokens_today": 400,
            "cost_today": 2.0,
            "requests_this_month": 2,
            "tokens_this_month": 400,
            "cost_this_month": 2.0,
            "average_tokens_per_request": 200.0,
            "most_used_model": "model-a",
            "last_request_time": "2026-12-01T10:00:00+00:00",
        }

    def test_user_without_usage_gets_zeros(self):
        # The SQL aggregate always returns one row; NULL model/time for no usage.
        client = self._client(
            [
                {
                    "total_requests": 0,
                    "total_tokens": 0,
                    "total_cost": 0,
                    "requests_today": 0,
                    "tokens_today": 0,
                    "cost_today": 0,
                    "requests_this_month": 0,
                    "tokens_this_month": 0,
                    "cost_this_month": 0,
                    "average_tokens_per_request": 0,
                    "most_used_model": None,
                    "last_request_time": None,
                }
            ]
        )
        metrics = self._metrics(client)["usage_metrics"]
        assert metrics["total_requests"] == 0
        assert metrics["total_cost"] == 0.0
        assert metrics["most_used_model"] == "No models used"
        assert metrics["last_request_time"] is None

    def test_unknown_key_returns_none_without_rpc(self):
        client = self._client([])
        with (
            patch.object(users_db, "get_supabase_client", return_value=client),
            patch.object(users_db, "resolve_user_id", return_value=None),
        ):
            assert users_db.get_user_usage_metrics(KEY) is None
        client.rpc.assert_not_called()


class TestAdminBalance:
    @pytest.fixture(autouse=True)
    def _admin(self):
        saved = dict(app.dependency_overrides)
        app.dependency_overrides[require_admin] = lambda: {"id": 1, "role": "admin"}
        yield
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)

    def test_never_returns_a_users_api_key_value(self):
        rows = [{"id": 5, "api_key": KEY, "purchased_credits": 1, "subscription_allowance": 2}]
        with patch("src.routes.admin.get_all_users", return_value=rows):
            response = TestClient(app).get("/admin/balance")

        assert response.status_code == 200
        user = response.json()["users"][0]
        assert user["user_id"] == 5
        assert user["api_key"] is None
        assert user["credits"] == 3.0
        assert KEY not in response.text


class TestAdminMonitorUsersQuery:
    def test_users_query_does_not_select_api_key(self):
        client = MagicMock()
        selects = []

        def table(name):
            t = MagicMock()

            def select(columns="*", **_kwargs):
                selects.append((name, columns))
                return t.chain

            t.select.side_effect = select
            t.chain.execute.return_value = SimpleNamespace(data=[], count=0)
            for method in ("eq", "gte", "lte", "order", "limit", "range", "neq"):
                getattr(t.chain, method).return_value = t.chain
            return t

        client.table.side_effect = table
        with patch.object(users_db, "get_supabase_client", return_value=client):
            users_db.get_admin_monitor_data()

        user_selects = [cols for name, cols in selects if name == "users"]
        assert user_selects
        for cols in user_selects:
            assert "api_key" not in [c.strip() for c in cols.split(",")]
