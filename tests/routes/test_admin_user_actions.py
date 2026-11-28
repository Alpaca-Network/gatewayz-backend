"""Tests for src/routes/admin_user_actions.py (superadmin user actions).

Each endpoint is covered for: authorized success, unauthorized (no auth and
plain admin), input validation, and the audit_log row it writes.
"""

from __future__ import annotations

import copy
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import src.routes.admin_user_actions as actions
from src.main import app
from src.security.deps import get_current_user, require_superadmin

client = TestClient(app)

R = "src.routes.admin_user_actions"
D = "src.db.admin_user_actions"

SUPERADMIN = {"id": 1, "email": "root@example.com", "username": "root", "role": "superadmin"}
ADMIN = {"id": 2, "email": "admin@example.com", "username": "admin", "role": "admin"}

BASE_USER = {
    "id": 42,
    "username": "alice",
    "email": "alice@example.com",
    "role": "user",
    "is_active": True,
    "tier": "basic",
    "subscription_status": "trial",
    "purchased_credits": 10.0,
    "subscription_allowance": 5.0,
    "stripe_subscription_id": None,
}

VALID_SYSTEM_CONFIG = {
    "default_rate_limits": {
        "requests_per_minute": 60,
        "requests_per_hour": 1000,
        "requests_per_day": 10000,
        "tokens_per_minute": 10000,
        "tokens_per_hour": 100000,
        "tokens_per_day": 1000000,
    },
    "system_thresholds": {
        "max_requests_per_minute": 1000,
        "max_requests_per_hour": 10000,
        "max_requests_per_day": 100000,
        "max_tokens_per_minute": 100000,
        "max_tokens_per_hour": 1000000,
        "max_tokens_per_day": 10000000,
    },
    "alert_thresholds": {
        "warning_percentage": 80,
        "critical_percentage": 95,
        "auto_ban_threshold": 3,
    },
    "enforcement_settings": {
        "enabled": True,
        "grace_period_minutes": 5,
        "auto_reset_hours": 24,
        "max_violations_before_ban": 5,
    },
}


@pytest.fixture(autouse=True)
def _isolate_dependency_overrides():
    saved = dict(app.dependency_overrides)
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


@pytest.fixture(autouse=True)
def _reset_hf_cooldown():
    actions._hf_last_refresh = None
    yield
    actions._hf_last_refresh = None


@pytest.fixture
def superadmin():
    app.dependency_overrides[require_superadmin] = lambda: SUPERADMIN


class FakeDB:
    """In-memory users row plus mocks for every write path the routes use."""

    def __init__(self, user: dict | None):
        self.user = copy.deepcopy(user) if user else None
        self.audit = MagicMock()
        self.revoke = MagicMock(return_value=2)
        self.add_credits = MagicMock(side_effect=self._add_credits)
        self.debit = MagicMock(side_effect=self._debit)
        self.assign_plan = MagicMock(return_value=True)
        self.clear_trial = MagicMock(side_effect=self._clear_trial)
        self.upsert_config = MagicMock()
        self.trial_keys = 1
        self.stored_config = None

    def get_user_row(self, user_id):
        return copy.deepcopy(self.user) if self.user and self.user["id"] == user_id else None

    def update_user_fields(self, user_id, fields):
        self.user.update(fields)
        return copy.deepcopy(self.user)

    def _add_credits(self, user_id, credits, **kwargs):
        self.user["purchased_credits"] += credits

    def _debit(self, user_id, amount, description, metadata, request_id):
        self.user["purchased_credits"] -= amount
        return {"success": True, "new_purchased": self.user["purchased_credits"]}

    def _clear_trial(self, user_id, status):
        if status in ("trial", "expired"):
            self.user["subscription_status"] = "inactive"
        return {"api_keys": {"is_trial": False}, "user": {}}

    def audit_rows(self):
        return [c.kwargs for c in self.audit.call_args_list]


