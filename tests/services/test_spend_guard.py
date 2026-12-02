"""Spend guard: provider reconciliation, unbacked usage, alerts, auto-suspend.

Provider APIs and the database are mocked; no network, no Supabase.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

import src.db.spend_guard  # noqa: F401 - patched as an attribute of src.db below
from src.config import Config
from src.services.spend_guard import alerts, runner
from src.services.spend_guard.detectors import (
    FINDING_ALERT,
    FINDING_ERROR,
    FINDING_OK,
    FINDING_UNVERIFIABLE,
    evaluate_accounts,
    parse_exempt_ids,
    reconcile_provider,
)
from src.services.spend_guard.provider_costs import (
    STATUS_ERROR,
    STATUS_REPORTED,
    STATUS_UNVERIFIABLE,
    AnthropicCostFetcher,
    CostWindow,
    OpenAICostFetcher,
    ProviderCostReport,
    fetch_report,
)

NOW = datetime(2026, 12, 1, 12, 37, tzinfo=UTC)
FAKE_ADMIN_KEY = "test-admin-key-not-real"


class FakeHttp:
    """Records calls; answers each with the next queued (status, body)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers, params):
        self.calls.append({"url": url, "headers": headers, "params": dict(params)})
        status, body = self.responses.pop(0)
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))


def _anthropic_body(cents: str, refreshed: str | None = None, **extra):
    return {
        "data": [
            {
                "starting_at": "x",
                "ending_at": "y",
                "group": {},
                "cost": {"currency": "USD", "amount": cents, "list_amount": cents},
            }
        ],
        "has_more": False,
        "next_page": None,
        "data_refreshed_at": refreshed,
        **extra,
    }


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setattr(Config, "PRICING_MARKUP", 1.25)
    monkeypatch.setattr(Config, "SPEND_GUARD_GAP_USD", 5.0)
    monkeypatch.setattr(Config, "SPEND_GUARD_UNBACKED_USD", 5.0)
    monkeypatch.setattr(Config, "SPEND_GUARD_UNBILLED_MIN_USD", 0.01)
    monkeypatch.setattr(Config, "SPEND_GUARD_DEDUPE_HOURS", 6.0)
    monkeypatch.setattr(Config, "SPEND_GUARD_EXEMPT_USER_IDS", "")
    monkeypatch.setattr(Config, "SPEND_GUARD_AUTO_SUSPEND", False)
    monkeypatch.setattr(Config, "SPEND_GUARD_ALERT_EMAIL", None)
    return Config


# --------------------------------------------------------------------------- fetchers


