"""Sign-up guard admin routes (src/routes/admin_signup_guard.py)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import src.db.signup_guard as db
from src.config import usage_limits
from src.main import app
from src.security import deps
from src.security.deps import require_admin_or_env_key
from src.services import signup_guard

client = TestClient(app)

USER_ID = 5150
SUMMARY = {
    "total": 12,
    "gated": 9,
    "by_reason": {"no_verified_identity": 7, "ip_velocity": 2},
    "top_domains": [{"domain": "bulk-signups.test", "signups": 5, "gated": 5}],
    "top_ip_hashes": [{"ip_hash": "0f" * 16, "signups": 4, "gated": 1}],
}
GATED = {
    "id": 1,
    "user_id": USER_ID,
    "decision": "gated",
    "reason": "no_verified_identity",
    "trial_granted_at": None,
}


@pytest.fixture(autouse=True)
def clean():
    signup_guard.reset_caches()
    yield
    signup_guard.reset_caches()


@pytest.fixture
def admin():
    app.dependency_overrides[require_admin_or_env_key] = lambda: {
        "role": "admin",
        "auth": "env_key",
        "is_admin": True,
    }
    yield
    app.dependency_overrides.pop(require_admin_or_env_key, None)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/admin/signup-guard", None),
        ("GET", "/admin/signup-guard/retro", None),
        ("POST", f"/admin/signup-guard/users/{USER_ID}/grant-trial", None),
        ("GET", "/admin/signup-guard/blocked-domains", None),
        ("POST", "/admin/signup-guard/blocked-domains", {"domain": "bulk-signups.test"}),
        ("DELETE", "/admin/signup-guard/blocked-domains/bulk-signups.test", None),
    ],
)
def test_routes_require_admin(method, path, body, monkeypatch):
    ordinary_user = {"id": 88, "key_id": 1, "role": "user", "is_admin": False}
    monkeypatch.setattr(deps, "validate_api_key_security", lambda **kw: kw["api_key"])
    monkeypatch.setattr(deps, "get_user", lambda _key: dict(ordinary_user))
    monkeypatch.setattr("src.db.users.get_user", lambda _key: dict(ordinary_user))
    with (
        patch.object(db, "summary") as summary,
        patch.object(db, "retro") as retro,
        patch.object(db, "get_decision") as get_decision,
        patch.object(db, "claim_trial_grant") as claim,
        patch.object(db, "list_blocked_domains") as list_domains,
        patch.object(db, "add_blocked_domain") as add,
        patch.object(db, "remove_blocked_domain") as remove,
    ):
        assert client.request(method, path, json=body).status_code in (401, 403)
        user_key = {"Authorization": "Bearer ordinary-user-key-0000000000"}
        assert client.request(method, path, json=body, headers=user_key).status_code == 403
    for mock in (summary, retro, get_decision, claim, list_domains, add, remove):
        mock.assert_not_called()


def test_get_returns_config_and_both_windows(admin):
    with patch.object(db, "summary", return_value=SUMMARY) as summary:
        response = client.get("/admin/signup-guard?top=7")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["last_24h"] == SUMMARY and data["last_7d"] == SUMMARY
    assert [call.args[1] for call in summary.call_args_list] == [7, 7]
    spans = sorted(call.args[0] for call in summary.call_args_list)
    # 7 days and 24 hours back from the same instant.
    assert (spans[1] - spans[0]).total_seconds() == 6 * 86400
    config = data["config"]
    assert config["enabled"] is True
    assert config["max_per_ip_per_day"] == 3 and config["max_per_domain_per_day"] == 20
    assert config["alert_gated_per_hour"] == 50
    assert config["email_validation_enabled"] is False
    assert config["trial_credits_usd"] == usage_limits.TRIAL_CREDITS_AMOUNT
    assert config["builtin_blocked_domains"] > 100


def test_get_is_503_when_decisions_are_unreadable(admin):
    with patch.object(db, "summary", side_effect=RuntimeError("db down")):
        assert client.get("/admin/signup-guard").status_code == 503


def test_retro_is_read_only_counts(admin, monkeypatch):
    monkeypatch.setenv("SIGNUP_BLOCKED_DOMAINS", "env-blocked.test")
    report = {
        "total_accounts": 100,
        "rules": {"placeholder_email": {"accounts": 40, "funded": 0}},
        "top_domains": [],
    }
    with (
        patch.object(db, "list_blocked_domains", return_value=[{"domain": "table-blocked.test"}]),
        patch.object(db, "retro", return_value=report) as retro,
    ):
        response = client.get("/admin/signup-guard/retro?top=5")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["rules"]["placeholder_email"]["accounts"] == 40
    assert data["read_only"] is True and "ip_velocity" in data["not_computable"]
    blocked, major, placeholder, cap, top = retro.call_args.args
    assert {"env-blocked.test", "table-blocked.test", "mailinator.com"} <= set(blocked)
    assert "gmail.com" in major and "privy.user" in placeholder
    assert (cap, top) == (20, 5)


def test_grant_trial_writes_one_ledger_entry_and_is_idempotent(admin, monkeypatch):
    monkeypatch.setattr(usage_limits, "TRIAL_CREDITS_AMOUNT", 5.0)
    state = dict(GATED)

    def claim(user_id, actor):
        if state["trial_granted_at"]:
            return False
        state["trial_granted_at"] = "2026-12-02T12:00:00+00:00"
        return True

    with (
        patch.object(db, "get_decision", side_effect=lambda _id: dict(state)),
        patch.object(db, "claim_trial_grant", side_effect=claim),
        patch("src.db.users.add_credits_to_user") as add_credits,
        patch("src.db.audit.record_audit") as audit,
    ):
        first = client.post(f"/admin/signup-guard/users/{USER_ID}/grant-trial")
        second = client.post(f"/admin/signup-guard/users/{USER_ID}/grant-trial")
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["data"] == {
        "user_id": USER_ID,
        "granted": True,
        "already_granted": False,
        "credits_granted": 5.0,
        "ledger_entry": True,
    }
    assert second.json()["data"]["granted"] is False
    assert second.json()["data"]["already_granted"] is True
    add_credits.assert_called_once()
    kwargs = add_credits.call_args.kwargs
    assert kwargs["user_id"] == USER_ID and kwargs["credits"] == 5.0
    assert kwargs["transaction_type"] == "trial" and kwargs["created_by"] == "admin:env_key"
    assert kwargs["request_id"]  # ledger idempotency key, stable per account
    assert audit.call_count == 1
    assert audit.call_args.kwargs["action"] == "signup_guard.trial_granted"


def test_grant_trial_lost_race_grants_nothing(admin, monkeypatch):
    monkeypatch.setattr(usage_limits, "TRIAL_CREDITS_AMOUNT", 5.0)
    with (
        patch.object(db, "get_decision", return_value=dict(GATED)),
        patch.object(db, "claim_trial_grant", return_value=False),
        patch("src.db.users.add_credits_to_user") as add_credits,
    ):
        response = client.post(f"/admin/signup-guard/users/{USER_ID}/grant-trial")
    assert response.json()["data"]["already_granted"] is True
    add_credits.assert_not_called()


def test_grant_trial_with_a_zero_standard_grant_writes_no_ledger_entry(admin):
    assert usage_limits.TRIAL_CREDITS_AMOUNT == 0.0
    with (
        patch.object(db, "get_decision", return_value=dict(GATED)),
        patch.object(db, "claim_trial_grant", return_value=True),
        patch("src.db.users.add_credits_to_user") as add_credits,
        patch("src.db.audit.record_audit"),
    ):
        response = client.post(f"/admin/signup-guard/users/{USER_ID}/grant-trial")
    data = response.json()["data"]
    assert data["granted"] is True and data["credits_granted"] == 0.0
    assert data["ledger_entry"] is False
    add_credits.assert_not_called()


def test_grant_trial_failure_releases_the_claim(admin, monkeypatch):
    monkeypatch.setattr(usage_limits, "TRIAL_CREDITS_AMOUNT", 5.0)
    with (
        patch.object(db, "get_decision", return_value=dict(GATED)),
        patch.object(db, "claim_trial_grant", return_value=True),
        patch.object(db, "release_trial_grant") as release,
        patch("src.db.users.add_credits_to_user", side_effect=RuntimeError("ledger down")),
        patch("src.db.audit.record_audit") as audit,
    ):
        response = client.post(f"/admin/signup-guard/users/{USER_ID}/grant-trial")
    assert response.status_code == 503
    release.assert_called_once_with(USER_ID)
    audit.assert_not_called()


@pytest.mark.parametrize(
    ("decision", "status"),
    [(None, 404), ({**GATED, "decision": "eligible", "reason": "eligible"}, 409)],
)
def test_grant_trial_only_for_gated_accounts(admin, decision, status):
    with (
        patch.object(db, "get_decision", return_value=decision),
        patch.object(db, "claim_trial_grant") as claim,
    ):
        response = client.post(f"/admin/signup-guard/users/{USER_ID}/grant-trial")
    assert response.status_code == status
    claim.assert_not_called()


def test_blocked_domains_list_add_remove(admin, monkeypatch):
    monkeypatch.setenv("SIGNUP_BLOCKED_DOMAINS", "env-blocked.test")
    rows = [{"domain": "bulk-signups.test", "reason": "wave", "created_by": "admin:env_key"}]
    with (
        patch.object(db, "list_blocked_domains", return_value=rows),
        patch.object(db, "add_blocked_domain", return_value=rows[0]) as add,
        patch.object(db, "remove_blocked_domain", return_value=1) as remove,
        patch("src.db.audit.record_audit") as audit,
    ):
        listed = client.get("/admin/signup-guard/blocked-domains")
        added = client.post(
            "/admin/signup-guard/blocked-domains",
            json={"domain": " Someone@Bulk-Signups.TEST ", "reason": "wave"},
        )
        removed = client.delete("/admin/signup-guard/blocked-domains/bulk-signups.test")
    assert listed.json()["data"] == {"domains": rows, "env_domains": ["env-blocked.test"]}
    assert added.status_code == 200 and removed.status_code == 200
    add.assert_called_once_with("bulk-signups.test", "wave", "admin:env_key")
    remove.assert_called_once_with("bulk-signups.test")
    assert [c.kwargs["action"] for c in audit.call_args_list] == [
        "signup_guard.domain_blocked",
        "signup_guard.domain_unblocked",
    ]
    # The guard sees the new list without waiting for its cache.
    assert signup_guard.blocked_domain_source("mx.bulk-signups.test") == "table"


@pytest.mark.parametrize("domain", ["gmail.com", "not a domain", "nodot"])
def test_add_rejects_major_providers_and_invalid_domains(admin, domain):
    with patch.object(db, "add_blocked_domain") as add:
        response = client.post("/admin/signup-guard/blocked-domains", json={"domain": domain})
    assert response.status_code == 422
    add.assert_not_called()


def test_remove_unknown_domain_is_404(admin):
    with (
        patch.object(db, "remove_blocked_domain", return_value=0),
        patch.object(db, "list_blocked_domains", return_value=[]),
    ):
        response = client.delete("/admin/signup-guard/blocked-domains/unknown.test")
    assert response.status_code == 404
