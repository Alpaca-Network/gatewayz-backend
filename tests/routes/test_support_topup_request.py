"""POST /v1/support/topup-request (src/routes/support.py)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.config import Config
from src.main import app
from src.security.deps import get_current_user

client = TestClient(app)

URL = "/v1/support/topup-request"
USER = {"id": 42, "email": "dev@example.com"}


@pytest.fixture
def env(monkeypatch):
    """Authenticated user, fake claim RPC, fake outage list, captured email."""
    state = SimpleNamespace(claims=[], emails=[], marked=[], status="ok", outages=[])

    def _claim(user_id, provider, model, flagged, window, daily):
        state.claims.append(
            {
                "user_id": user_id,
                "provider": provider,
                "model": model,
                "flagged": flagged,
                "window": window,
                "daily": daily,
            }
        )
        if isinstance(state.status, Exception):
            raise state.status
        return state.status, (7 if state.status == "ok" else None)

    def _send_email(**kwargs):
        state.emails.append(kwargs)
        return SimpleNamespace(sent=True, error=None)

    monkeypatch.setattr(Config, "SPEND_GUARD_ALERT_EMAIL", "ops@example.com")
    monkeypatch.setattr("src.db.provider_topup_requests.claim_request", _claim)
    monkeypatch.setattr(
        "src.db.provider_topup_requests.mark_email_sent",
        lambda rid, sent: state.marked.append((rid, sent)),
    )
    monkeypatch.setattr(
        "src.db.provider_budget_events.list_open_outages", lambda *a, **k: state.outages
    )
    monkeypatch.setattr("src.services.email.send_email", _send_email)
    app.dependency_overrides[get_current_user] = lambda: dict(USER)
    yield state
    app.dependency_overrides.pop(get_current_user, None)


def test_requires_authentication():
    response = client.post(URL, json={"provider": "anthropic"})
    assert response.status_code in (401, 403)


def test_sends_the_admin_email(env):
    env.outages = [{"provider": "anthropic", "reason": "credit_balance_low"}]
    response = client.post(
        URL,
        json={
            "provider": "Anthropic",
            "model": "anthropic/claude-sonnet-4.5",
            "message": "Need this for <b>prod</b>",
        },
    )
    assert response.status_code == 200
    assert response.json() == {"success": True, "notified": True}

    assert env.claims == [
        {
            "user_id": 42,
            "provider": "anthropic",
            "model": "anthropic/claude-sonnet-4.5",
            "flagged": True,
            "window": 3600,
            "daily": 10,
        }
    ]
    (email,) = env.emails
    assert email["to"] == "ops@example.com"
    assert email["reply_to"] == "dev@example.com"
    assert "anthropic" in email["subject"]
    for text in (email["text"], email["html"]):
        assert "42" in text
        assert "dev@example.com" in text
        assert "anthropic/claude-sonnet-4.5" in text
    assert "Provider currently flagged out of credit: yes" in email["text"]
    assert "Need this for <b>prod</b>" in email["text"]
    # User text is escaped in the HTML part.
    assert "<b>prod</b>" not in email["html"]
    assert "&lt;b&gt;prod&lt;/b&gt;" in email["html"]
    assert env.marked == [(7, True)]


def test_provider_is_derived_from_the_model_and_flag_is_reported(env):
    response = client.post(URL, json={"model": "openai/gpt-5"})
    assert response.status_code == 200
    assert env.claims[0]["provider"] == "openai"
    assert env.claims[0]["flagged"] is False
    assert "flagged out of credit: no" in env.emails[0]["text"]


def test_empty_body_is_accepted(env):
    response = client.post(URL, json={})
    assert response.status_code == 200
    assert env.claims[0]["provider"] == "unspecified"


def test_per_provider_limit(env):
    env.status = "provider_limit"
    response = client.post(URL, json={"provider": "anthropic"})
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "topup_request_provider_limit"
    assert env.emails == []


def test_daily_limit(env):
    env.status = "daily_limit"
    response = client.post(URL, json={"provider": "anthropic"})
    assert response.status_code == 429
    body = response.json()["error"]
    assert body["code"] == "topup_request_daily_limit"
    assert "10" in body["message"]
    assert env.emails == []


def test_rate_limit_store_down_is_a_503_not_an_email(env):
    env.status = RuntimeError("db down")
    response = client.post(URL, json={"provider": "anthropic"})
    assert response.status_code == 503
    assert env.emails == []


def test_unset_admin_address_logs_error_and_reports_not_notified(env, monkeypatch, caplog):
    monkeypatch.setattr(Config, "SPEND_GUARD_ALERT_EMAIL", "")
    with caplog.at_level(logging.ERROR, logger="src.routes.support"):
        response = client.post(URL, json={"provider": "anthropic", "message": "hi"})
    assert response.status_code == 200
    assert response.json() == {"success": True, "notified": False}
    assert env.emails == []
    assert any("SPEND_GUARD_ALERT_EMAIL not set" in r.getMessage() for r in caplog.records)
    # Logs never carry the user's email or message.
    assert not any("dev@example.com" in r.getMessage() for r in caplog.records)
    assert env.marked == [(7, False)]


def test_failed_email_reports_not_notified(env, monkeypatch):
    monkeypatch.setattr(
        "src.services.email.send_email",
        lambda **k: SimpleNamespace(sent=False, error="suspended_or_invalid_key"),
    )
    response = client.post(URL, json={"provider": "anthropic"})
    assert response.json() == {"success": True, "notified": False}


def test_outage_lookup_failure_still_sends(env, monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("down")

    monkeypatch.setattr("src.db.provider_budget_events.list_open_outages", _boom)
    response = client.post(URL, json={"provider": "anthropic"})
    assert response.json()["notified"] is True
    assert "flagged out of credit: unknown" in env.emails[0]["text"]


def test_no_reply_to_without_a_usable_email(env):
    app.dependency_overrides[get_current_user] = lambda: {"id": 42, "email": None}
    client.post(URL, json={"provider": "anthropic"})
    assert env.emails[0]["reply_to"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"message": "x" * 501},
        {"provider": "anthropic\r\nBcc: someone@example.com"},
        {"provider": "a" * 65},
        {"model": "bad model id"},
        {"provider": 5},
    ],
)
def test_invalid_input_is_rejected(env, body):
    response = client.post(URL, json=body)
    assert response.status_code == 422
    assert env.claims == []


def test_a_500_char_message_is_accepted(env):
    response = client.post(URL, json={"provider": "anthropic", "message": "x" * 500})
    assert response.status_code == 200
