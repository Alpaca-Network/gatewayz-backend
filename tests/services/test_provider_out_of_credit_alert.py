"""Admin alert when one of our provider accounts is out of credit.

src/services/provider_budget_alerts.py -> spend guard alert channel
(src/services/spend_guard/alerts.py): kind "provider_out_of_credit", one per provider
per hour (DB claim + in-process guard), fired from the background writer, never able
to break the request that detected it.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import src.services.provider_budget_alerts as alerts
from src.config import Config
from src.services.spend_guard import alerts as spend_alerts
from src.utils.errors import PROVIDER_BUDGET_REASONS

REAL_ANTHROPIC = (
    "Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', "
    "'message': 'Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits.'}}"
)


class FakeDedupe:
    """In-memory spend_guard_claim_alert: True once per (kind, subject)."""

    def __init__(self):
        self.claims: list[tuple] = []
        self.sent: set[tuple[str, str]] = set()

    def __call__(self, kind, subject, cooldown_seconds, amount_usd):
        self.claims.append((kind, subject, cooldown_seconds, amount_usd))
        if (kind, subject) in self.sent:
            return False
        self.sent.add((kind, subject))
        return True


@pytest.fixture
def channel(monkeypatch):
    """Synchronous writer, no durable write, fake dedupe, captured emails."""
    dedupe = FakeDedupe()
    emails: list[dict] = []

    def _send_email(**kwargs):
        emails.append(kwargs)
        return SimpleNamespace(sent=True, error=None)

    monkeypatch.setattr(Config, "SPEND_GUARD_ALERT_EMAIL", "ops@example.com")
    monkeypatch.setattr(alerts, "_submit", lambda fn, *args: fn(*args))
    monkeypatch.setattr("src.db.provider_budget_events.record_budget_event", lambda **_k: None)
    monkeypatch.setattr("src.db.spend_guard.claim_alert", dedupe)
    monkeypatch.setattr("src.services.email.send_email", _send_email)
    monkeypatch.setattr("sentry_sdk.capture_message", lambda *a, **k: None)
    return SimpleNamespace(dedupe=dedupe, emails=emails)


def _expire_flush_throttle():
    with alerts._lock:
        for entry in alerts._pending.values():
            entry.last_flush_at = 0.0


def test_a_classified_budget_error_alerts_admins_once(channel):
    assert alerts.record_provider_budget_error("anthropic", "claude-sonnet-5", REAL_ANTHROPIC)

    assert len(channel.emails) == 1
    email = channel.emails[0]
    assert email["to"] == "ops@example.com"
    assert "anthropic" in email["subject"]
    assert "credit_balance_low" in email["text"]
    assert "claude-sonnet-5" in email["text"]
    # Never upstream text.
    assert "Plans & Billing" not in email["text"]
    kind, subject, cooldown, _amount = channel.dedupe.claims[0]
    assert (kind, subject) == ("provider_out_of_credit", "anthropic")
    assert cooldown == 3600

    # The outage keeps failing requests: more flushes, no more emails.
    for _ in range(3):
        _expire_flush_throttle()
        alerts.record_provider_budget_error("anthropic", "claude-sonnet-5", REAL_ANTHROPIC)
    assert len(channel.emails) == 1


def test_the_db_claim_dedupes_across_replicas(channel):
    alerts.record_provider_budget_error("anthropic", "m", REAL_ANTHROPIC)
    # Another replica: no in-process memory, same database.
    alerts._reset_state_for_tests()
    alerts.record_provider_budget_error("anthropic", "m", REAL_ANTHROPIC)
    assert len(channel.emails) == 1
    assert len(channel.dedupe.claims) == 2


def test_each_provider_alerts_separately(channel):
    alerts.record_provider_budget_error("anthropic", "m", REAL_ANTHROPIC)
    alerts.record_provider_budget_error("openrouter", "m", "Error code: 402 - weekly limit")
    assert sorted(c[1] for c in channel.dedupe.claims) == ["anthropic", "openrouter"]
    assert len(channel.emails) == 2


@pytest.mark.parametrize("reason", PROVIDER_BUDGET_REASONS)
def test_every_budget_reason_alerts(channel, reason):
    assert alerts.alert_out_of_credit("xai", reason, "grok-4") is True
    assert reason in channel.emails[0]["text"]


def test_the_alert_fires_even_when_the_durable_write_fails(channel, monkeypatch):
    def _boom(**_k):
        raise RuntimeError("table missing")

    monkeypatch.setattr("src.db.provider_budget_events.record_budget_event", _boom)
    alerts.record_provider_budget_error("anthropic", "m", REAL_ANTHROPIC)
    assert len(channel.emails) == 1


def test_a_failing_alert_channel_never_reaches_the_request(channel, monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("alerting is down")

    monkeypatch.setattr(spend_alerts, "deliver", _boom)
    # No exception, and the occurrence still counts.
    assert alerts.record_provider_budget_error("anthropic", "m", REAL_ANTHROPIC) is True
    assert channel.emails == []
    # Not marked as alerted, so the next flush tries again.
    assert "anthropic" not in alerts._alerted_at


def test_a_failing_email_does_not_raise(channel, monkeypatch):
    def _boom(**_k):
        raise RuntimeError("resend down")

    monkeypatch.setattr("src.services.email.send_email", _boom)
    assert alerts.alert_out_of_credit("anthropic", "credit_balance_low", "m") is True


def test_unset_alert_email_falls_back_to_ops_recipients(channel, monkeypatch):
    monkeypatch.setattr(Config, "SPEND_GUARD_ALERT_EMAIL", "")
    fallback = []
    monkeypatch.setattr(
        "src.services.provider_alerting.alert_provider_budget_exhausted",
        lambda provider, reason, model: fallback.append((provider, reason, model)),
    )
    alerts.alert_out_of_credit("anthropic", "credit_balance_low", "m")
    assert channel.emails == []
    assert fallback == [("anthropic", "credit_balance_low", "m")]


def test_configured_alert_email_does_not_double_send_through_ops(channel, monkeypatch):
    fallback = []
    monkeypatch.setattr(
        "src.services.provider_alerting.alert_provider_budget_exhausted",
        lambda *a: fallback.append(a),
    )
    alerts.alert_out_of_credit("anthropic", "credit_balance_low", "m")
    assert len(channel.emails) == 1
    assert fallback == []


def test_forget_alert_rearms_this_replica(channel):
    alerts.alert_out_of_credit("anthropic", "credit_balance_low", "m")
    alerts.alert_out_of_credit("anthropic", "credit_balance_low", "m")
    assert len(channel.dedupe.claims) == 1  # in-process guard skipped the second claim
    alerts.forget_alert("anthropic")
    channel.dedupe.sent.clear()  # the admin clear also drops the DB dedupe row
    alerts.alert_out_of_credit("anthropic", "credit_balance_low", "m")
    assert len(channel.emails) == 2


def test_the_alert_runs_on_the_background_writer_not_the_request(monkeypatch):
    # With the default (stubbed) _submit nothing runs inline: detection only queues.
    called = []
    monkeypatch.setattr(alerts, "alert_out_of_credit", lambda *a, **k: called.append(a))
    queued = []
    monkeypatch.setattr(alerts, "_submit", lambda fn, *args: queued.append((fn, args)))
    alerts.record_provider_budget_error("anthropic", "m", REAL_ANTHROPIC)
    assert called == []
    assert queued and queued[0][0] is alerts._flush


def test_spend_alert_cooldown_override_reaches_the_claim():
    seen = []
    alert = spend_alerts.SpendAlert(
        kind="provider_out_of_credit", subject="x", title="t", amount_usd=None, cooldown_s=60
    )
    spend_alerts.claim(alert, lambda *a: seen.append(a) or True)
    assert seen[0][2] == 60
    default = spend_alerts.SpendAlert(kind="k", subject="x", title="t", amount_usd=None)
    spend_alerts.claim(default, lambda *a: seen.append(a) or True)
    assert seen[1][2] == spend_alerts.cooldown_seconds()


def test_send_passes_reply_to_only_when_given(monkeypatch):
    monkeypatch.setattr(Config, "SPEND_GUARD_ALERT_EMAIL", "ops@example.com")
    monkeypatch.setattr("sentry_sdk.capture_message", lambda *a, **k: None)
    calls = []

    def _send(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(sent=True, error=None)

    alert = spend_alerts.SpendAlert(kind="k", subject="s", title="t", amount_usd=None)
    spend_alerts.send(alert, _send)
    spend_alerts.send(alert, _send, reply_to="user@example.com")
    assert "reply_to" not in calls[0]
    assert calls[1]["reply_to"] == "user@example.com"