class TestAnthropicFetcher:
    def test_no_key_is_unverifiable_not_ok(self):
        report = AnthropicCostFetcher(None).fetch(NOW)
        assert report.status == STATUS_UNVERIFIABLE
        assert "ANTHROPIC_ADMIN_KEY" in report.reason
        finding = reconcile_provider(report, {}, 1.25, 5.0)
        assert finding.status == FINDING_UNVERIFIABLE
        assert finding.status != FINDING_OK

    def test_amounts_are_cents_and_windows_fresh(self):
        # Data refreshed after the hour boundary: no re-query, windows end at 12:00.
        http = FakeHttp(
            [
                (200, _anthropic_body("12345.500000", "2026-12-01T12:20:00Z")),
                (200, _anthropic_body("700.000000", "2026-12-01T12:20:00Z")),
            ]
        )
        report = AnthropicCostFetcher(FAKE_ADMIN_KEY, http).fetch(NOW)
        assert report.status == STATUS_REPORTED
        day = next(w for w in report.windows if w.label == "24h")
        hour = next(w for w in report.windows if w.label == "1h")
        assert day.provider_usd == pytest.approx(123.455)
        assert hour.provider_usd == pytest.approx(7.0)
        assert day.end == datetime(2026, 12, 1, 12, tzinfo=UTC)
        assert hour.start == datetime(2026, 12, 1, 11, tzinfo=UTC)
        first = http.calls[0]
        assert first["url"].endswith("/v1/organizations/analytics/cost")
        assert first["headers"]["x-api-key"] == FAKE_ADMIN_KEY
        assert first["headers"]["anthropic-beta"] == "analytics-usage-cost-2026-08-24"
        assert first["params"]["starting_at"] == "2026-11-30T12:00:00Z"
        assert first["params"]["ending_at"] == "2026-12-01T12:00:00Z"
        assert "time_bucket_width" not in first["params"]

    def test_lagging_data_moves_windows_back(self):
        http = FakeHttp(
            [
                (200, _anthropic_body("100.000000", "2026-12-01T08:45:00Z")),
                (200, _anthropic_body("90000.000000", "2026-12-01T08:45:00Z")),
                (200, _anthropic_body("600.000000", "2026-12-01T08:45:00Z")),
            ]
        )
        report = AnthropicCostFetcher(FAKE_ADMIN_KEY, http).fetch(NOW)
        day = next(w for w in report.windows if w.label == "24h")
        assert day.end == datetime(2026, 12, 1, 8, tzinfo=UTC)
        assert day.provider_usd == pytest.approx(900.0)
        assert http.calls[1]["params"]["ending_at"] == "2026-12-01T08:00:00Z"
        assert http.calls[2]["params"]["starting_at"] == "2026-12-01T07:00:00Z"

    def test_pagination_sums_every_page(self):
        page1 = _anthropic_body("1000.000000", "2026-12-01T12:10:00Z")
        page1.update(has_more=True, next_page="page_abc")
        http = FakeHttp(
            [
                (200, page1),
                (200, _anthropic_body("500.000000", "2026-12-01T12:10:00Z")),
                (200, _anthropic_body("0.000000", "2026-12-01T12:10:00Z")),
            ]
        )
        report = AnthropicCostFetcher(FAKE_ADMIN_KEY, http).fetch(NOW)
        assert next(w for w in report.windows if w.label == "24h").provider_usd == 15.0
        assert http.calls[1]["params"]["page"] == "page_abc"

    def test_rejected_key_is_error_without_leaking_key(self):
        http = FakeHttp([(401, {"error": {"message": f"bad key {FAKE_ADMIN_KEY}"}})])
        report = fetch_report(AnthropicCostFetcher(FAKE_ADMIN_KEY, http), NOW)
        assert report.status == STATUS_ERROR
        assert "401" in report.reason
        assert FAKE_ADMIN_KEY not in report.reason
        assert reconcile_provider(report, {}, 1.25, 5.0).status == FINDING_ERROR

    def test_unknown_shape_is_error_not_zero(self):
        http = FakeHttp([(200, {"data": [{"cost": {"value": 5}}], "has_more": False})])
        report = fetch_report(AnthropicCostFetcher(FAKE_ADMIN_KEY, http), NOW)
        assert report.status == STATUS_ERROR


class TestOpenAIFetcher:
    def test_no_key_is_unverifiable(self):
        assert OpenAICostFetcher(None).fetch(NOW).status == STATUS_UNVERIFIABLE

    def test_sums_daily_buckets_in_dollars(self):
        body = {
            "object": "page",
            "data": [
                {
                    "object": "bucket",
                    "start_time": 1764460800,
                    "end_time": 1764547200,
                    "results": [
                        {
                            "object": "organization.costs.result",
                            "amount": {"value": 12.5, "currency": "usd"},
                            "line_item": None,
                            "project_id": None,
                        }
                    ],
                },
                {"object": "bucket", "start_time": 1, "end_time": 2, "results": []},
            ],
            "has_more": False,
            "next_page": None,
        }
        http = FakeHttp([(200, body)])
        report = OpenAICostFetcher(FAKE_ADMIN_KEY, http).fetch(NOW)
        assert report.status == STATUS_REPORTED
        (window,) = report.windows
        assert window.provider_usd == 12.5
        assert window.start == datetime(2026, 11, 30, tzinfo=UTC)
        assert window.end == NOW
        call = http.calls[0]
        assert call["url"] == "https://api.openai.com/v1/organization/costs"
        assert call["headers"]["Authorization"] == f"Bearer {FAKE_ADMIN_KEY}"
        assert call["params"]["bucket_width"] == "1d"
        assert call["params"]["start_time"] == str(int(window.start.timestamp()))

    def test_non_usd_is_error(self):
        body = {
            "data": [{"results": [{"amount": {"value": 1, "currency": "eur"}}]}],
            "has_more": False,
        }
        report = fetch_report(OpenAICostFetcher(FAKE_ADMIN_KEY, FakeHttp([(200, body)])), NOW)
        assert report.status == STATUS_ERROR


# --------------------------------------------------------------------------- reconciliation


def _report(provider_usd_1h, provider_usd_24h):
    end = datetime(2026, 12, 1, 12, tzinfo=UTC)
    return ProviderCostReport(
        provider="anthropic",
        status=STATUS_REPORTED,
        windows=[
            CostWindow("1h", end - timedelta(hours=1), end, provider_usd_1h),
            CostWindow("24h", end - timedelta(hours=24), end, provider_usd_24h),
        ],
    )