@pytest.fixture
def fake():
    def _make(user=BASE_USER):
        f = FakeDB(user)
        stack = ExitStack()
        for target, value in [
            (f"{D}.get_user_row", f.get_user_row),
            (f"{D}.update_user_fields", f.update_user_fields),
            (f"{D}.count_active_api_keys", lambda uid: 2),
            (f"{D}.count_trial_api_keys", lambda uid: f.trial_keys),
            (f"{D}.clear_trial", f.clear_trial),
            (f"{D}.admin_debit_purchased_credits", f.debit),
            (f"{D}.get_system_config_value", lambda key: f.stored_config),
            (f"{D}.upsert_system_config_value", f.upsert_config),
            (f"{R}.record_audit", f.audit),
            (f"{R}.revoke_user_keys", f.revoke),
            (f"{R}.add_credits_to_user", f.add_credits),
            (f"{R}.assign_user_plan", f.assign_plan),
            (f"{R}.get_plan_by_id", lambda pid: {"id": pid, "name": "Pro"} if pid == 7 else None),
            (f"{R}.get_user_plan", lambda uid: {"plan_id": 7} if f.assign_plan.called else None),
            (f"{R}.get_user_by_username", lambda name: None),
            (f"{R}.get_user_by_email_ci", lambda email: None),
            (f"{R}._validate_admin_credit_grant", AsyncMock(return_value=None)),
            (f"{R}.invalidate_user_cache_by_id", MagicMock()),
            (f"{R}.invalidate_user_plan_cache", MagicMock()),
        ]:
            stack.enter_context(patch(target, value))
        _stacks.append(stack)
        return f

    _stacks: list[ExitStack] = []
    yield _make
    for s in _stacks:
        s.close()


# Every endpoint, for the auth tests: (method, path, kwargs)
ENDPOINTS = [
    ("put", "/admin/users/42", {"json": {"username": "bob"}}),
    ("delete", "/admin/users/42?confirm=true", {}),
    ("put", "/admin/users/42/credits?credits=20&reason=support%20ticket%201234", {}),
    ("patch", "/admin/users/42/status?is_active=false", {}),
    ("put", "/admin/users/42/tier?tier=pro", {}),
    ("post", "/admin/users/42/assign-plan?plan_id=7&duration_months=1", {}),
    ("post", "/admin/disable-trial", {"json": {"user_id": 42}}),
    ("put", "/admin/rate-limits/config", {"json": VALID_SYSTEM_CONFIG}),
    ("post", "/admin/refresh-huggingface-cache", {}),
]


class TestAuth:
    @pytest.mark.parametrize("method,path,kwargs", ENDPOINTS)
    def test_no_auth_is_rejected(self, method, path, kwargs, fake):
        f = fake()
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code in (401, 403)
        f.audit.assert_not_called()

    @pytest.mark.parametrize("method,path,kwargs", ENDPOINTS)
    def test_plain_admin_is_rejected(self, method, path, kwargs, fake):
        f = fake()
        app.dependency_overrides[get_current_user] = lambda: ADMIN
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code in (401, 403)
        f.audit.assert_not_called()
        assert f.user == BASE_USER


