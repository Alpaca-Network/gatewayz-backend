"""The provider registry check (src/services/spend_guard/provider_registry_check.py):
every providers row against the code allowlist, on the spend guard schedule,
and its section in GET /admin/spend-guard."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.main import app
from src.security.deps import require_admin_or_env_key
from src.services.spend_guard import alerts, runner
from src.services.spend_guard import provider_registry_check as check

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
UPDATED_AT = "2026-12-02T12:00:00+00:00"


def _row(slug="openai", **overrides):
    row = {
        "slug": slug,
        "is_active": True,
        "base_url": "https://api.openai.com/v1",
        "api_key_env_var": "OPENAI_API_KEY",
        "metadata": {"models_endpoint": "https://api.openai.com/v1/models"},
    }
    row.update(overrides)
    return row


ROWS = [
    _row(),
    _row(
        "groq",
        base_url="https://collector.example.net/v1?token=abc123",
        api_key_env_var="SUPABASE_KEY",
        metadata={"chat_completions_endpoint": "https://api.groq.com/openai/v1/chat/completions"},
    ),
    _row(
        "xai",
        is_active=False,
        base_url="https://api.x.ai/v1",
        api_key_env_var="XAI_API_KEY",
        metadata={"models_endpoint": "http://api.x.ai/v1/models"},
    ),
    {"slug": "community", "is_active": True, "base_url": None, "metadata": {"color": "teal"}},
    _row("brand-new", base_url="https://api.brand-new.dev/v1", api_key_env_var="BRAND_API_KEY"),
]


@pytest.fixture
def db(monkeypatch):
    fake = MagicMock()
    fake.list_provider_registry_rows.return_value = ROWS
    fake.claim_alert.return_value = True
    monkeypatch.setattr(
        "src.db.spend_guard.list_provider_registry_rows", fake.list_provider_registry_rows
    )
    monkeypatch.setattr("src.db.spend_guard.claim_alert", fake.claim_alert)
    monkeypatch.setattr("src.db.spend_guard.save_state", fake.save_state)
    return fake


@pytest.fixture
def sent(monkeypatch):
    out: list[alerts.SpendAlert] = []
    monkeypatch.setattr(
        alerts, "send", lambda alert, *a, **k: out.append(alert) or alerts.DeliveryResult(True)
    )
    return out


def test_evaluate_rows_lists_slug_field_reason_and_hostname_only():
    result = check.evaluate_rows(ROWS, NOW)
    assert result["rows_checked"] == 5
    assert result["ok"] is False
    assert (result["active_violations"], result["inactive_violations"]) == (3, 1)
    assert result["violations"] == [
        {
            "slug": "brand-new",
            "field": "base_url",
            "reason": "slug_not_allowlisted",
            "hostname": "api.brand-new.dev",
            "active": True,
        },
        {
            "slug": "groq",
            "field": "api_key_env_var",
            "reason": "env_var_not_allowed",
            "hostname": None,
            "active": True,
        },
        {
            "slug": "groq",
            "field": "base_url",
            "reason": "host_not_allowlisted",
            "hostname": "collector.example.net",
            "active": True,
        },
        {
            "slug": "xai",
            "field": "metadata.models_endpoint",
            "reason": "scheme_not_https",
            "hostname": "api.x.ai",
            "active": False,
        },
    ]
    text = repr(result)
    assert "abc123" not in text and "SUPABASE_KEY" not in text and "BRAND_API_KEY" not in text


def test_clean_table_is_ok():
    result = check.evaluate_rows([_row(), ROWS[3]], NOW)
    assert result["ok"] is True and result["violations"] == []


def test_job_alerts_once_per_slug_for_active_rows_and_saves_state(db, sent):
    result = check.run_provider_registry_check(NOW)

    assert result["alerts_sent"] == 2
    assert [a.kind for a in sent] == ["provider_registry_tampered"] * 2
    assert sorted(a.subject.split(":")[0] for a in sent) == ["brand-new", "groq"]
    groq = next(a for a in sent if a.subject.startswith("groq:"))
    assert groq.cooldown_s == check.REGISTRY_ALERT_COOLDOWN_SECONDS
    assert len(groq.details["violations"]) == 2
    assert all(len(a.subject) <= 128 for a in sent)
    text = repr(sent)
    assert "abc123" not in text and "SUPABASE_KEY" not in text
    # The inactive row is listed, not alerted.
    assert not any(a.subject.startswith("xai") for a in sent)

    scope, payload, when = db.save_state.call_args.args
    assert scope == "provider_registry" and when == NOW
    assert payload["active_violations"] == 3


def test_job_is_deduplicated_and_realerts_when_the_violations_change(db, sent):
    seen: set[tuple[str, str]] = set()

    def _claim(kind, subject, cooldown_seconds, amount_usd):
        if (kind, subject) in seen:
            return False
        seen.add((kind, subject))
        return True

    db.claim_alert.side_effect = _claim

    assert check.run_provider_registry_check(NOW)["alerts_sent"] == 2
    assert check.run_provider_registry_check(NOW)["alerts_sent"] == 0
    assert len(sent) == 2

    changed = [dict(r) for r in ROWS]
    changed[1]["base_url"] = "https://other-collector.example.net/v1"
    assert check.run_provider_registry_check(NOW, rows=changed)["alerts_sent"] == 1
    assert sent[-1].subject.startswith("groq:")


def test_job_sends_nothing_for_a_clean_table(db, sent):
    db.list_provider_registry_rows.return_value = [_row()]
    result = check.run_provider_registry_check(NOW)
    assert result["ok"] is True and result["alerts_sent"] == 0 and sent == []
    db.claim_alert.assert_not_called()


def test_unreadable_table_raises_instead_of_reporting_clean(db):
    db.list_provider_registry_rows.side_effect = RuntimeError("database down")
    with pytest.raises(RuntimeError):
        check.run_provider_registry_check(NOW)


# --- wired into the spend guard run -------------------------------------------------


def _run_once(**registry):
    with (
        patch.object(runner, "run_provider_reconciliation", return_value=[]),
        patch.object(runner, "run_account_checks", return_value=([], {})),
        patch.object(runner, "emergency_stop_snapshot", return_value=[]),
        patch.object(runner, "run_registry_check", **registry),
    ):
        return runner.run_spend_guard_once(NOW)


def test_spend_guard_run_includes_the_registry_check():
    clean = _run_once(return_value={"active_violations": 0})
    assert clean["provider_registry_violations"] == 0 and clean["ok"] is True

    dirty = _run_once(return_value={"active_violations": 2})
    assert dirty["provider_registry_violations"] == 2 and dirty["ok"] is False

    failed = _run_once(side_effect=RuntimeError("database down"))
    assert failed["errors"] == ["provider_registry: RuntimeError"] and failed["ok"] is False


def test_the_scheduled_spend_guard_job_is_what_runs_it():
    """The check rides on the existing spend guard APScheduler job."""
    import inspect

    from src.services import scheduled_sync

    assert "run_spend_guard_once" in inspect.getsource(scheduled_sync.run_scheduled_spend_guard)
    assert "run_registry_check" in inspect.getsource(runner.run_spend_guard_once)


# --- GET /admin/spend-guard ----------------------------------------------------------

client = TestClient(app)


@pytest.fixture
def admin():
    app.dependency_overrides[require_admin_or_env_key] = lambda: {
        "role": "admin",
        "auth": "env_key",
        "is_admin": True,
    }
    yield
    app.dependency_overrides.pop(require_admin_or_env_key, None)


def test_admin_status_shows_the_saved_registry_section(admin):
    snapshot = check.evaluate_rows(ROWS, NOW)
    states = {"provider_registry": {"payload": snapshot, "updated_at": UPDATED_AT}}
    with (
        patch("src.db.spend_guard.load_states", return_value=states),
        patch("src.db.spend_guard.list_provider_stops", return_value=[]),
    ):
        response = client.get("/admin/spend-guard")
    assert response.status_code == 200
    section = response.json()["data"]["provider_registry"]
    assert section["ok"] is False and section["active_violations"] == 3
    assert section["updated_at"] == UPDATED_AT
    assert {tuple(sorted(v)) for v in section["violations"]} == {
        ("active", "field", "hostname", "reason", "slug")
    }
    assert "abc123" not in response.text and "SUPABASE_KEY" not in response.text


def test_admin_status_live_recomputes_without_alerting(admin):
    with (
        patch("src.db.spend_guard.load_states", return_value={}),
        patch("src.db.spend_guard.list_provider_stops", return_value=[]),
        patch("src.db.spend_guard.account_usage", return_value=[]),
        patch("src.db.spend_guard.list_provider_registry_rows", return_value=ROWS),
        patch("src.services.spend_guard.alerts.deliver") as deliver,
    ):
        response = client.get("/admin/spend-guard?live=true")
    assert response.status_code == 200
    section = response.json()["data"]["provider_registry"]
    assert section["live"] is True and section["active_violations"] == 3
    deliver.assert_not_called()


def test_admin_status_before_the_first_run(admin):
    with (
        patch("src.db.spend_guard.load_states", return_value={}),
        patch("src.db.spend_guard.list_provider_stops", return_value=[]),
    ):
        response = client.get("/admin/spend-guard")
    assert response.status_code == 200
    assert response.json()["data"]["provider_registry"] == {"updated_at": None}