class TestReconcile:
    def test_under_threshold_is_ok(self):
        # 24h: provider $100, Gatewayz billed $122.5 -> $98 provider cost, gap $2.
        finding = reconcile_provider(_report(1.0, 100.0), {"1h": 1.25, "24h": 122.5}, 1.25, 5.0)
        assert finding.status == FINDING_OK
        day = next(w for w in finding.windows if w.label == "24h")
        assert day.gatewayz_provider_cost_usd == pytest.approx(98.0)
        assert day.gap_usd == pytest.approx(2.0)

    def test_gap_over_threshold_alerts(self):
        # The incident shape: provider ~$100/day, Gatewayz ~$7/day recorded.
        finding = reconcile_provider(_report(4.0, 100.0), {"1h": 0.0, "24h": 8.75}, 1.25, 5.0)
        assert finding.status == FINDING_ALERT
        assert finding.worst_gap_usd == pytest.approx(93.0)

    def test_threshold_is_exclusive(self):
        finding = reconcile_provider(_report(0.0, 5.0), {"1h": 0.0, "24h": 0.0}, 1.25, 5.0)
        assert finding.status == FINDING_OK

    def test_gatewayz_side_unreadable_is_error(self):
        finding = reconcile_provider(_report(1.0, 1.0), None, 1.25, 5.0)
        assert finding.status == FINDING_ERROR


# --------------------------------------------------------------------------- accounts


def _row(user_id, **kw):
    base = {
        "user_id": user_id,
        "charged_usd": 0,
        "uncharged_served_usd": 0,
        "uncharged_served_count": 0,
        "shortfall_usd": 0,
        "shortfall_count": 0,
        "usage_before_usd": 0,
        "paid_usd": 0,
    }
    base.update(kw)
    return base


class TestEvaluateAccounts:
    def test_granted_credit_usage_is_unbacked(self):
        (f,) = evaluate_accounts([_row(1, charged_usd=12)], 1.25, 5.0, 0.01, frozenset())
        assert f.unbacked_usd == 12
        assert f.unbacked_alert is True
        assert f.unbilled_alert is False
        assert f.provider_cost_estimate_usd == pytest.approx(9.6)

    def test_paid_money_covers_usage(self):
        (f,) = evaluate_accounts(
            [_row(1, charged_usd=12, paid_usd=50, usage_before_usd=30)],
            1.25,
            5.0,
            0.01,
            frozenset(),
        )
        assert f.paid_cover_usd == 20
        assert f.unbacked_usd == 0
        assert f.unbacked_alert is False

    def test_paid_money_used_up_before_window(self):
        (f,) = evaluate_accounts(
            [_row(1, charged_usd=10, paid_usd=20, usage_before_usd=18)],
            1.25,
            5.0,
            0.01,
            frozenset(),
        )
        assert f.unbacked_usd == 8
        assert f.unbacked_alert is True

    def test_threshold(self):
        (f,) = evaluate_accounts([_row(1, charged_usd=5)], 1.25, 5.0, 0.01, frozenset())
        assert f.unbacked_alert is False
        (g,) = evaluate_accounts([_row(1, charged_usd=5.01)], 1.25, 5.0, 0.01, frozenset())
        assert g.unbacked_alert is True

    def test_uncharged_and_shortfall_count_as_usage_and_unbilled(self):
        (f,) = evaluate_accounts(
            [
                _row(
                    1,
                    charged_usd=1,
                    uncharged_served_usd=3,
                    uncharged_served_count=7,
                    shortfall_usd=2,
                    shortfall_count=1,
                    paid_usd=100,
                )
            ],
            1.25,
            5.0,
            0.01,
            frozenset(),
        )
        assert f.usage_usd == 6
        assert f.unbilled_usd == 5
        assert f.unbilled_alert is True
        assert f.unbacked_alert is False

    def test_exempt_accounts_never_alert(self):
        (f,) = evaluate_accounts(
            [_row(7, charged_usd=500, uncharged_served_usd=50)],
            1.25,
            5.0,
            0.01,
            parse_exempt_ids("7, 8"),
        )
        assert f.exempt is True
        assert f.unbacked_alert is False and f.unbilled_alert is False

    def test_parse_exempt_ids_ignores_junk_and_is_empty_by_default(self):
        assert parse_exempt_ids("") == frozenset()
        assert parse_exempt_ids(None) == frozenset()
        assert parse_exempt_ids("1, x, 2,,") == frozenset({1, 2})

    def test_sorted_most_unbacked_first(self):
        findings = evaluate_accounts(
            [_row(1, charged_usd=6), _row(2, charged_usd=60), _row(3, charged_usd=1)],
            1.25,
            5.0,
            0.01,
            frozenset(),
        )
        assert [f.user_id for f in findings] == [2, 1, 3]