class TestUpdateUser:
    def test_updates_fields_and_audits_before_after(self, superadmin, fake):
        f = fake()
        response = client.put(
            "/admin/users/42", json={"username": "bob", "email": "Bob@Example.com"}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["user"]["username"] == "bob"
        assert body["user"]["email"] == "bob@example.com"
        (row,) = f.audit_rows()
        assert row["action"] == "user.updated"
        assert row["target_id"] == 42
        assert row["metadata"]["before"]["username"] == "alice"
        assert row["metadata"]["after"]["username"] == "bob"
        assert "api_key" not in body["user"]

    def test_unknown_fields_rejected(self, superadmin, fake):
        f = fake()
        response = client.put("/admin/users/42", json={"role": "superadmin"})
        assert response.status_code == 422
        f.audit.assert_not_called()

    def test_empty_body_rejected(self, superadmin, fake):
        fake()
        assert client.put("/admin/users/42", json={}).status_code == 422

    def test_bad_email_rejected(self, superadmin, fake):
        fake()
        assert client.put("/admin/users/42", json={"email": "nope"}).status_code == 422

    def test_taken_email_conflicts(self, superadmin, fake):
        f = fake()
        with patch(f"{R}.get_user_by_email_ci", lambda e: {"id": 99}):
            response = client.put("/admin/users/42", json={"email": "taken@example.com"})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "email_taken"
        f.audit.assert_not_called()

    def test_deactivate_via_put_revokes_keys(self, superadmin, fake):
        f = fake()
        response = client.put("/admin/users/42", json={"is_active": False})
        assert response.status_code == 200
        assert f.user["is_active"] is False
        f.revoke.assert_called_once_with(42)

    def test_unknown_user_404(self, superadmin, fake):
        fake()
        assert client.put("/admin/users/7", json={"username": "bob"}).status_code == 404

    def test_non_positive_id_rejected(self, superadmin, fake):
        fake()
        assert client.put("/admin/users/0", json={"username": "bob"}).status_code == 422


class TestDeleteUser:
    def test_soft_deletes_and_revokes_keys(self, superadmin, fake):
        f = fake()
        response = client.delete("/admin/users/42?confirm=true")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["soft_deleted"] is True
        assert body["history_retained"] is True
        assert body["api_keys_revoked"] == 2
        assert f.user["is_active"] is False
        f.revoke.assert_called_once_with(42)
        (row,) = f.audit_rows()
        assert row["action"] == "user.soft_deleted"
        assert row["metadata"]["before"] == {"is_active": True, "active_api_keys": 2}
        assert row["metadata"]["after"] == {"is_active": False, "active_api_keys": 0}

    def test_requires_confirm(self, superadmin, fake):
        f = fake()
        response = client.delete("/admin/users/42")
        assert response.status_code == 400
        assert f.user["is_active"] is True
        f.audit.assert_not_called()

    def test_cannot_delete_self(self, superadmin, fake):
        f = fake({**BASE_USER, "id": 1})
        response = client.delete("/admin/users/1?confirm=true")
        assert response.status_code == 409
        f.revoke.assert_not_called()

    def test_cannot_delete_staff(self, superadmin, fake):
        f = fake({**BASE_USER, "role": "admin"})
        response = client.delete("/admin/users/42?confirm=true")
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "target_is_staff"
        f.revoke.assert_not_called()


class TestSetPaidCredits:
    URL = "/admin/users/42/credits"
    REASON = "support ticket 1234"

    def test_increase_goes_through_ledger_grant(self, superadmin, fake):
        f = fake()
        response = client.put(self.URL, params={"credits": 25, "reason": self.REASON})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["balance_scope"] == "paid_credits"
        assert body["balance_before"] == 10.0
        assert body["balance_after"] == 25.0
        assert body["difference"] == 15.0
        kwargs = f.add_credits.call_args.kwargs
        assert kwargs["credits"] == 15.0
        assert kwargs["transaction_type"] == "admin_credit"
        assert kwargs["created_by"] == "admin:1"
        assert kwargs["request_id"]
        assert kwargs["metadata"]["reason"] == self.REASON
        f.debit.assert_not_called()
        (row,) = f.audit_rows()
        assert row["action"] == "user.paid_credits_set"
        assert row["metadata"]["before"] == {"purchased_credits": 10.0}
        assert row["metadata"]["after"] == {"purchased_credits": 25.0}
        assert row["metadata"]["reason"] == self.REASON

    def test_decrease_uses_purchased_only_debit(self, superadmin, fake):
        f = fake()
        response = client.put(self.URL, params={"credits": 4, "reason": self.REASON})
        assert response.status_code == 200, response.text
        assert response.json()["balance_after"] == 4.0
        args = f.debit.call_args.args
        assert args[0] == 42 and args[1] == 6.0
        f.add_credits.assert_not_called()
        # Allowance untouched
        assert f.user["subscription_allowance"] == 5.0

    def test_debit_rpc_sends_zero_allowance(self):
        rpc = MagicMock()
        rpc.return_value.execute.return_value.data = {"success": True}
        fake_client = MagicMock(rpc=rpc)
        with patch(f"{D}.get_supabase_client", return_value=fake_client):
            from src.db.admin_user_actions import admin_debit_purchased_credits

            admin_debit_purchased_credits(42, 6.0, "d", {"reason": "r"}, "req-1")
        name, params = rpc.call_args.args
        assert name == "atomic_deduct_credits"
        assert params["p_from_allowance"] == 0.0
        assert params["p_from_purchased"] == 6.0
        assert params["p_transaction_type"] == "admin_debit"

    def test_never_touches_discount_credits(self, superadmin, fake):
        f = fake()
        with patch("src.db.inference_discount.get_supabase_client", create=True) as disc:
            client.put(self.URL, params={"credits": 25, "reason": self.REASON})
            client.put(self.URL, params={"credits": 1, "reason": self.REASON})
        disc.assert_not_called()
        for call in f.add_credits.call_args_list + f.debit.call_args_list:
            assert "discount" not in repr(call).lower()

    def test_reason_required(self, superadmin, fake):
        f = fake()
        assert client.put(self.URL, params={"credits": 25}).status_code == 422
        assert client.put(self.URL, params={"credits": 25, "reason": "short"}).status_code == 422
        f.add_credits.assert_not_called()

    @pytest.mark.parametrize("value", ["-1", "nan", "inf", "abc", "2000000"])
    def test_invalid_amount(self, superadmin, fake, value):
        f = fake()
        response = client.put(self.URL, params={"credits": value, "reason": self.REASON})
        assert response.status_code in (400, 422)
        f.add_credits.assert_not_called()
        f.debit.assert_not_called()

    def test_adjustment_cap(self, superadmin, fake):
        f = fake()
        with patch(f"{R}.Config.ADMIN_MAX_CREDIT_GRANT", 100.0):
            response = client.put(self.URL, params={"credits": 500, "reason": self.REASON})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "adjustment_too_large"
        f.add_credits.assert_not_called()
        f.audit.assert_not_called()

    def test_balance_race_is_409(self, superadmin, fake):
        f = fake()
        f.debit.side_effect = lambda *a: {
            "success": False,
            "error": "insufficient_purchased_credits",
        }
        response = client.put(self.URL, params={"credits": 1, "reason": self.REASON})
        assert response.status_code == 409
        f.audit.assert_not_called()

    def test_unchanged_is_a_no_op(self, superadmin, fake):
        f = fake()
        response = client.put(self.URL, params={"credits": 10, "reason": self.REASON})
        assert response.status_code == 200
        assert response.json()["unchanged"] is True
        f.add_credits.assert_not_called()
        f.audit.assert_not_called()


class TestStatus:
    def test_deactivate(self, superadmin, fake):
        f = fake()
        response = client.patch("/admin/users/42/status?is_active=false")
        assert response.status_code == 200, response.text
        assert f.user["is_active"] is False
        f.revoke.assert_called_once_with(42)
        (row,) = f.audit_rows()
        assert row["action"] == "user.status_changed"
        assert row["metadata"]["before"] == {"is_active": True}
        assert row["metadata"]["after"] == {"is_active": False}

    def test_activate_does_not_revoke(self, superadmin, fake):
        f = fake({**BASE_USER, "is_active": False})
        response = client.patch("/admin/users/42/status?is_active=true")
        assert response.status_code == 200
        assert f.user["is_active"] is True
        f.revoke.assert_not_called()

    def test_invalid_value(self, superadmin, fake):
        fake()
        assert client.patch("/admin/users/42/status?is_active=maybe").status_code == 422
        assert client.patch("/admin/users/42/status").status_code == 422

    def test_cannot_deactivate_self(self, superadmin, fake):
        fake({**BASE_USER, "id": 1})
        assert client.patch("/admin/users/1/status?is_active=false").status_code == 409


class TestTier:
    def test_sets_tier(self, superadmin, fake):
        f = fake()
        response = client.put("/admin/users/42/tier?tier=pro")
        assert response.status_code == 200, response.text
        assert response.json()["stripe_untouched"] is True
        assert f.user["tier"] == "pro"
        (row,) = f.audit_rows()
        assert row["action"] == "user.tier_changed"
        assert row["metadata"]["before"] == {"tier": "basic"}
        assert row["metadata"]["after"] == {"tier": "pro"}

    def test_invalid_tier(self, superadmin, fake):
        f = fake()
        response = client.put("/admin/users/42/tier?tier=enterprise")
        assert response.status_code == 400
        assert f.user["tier"] == "basic"
        f.audit.assert_not_called()


class TestAssignPlan:
    def test_assigns_plan_without_stripe(self, superadmin, fake):
        f = fake()
        with patch("stripe.Subscription", create=True) as stripe_sub:
            response = client.post("/admin/users/42/assign-plan?plan_id=7&duration_months=3")
        assert response.status_code == 200, response.text
        assert response.json()["stripe_untouched"] is True
        f.assign_plan.assert_called_once_with(42, 7, 3)
        assert not stripe_sub.method_calls
        (row,) = f.audit_rows()
        assert row["action"] == "user.plan_assigned"
        assert row["metadata"]["before"]["plan_id"] is None
        assert row["metadata"]["after"]["plan_id"] == 7

    def test_unknown_plan_404(self, superadmin, fake):
        f = fake()
        response = client.post("/admin/users/42/assign-plan?plan_id=99")
        assert response.status_code == 404
        f.assign_plan.assert_not_called()

    @pytest.mark.parametrize(
        "query",
        ["plan_id=0", "plan_id=7&duration_months=0", "plan_id=7&duration_months=37", "plan_id=x"],
    )
    def test_validation(self, superadmin, fake, query):
        f = fake()
        assert client.post(f"/admin/users/42/assign-plan?{query}").status_code == 422
        f.assign_plan.assert_not_called()


class TestDisableTrial:
    def test_disables_trial(self, superadmin, fake):
        f = fake()
        response = client.post("/admin/disable-trial", json={"user_id": 42})
        assert response.status_code == 200, response.text
        f.clear_trial.assert_called_once_with(42, "trial")
        assert f.user["subscription_status"] == "inactive"
        # Credits untouched
        assert f.user["purchased_credits"] == 10.0
        (row,) = f.audit_rows()
        assert row["action"] == "user.trial_disabled"
        assert row["metadata"]["before"]["subscription_status"] == "trial"
        assert row["metadata"]["after"]["subscription_status"] == "inactive"

    def test_not_on_trial_conflicts(self, superadmin, fake):
        f = fake({**BASE_USER, "subscription_status": "active"})
        f.trial_keys = 0
        response = client.post("/admin/disable-trial", json={"user_id": 42})
        assert response.status_code == 409
        f.clear_trial.assert_not_called()

    @pytest.mark.parametrize(
        "body", [{}, {"user_id": 0}, {"user_id": "x"}, {"user_id": 42, "extra": 1}]
    )
    def test_validation(self, superadmin, fake, body):
        f = fake()
        assert client.post("/admin/disable-trial", json=body).status_code == 422
        f.clear_trial.assert_not_called()


class TestRateLimitConfig:
    def test_stores_valid_config(self, superadmin, fake):
        f = fake()
        response = client.put("/admin/rate-limits/config", json=VALID_SYSTEM_CONFIG)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["config"] == VALID_SYSTEM_CONFIG
        assert body["enforced"] is False
        key, value, _desc = f.upsert_config.call_args.args
        assert key == actions.RATE_LIMIT_SYSTEM_CONFIG_KEY
        assert value == VALID_SYSTEM_CONFIG
        (row,) = f.audit_rows()
        assert row["action"] == "rate_limits.system_config_updated"
        assert row["metadata"]["before"] is None
        assert row["metadata"]["after"] == VALID_SYSTEM_CONFIG

    def test_audit_before_is_previous_stored_value(self, superadmin, fake):
        f = fake()
        f.stored_config = copy.deepcopy(VALID_SYSTEM_CONFIG)
        new = copy.deepcopy(VALID_SYSTEM_CONFIG)
        new["alert_thresholds"]["warning_percentage"] = 70
        client.put("/admin/rate-limits/config", json=new)
        (row,) = f.audit_rows()
        assert row["metadata"]["before"]["alert_thresholds"]["warning_percentage"] == 80

    @pytest.mark.parametrize(
        "path,value",
        [
            (("default_rate_limits", "requests_per_minute"), 0),
            (("default_rate_limits", "requests_per_minute"), 5000),  # above its threshold
            (("default_rate_limits", "requests_per_hour"), 10),  # hour < minute
            (("alert_thresholds", "warning_percentage"), 99),  # >= critical
            (("alert_thresholds", "critical_percentage"), 101),
            (("enforcement_settings", "auto_reset_hours"), 0),
            (("system_thresholds", "max_tokens_per_day"), 10**12),
            (("enforcement_settings", "unknown"), 1),
        ],
    )
    def test_bounds(self, superadmin, fake, path, value):
        f = fake()
        cfg = copy.deepcopy(VALID_SYSTEM_CONFIG)
        cfg[path[0]][path[1]] = value
        response = client.put("/admin/rate-limits/config", json=cfg)
        assert response.status_code == 422
        f.upsert_config.assert_not_called()
        f.audit.assert_not_called()

    def test_get_includes_stored_system_config(self, fake):
        f = fake()
        f.stored_config = copy.deepcopy(VALID_SYSTEM_CONFIG)
        from src.security.deps import require_admin

        app.dependency_overrides[require_admin] = lambda: ADMIN
        response = client.get("/admin/rate-limits/config")
        assert response.status_code == 200
        body = response.json()
        assert body["system_config"] == VALID_SYSTEM_CONFIG
        assert body["system_config_stored"] is True
        assert "requests_per_minute" in body["config"]  # old field unchanged


class TestHuggingFaceRefresh:
    def test_refreshes_and_audits(self, superadmin, fake):
        f = fake()
        with patch(
            "src.services.model_catalog_cache.invalidate_gateway_catalog", return_value=True
        ) as inv:
            response = client.post("/admin/refresh-huggingface-cache")
        assert response.status_code == 200, response.text
        assert {c.args[0] for c in inv.call_args_list} == {"huggingface", "hug"}
        (row,) = f.audit_rows()
        assert row["action"] == "cache.huggingface_refreshed"
        assert "huggingface_model_info" in row["metadata"]["after"]["invalidated"]

    def test_rate_limited(self, superadmin, fake):
        f = fake()
        with patch(
            "src.services.model_catalog_cache.invalidate_gateway_catalog", return_value=True
        ):
            assert client.post("/admin/refresh-huggingface-cache").status_code == 200
            second = client.post("/admin/refresh-huggingface-cache")
        assert second.status_code == 429
        assert int(second.headers["Retry-After"]) > 0
        assert len(f.audit_rows()) == 1