# --------------------------------------------------------------------------- alerts


def _alert():
    return alerts.SpendAlert(
        kind=alerts.KIND_UNBACKED,
        subject="user:1",
        title="account 1: $12.00 of usage in 24h not backed by paid money",
        amount_usd=12.0,
        lines=["line <b>1</b>"],
    )


class TestAlerts:
    def test_deduped_alert_is_not_sent(self, cfg):
        send_email = MagicMock()
        cfg.SPEND_GUARD_ALERT_EMAIL = "ops@example.com"
        result = alerts.deliver(_alert(), claim_fn=lambda *a: False, send_email_fn=send_email)
        assert result.deduped is True and result.claimed is False
        send_email.assert_not_called()

    def test_claim_uses_six_hour_cooldown(self, cfg):
        claim_fn = MagicMock(return_value=True)
        alerts.deliver(_alert(), claim_fn=claim_fn, send_email_fn=MagicMock())
        kind, subject, cooldown, amount = claim_fn.call_args.args
        assert (kind, subject, cooldown, amount) == ("unbacked_usage", "user:1", 21600, 12.0)

    def test_claim_failure_fails_open(self, cfg):
        def broken(*_a):
            raise RuntimeError("db down")

        cfg.SPEND_GUARD_ALERT_EMAIL = "ops@example.com"
        send_email = MagicMock(return_value=SimpleNamespace(sent=True, error=None))
        result = alerts.deliver(_alert(), claim_fn=broken, send_email_fn=send_email)
        assert result.emailed is True
        send_email.assert_called_once()

    def test_no_recipient_logs_error_only(self, cfg, caplog):
        send_email = MagicMock()
        with caplog.at_level("ERROR"):
            result = alerts.deliver(_alert(), claim_fn=lambda *a: True, send_email_fn=send_email)
        send_email.assert_not_called()
        assert result.emailed is False and result.email_error == "not_configured"
        assert any(r.getMessage().startswith("SPEND_GUARD_ALERT {") for r in caplog.records)
        assert any("SPEND_GUARD_ALERT_EMAIL not set" in r.getMessage() for r in caplog.records)

    def test_email_sent_and_escaped(self, cfg):
        cfg.SPEND_GUARD_ALERT_EMAIL = "ops@example.com"
        send_email = MagicMock(return_value=SimpleNamespace(sent=True, error=None))
        with patch("sentry_sdk.capture_message") as capture:
            result = alerts.deliver(_alert(), claim_fn=lambda *a: True, send_email_fn=send_email)
        assert result.emailed is True
        kwargs = send_email.call_args.kwargs
        assert kwargs["to"] == "ops@example.com"
        assert kwargs["subject"].startswith("[Gatewayz spend guard]")
        assert "&lt;b&gt;1&lt;/b&gt;" in kwargs["html"]
        capture.assert_called_once()


# --------------------------------------------------------------------------- runner


class _Fetcher:
    def __init__(self, slug, report):
        self.slug = slug
        self.source = "fake"
        self._report = report

    def fetch(self, now):
        return self._report


class TestRunnerProviders:
    def test_gap_alerts_and_unverifiable_listed(self, cfg):
        report = _report(4.0, 100.0)
        no_key = ProviderCostReport(
            provider="openai", status=STATUS_UNVERIFIABLE, reason="OPENAI_ADMIN_KEY not set"
        )
        recorded = {"anthropic": {"billed_usd": 8.75, "requests": 3}}
        recorded_24h = {**recorded, "brand-new-provider": {"billed_usd": 2.0, "requests": 1}}
        db = MagicMock()
        db.provider_recorded_cost.side_effect = [recorded, recorded, recorded_24h]
        with (
            patch("src.db.spend_guard", db),
            patch.object(runner.alerts, "deliver") as deliver,
        ):
            findings = runner.run_provider_reconciliation(
                NOW, [_Fetcher("anthropic", report), _Fetcher("openai", no_key)]
            )
        by = {f.provider: f for f in findings}
        assert by["anthropic"].status == FINDING_ALERT
        assert by["openai"].status == FINDING_UNVERIFIABLE
        assert by["brand-new-provider"].status == FINDING_UNVERIFIABLE
        assert by["brand-new-provider"].gatewayz_billed_24h_usd == 2.0
        assert by["groq"].status == FINDING_UNVERIFIABLE
        assert not any(f.status == FINDING_OK for f in findings if f.provider != "anthropic")
        (call,) = deliver.call_args_list
        assert call.args[0].kind == alerts.KIND_PROVIDER_GAP
        assert call.args[0].subject == "anthropic"

    def test_db_failure_is_error_not_ok(self, cfg):
        db = MagicMock()
        db.provider_recorded_cost.side_effect = RuntimeError("db down")
        with patch("src.db.spend_guard", db), patch.object(runner.alerts, "deliver") as deliver:
            findings = runner.run_provider_reconciliation(
                NOW, [_Fetcher("anthropic", _report(1.0, 1.0))]
            )
        assert findings[0].status == FINDING_ERROR
        assert deliver.call_args.args[0].kind == alerts.KIND_PROVIDER_ERROR

    def test_unverifiable_is_not_alerted(self, cfg):
        no_key = ProviderCostReport(provider="anthropic", status=STATUS_UNVERIFIABLE)
        db = MagicMock()
        db.provider_recorded_cost.return_value = {}
        with patch("src.db.spend_guard", db), patch.object(runner.alerts, "deliver") as deliver:
            runner.run_provider_reconciliation(NOW, [_Fetcher("anthropic", no_key)])
        deliver.assert_not_called()


class TestRunnerAccounts:
    def _run(self, cfg, rows, claim=True):
        db = MagicMock()
        db.account_usage.return_value = rows
        db.claim_alert.return_value = claim
        db.suspend_account_keys.return_value = {
            "keys": [{"id": 11, "key_name": "prod"}],
            "revoked": 1,
        }
        send_email = MagicMock(return_value=SimpleNamespace(sent=True, error=None))
        with (
            patch("src.db.spend_guard", db),
            patch("src.services.email.send_email", send_email),
            patch("sentry_sdk.capture_message"),
        ):
            findings, counts = runner.run_account_checks(NOW)
        return db, send_email, findings, counts

    def test_auto_suspend_off_by_default(self, cfg):
        cfg.SPEND_GUARD_ALERT_EMAIL = "ops@example.com"
        db, send_email, _, counts = self._run(cfg, [_row(1, charged_usd=50)])
        db.suspend_account_keys.assert_not_called()
        assert counts["accounts_over_unbacked"] == 1
        assert counts["account_alerts_sent"] == 1
        assert counts["suspended"] == 0
        start, end = db.account_usage.call_args.args
        assert end == NOW - timedelta(minutes=5)
        assert end - start == timedelta(hours=24)

    def test_auto_suspend_on_deactivates_and_reports_keys(self, cfg):
        cfg.SPEND_GUARD_AUTO_SUSPEND = True
        cfg.SPEND_GUARD_ALERT_EMAIL = "ops@example.com"
        db, send_email, _, counts = self._run(cfg, [_row(1, charged_usd=50)])
        db.suspend_account_keys.assert_called_once_with(1)
        assert counts["suspended"] == 1
        text = send_email.call_args.kwargs["text"]
        assert "Auto-suspend done: 1 of 1 active API keys deactivated (#11 prod)" in text

    def test_auto_suspend_skips_exempt_and_under_threshold(self, cfg):
        cfg.SPEND_GUARD_AUTO_SUSPEND = True
        cfg.SPEND_GUARD_EXEMPT_USER_IDS = "1"
        db, _, _, counts = self._run(cfg, [_row(1, charged_usd=500), _row(2, charged_usd=4)])
        db.suspend_account_keys.assert_not_called()
        db.claim_alert.assert_not_called()
        assert counts["accounts_over_unbacked"] == 0

    def test_deduped_alert_does_not_suspend(self, cfg):
        cfg.SPEND_GUARD_AUTO_SUSPEND = True
        db, send_email, _, counts = self._run(cfg, [_row(1, charged_usd=50)], claim=False)
        db.suspend_account_keys.assert_not_called()
        send_email.assert_not_called()
        assert counts["accounts_over_unbacked"] == 1
        assert counts["account_alerts_sent"] == 0

    def test_unbilled_usage_alerts_separately(self, cfg):
        db, _, _, counts = self._run(
            cfg, [_row(3, charged_usd=1, uncharged_served_usd=0.5, paid_usd=100)]
        )
        kinds = [c.args[0] for c in db.claim_alert.call_args_list]
        assert kinds == [alerts.KIND_UNBILLED]
        assert counts["accounts_with_unbilled"] == 1


def test_run_once_is_not_ok_when_unverifiable_only_and_reports_errors(cfg):
    with (
        patch.object(runner, "run_provider_reconciliation", side_effect=RuntimeError("x")),
        patch.object(runner, "run_account_checks", return_value=([], {})),
        patch.object(runner, "run_registry_check", return_value={"active_violations": 0}),
    ):
        summary = runner.run_spend_guard_once(NOW)
    assert summary["ok"] is False
    assert summary["errors"] == ["providers: RuntimeError"]
