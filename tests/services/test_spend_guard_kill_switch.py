"""Spend guard kill switch: triggers, provider key disabling, emergency stop.

Provider admin APIs and the database are mocked; no network, no Supabase.
Every key below is a fake built at runtime.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

import src.db.spend_guard  # noqa: F401 - patched as an attribute of src.db below
from src.config import Config
from src.services.spend_guard import alerts, emergency_stop, kill_switch, provider_keys, runner
from src.services.spend_guard.detectors import FINDING_ALERT, reconcile_provider
from src.services.spend_guard.provider_costs import (
    STATUS_ERROR,
    STATUS_REPORTED,
    STATUS_UNVERIFIABLE,
    CostWindow,
    OpenAICostFetcher,
    ProviderCostReport,
)

NOW = datetime(2026, 12, 1, 12, 37, tzinfo=UTC)
# Fake keys, assembled so no secret-like literal sits in the source.
ANTHROPIC_KEY = "-".join(["sk", "ant", "api03", "FAKEFAKEFAKE" * 4, "zz9Q"])
ANTHROPIC_HINT = ANTHROPIC_KEY[:16] + "..." + ANTHROPIC_KEY[-4:]
OPENAI_KEY = "-".join(["sk", "proj", "FAKEFAKEFAKE" * 4 + "Wx7k"])
OPENAI_REDACTED = OPENAI_KEY[:8] + "..." + OPENAI_KEY[-4:]
ADMIN_KEY = "fake-admin-key-" + "0" * 12


def _other_hint(tag: str) -> str:
    """A hint for some other key in the organization (same prefix shape)."""
    return ANTHROPIC_KEY[:13] + tag * 3 + "..." + tag * 4


@pytest.fixture(autouse=True)
def _clean_stops():
    emergency_stop._reset_for_tests()
    yield
    emergency_stop._reset_for_tests()


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setattr(Config, "PRICING_MARKUP", 1.25)
    monkeypatch.setattr(Config, "SPEND_GUARD_GAP_USD", 5.0)
    monkeypatch.setattr(Config, "SPEND_GUARD_DEDUPE_HOURS", 6.0)
    monkeypatch.setattr(Config, "SPEND_GUARD_ALERT_EMAIL", None)
    monkeypatch.setattr(Config, "SPEND_GUARD_KILL_SWITCH", False)
    monkeypatch.setattr(Config, "SPEND_GUARD_KILL_GAP_USD", 10.0)
    monkeypatch.setattr(Config, "SPEND_GUARD_KILL_REARM_HOURS", 24.0)
    monkeypatch.setattr(Config, "SPEND_GUARD_DAILY_CEILING_ANTHROPIC_USD", None)
    monkeypatch.setattr(Config, "SPEND_GUARD_DAILY_CEILING_OPENAI_USD", None)
    monkeypatch.setattr(Config, "ANTHROPIC_API_KEY", ANTHROPIC_KEY)
    monkeypatch.setattr(Config, "OPENAI_API_KEY", OPENAI_KEY)
    monkeypatch.setattr(Config, "ANTHROPIC_ADMIN_KEY", ADMIN_KEY)
    monkeypatch.setattr(Config, "OPENAI_ADMIN_KEY", ADMIN_KEY)
    monkeypatch.setattr(Config, "SPEND_GUARD_ANTHROPIC_KEY_ID", None)
    monkeypatch.setattr(Config, "SPEND_GUARD_OPENAI_PROJECT_ID", "proj_fake")
    monkeypatch.setattr(Config, "SPEND_GUARD_OPENAI_KEY_ID", None)
    return Config


class FakeHttp:
    """Records calls; answers each with the next queued (status, body)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        status, body = self.responses.pop(0)
        return httpx.Response(status, json=body, request=httpx.Request(method, url))


def _anthropic_keys(*keys, has_more=False):
    return {"data": list(keys), "has_more": has_more, "last_id": keys[-1]["id"] if keys else None}


def _akey(key_id, hint, status="active", name="gatewayz-prod"):
    return {
        "id": key_id,
        "type": "api_key",
        "name": name,
        "status": status,
        "partial_key_hint": hint,
        "workspace_id": None,
    }


def _report(gap_24h: float, day_usd: float | None = None, status=STATUS_REPORTED):
    end = datetime(2026, 12, 1, 12, tzinfo=UTC)
    return ProviderCostReport(
        provider="anthropic",
        status=status,
        day_usd=day_usd,
        windows=[
            CostWindow("1h", end - timedelta(hours=1), end, 0.0),
            CostWindow("24h", end - timedelta(hours=24), end, gap_24h),
        ],
    )


def _finding(report):
    # Gatewayz recorded nothing, so the gap equals the provider-reported spend.
    return reconcile_provider(report, {"1h": 0.0, "24h": 0.0}, 1.25, 5.0)


# --------------------------------------------------------------------------- hint matching


class TestHintMatches:
    def test_prefix_and_suffix(self):
        assert provider_keys.hint_matches(ANTHROPIC_HINT, ANTHROPIC_KEY)
        assert provider_keys.hint_matches(OPENAI_REDACTED, OPENAI_KEY)

    def test_rejects_other_key_and_short_or_malformed_hints(self):
        assert not provider_keys.hint_matches(ANTHROPIC_HINT, OPENAI_KEY)
        assert not provider_keys.hint_matches("sk-...Q", ANTHROPIC_KEY)
        assert not provider_keys.hint_matches(ANTHROPIC_KEY, ANTHROPIC_KEY)
        assert not provider_keys.hint_matches(None, ANTHROPIC_KEY)
        assert not provider_keys.hint_matches(ANTHROPIC_HINT, None)


# --------------------------------------------------------------------------- anthropic


class TestAnthropicDisabler:
    def _disabler(self, http, key_id=None, inference_key=ANTHROPIC_KEY, admin=ADMIN_KEY):
        return provider_keys.AnthropicKeyDisabler(admin, inference_key, key_id, http)

    def test_matches_by_hint_and_deactivates(self):
        other = _akey("apikey_other", _other_hint("Z"))
        mine = _akey("apikey_mine", ANTHROPIC_HINT)
        http = FakeHttp(
            [
                (200, _anthropic_keys(other, mine)),
                (200, {**mine, "status": "inactive"}),
            ]
        )
        result = self._disabler(http).disable()
        assert result.ok and result.action == provider_keys.ACTION_DEACTIVATED
        assert result.key_id == "apikey_mine" and result.key_name == "gatewayz-prod"
        list_call, update_call = http.calls
        assert list_call["method"] == "GET"
        assert list_call["url"] == "https://api.anthropic.com/v1/organizations/api_keys"
        assert list_call["headers"]["x-api-key"] == ADMIN_KEY
        assert list_call["headers"]["anthropic-version"] == "2023-06-01"
        assert update_call["method"] == "POST"
        assert update_call["url"].endswith("/v1/organizations/api_keys/apikey_mine")
        assert update_call["json"] == {"status": "inactive"}

    def test_follows_pagination(self):
        page1 = _anthropic_keys(_akey("apikey_a", _other_hint("A")), has_more=True)
        page2 = _anthropic_keys(_akey("apikey_mine", ANTHROPIC_HINT))
        http = FakeHttp(
            [(200, page1), (200, page2), (200, {"id": "apikey_mine", "status": "inactive"})]
        )
        assert self._disabler(http).disable().ok
        assert http.calls[1]["params"]["after_id"] == "apikey_a"

    def test_ambiguous_match_disables_nothing(self):
        http = FakeHttp(
            [(200, _anthropic_keys(_akey("k1", ANTHROPIC_HINT), _akey("k2", ANTHROPIC_HINT)))]
        )
        result = self._disabler(http).disable()
        assert not result.ok and result.action == provider_keys.ACTION_FAILED
        assert "set the key id" in result.detail
        assert [c["method"] for c in http.calls] == ["GET"]

    def test_no_match_disables_nothing(self):
        http = FakeHttp([(200, _anthropic_keys(_akey("k1", _other_hint("Z"))))])
        result = self._disabler(http).disable()
        assert not result.ok and "no provider key matches" in result.detail
        assert len(http.calls) == 1

    def test_configured_id_is_used_when_consistent(self):
        http = FakeHttp(
            [
                (200, _akey("apikey_cfg", ANTHROPIC_HINT)),
                (200, {"id": "apikey_cfg", "status": "inactive"}),
            ]
        )
        result = self._disabler(http, key_id="apikey_cfg").disable()
        assert result.ok and result.key_id == "apikey_cfg"
        assert http.calls[0]["url"].endswith("/api_keys/apikey_cfg")

    def test_configured_id_for_another_key_falls_back_to_hint(self):
        http = FakeHttp(
            [
                (200, _akey("apikey_old", _other_hint("O"))),
                (200, _anthropic_keys(_akey("apikey_mine", ANTHROPIC_HINT))),
                (200, {"id": "apikey_mine", "status": "inactive"}),
            ]
        )
        result = self._disabler(http, key_id="apikey_old").disable()
        assert result.ok and result.key_id == "apikey_mine"

    def test_already_inactive_is_ok_without_update(self):
        http = FakeHttp([(200, _anthropic_keys(_akey("k1", ANTHROPIC_HINT, status="inactive")))])
        result = self._disabler(http).disable()
        assert result.ok and result.action == provider_keys.ACTION_ALREADY_OFF
        assert len(http.calls) == 1

    def test_not_configured_without_admin_key(self):
        result = self._disabler(FakeHttp([]), admin=None).disable()
        assert not result.ok and result.action == provider_keys.ACTION_NOT_CONFIGURED

    def test_rejected_admin_key_reports_status_only(self):
        http = FakeHttp([(401, {"error": {"message": f"bad key {ADMIN_KEY}"}})])
        result = self._disabler(http).disable()
        assert not result.ok and result.detail == "admin credential rejected (HTTP 401)"
        assert ADMIN_KEY not in json.dumps(result.to_dict())

    def test_update_not_confirmed_is_failure(self):
        http = FakeHttp(
            [(200, _anthropic_keys(_akey("k1", ANTHROPIC_HINT))), (200, {"status": "active"})]
        )
        assert not self._disabler(http).disable().ok


# --------------------------------------------------------------------------- openai


class TestOpenAIDisabler:
    def _disabler(self, http, project="proj_fake", key_id=None):
        return provider_keys.OpenAIKeyDisabler(ADMIN_KEY, OPENAI_KEY, project, key_id, http)

    def _key(self, key_id, redacted):
        return {
            "object": "organization.project.api_key",
            "id": key_id,
            "name": "gatewayz",
            "redacted_value": redacted,
            "owner": {"type": "service_account"},
        }

    def test_matches_redacted_value_and_deletes(self):
        listing = {
            "object": "list",
            "data": [
                self._key("key_other", OPENAI_KEY[:8] + "ZZ...ZZZZ"),
                self._key("key_mine", OPENAI_REDACTED),
            ],
            "has_more": False,
            "last_id": "key_mine",
        }
        deleted = {
            "object": "organization.project.api_key.deleted",
            "id": "key_mine",
            "deleted": True,
        }
        http = FakeHttp([(200, listing), (200, deleted)])
        result = self._disabler(http).disable()
        assert result.ok and result.action == provider_keys.ACTION_DELETED
        assert result.key_id == "key_mine"
        list_call, delete_call = http.calls
        base = "https://api.openai.com/v1/organization/projects/proj_fake/api_keys"
        assert list_call["url"] == base
        assert list_call["headers"]["Authorization"] == f"Bearer {ADMIN_KEY}"
        assert delete_call["method"] == "DELETE"
        assert delete_call["url"] == f"{base}/key_mine"

    def test_project_id_required(self):
        result = self._disabler(FakeHttp([]), project=None).disable()
        assert result.action == provider_keys.ACTION_NOT_CONFIGURED
        assert "SPEND_GUARD_OPENAI_PROJECT_ID" in result.detail

    def test_delete_not_confirmed_is_failure(self):
        listing = {"data": [self._key("key_mine", OPENAI_REDACTED)], "has_more": False}
        http = FakeHttp([(200, listing), (200, {"deleted": False})])
        assert not self._disabler(http).disable().ok


def test_unknown_provider_has_no_disabler():
    result = provider_keys.disable_provider_key("groq", disablers={})
    assert not result.ok and result.action == provider_keys.ACTION_NOT_CONFIGURED


# --------------------------------------------------------------------------- triggers


class TestTriggers:
    def test_fires_only_above_kill_threshold(self, cfg):
        at = _report(10.0)
        above = _report(10.01)
        assert kill_switch.evaluate_triggers(at, _finding(at)) == []
        (trigger,) = kill_switch.evaluate_triggers(above, _finding(above))
        assert trigger.kind == kill_switch.TRIGGER_GAP and trigger.amount_usd == 10.01

    def test_alert_threshold_alone_does_not_fire(self, cfg):
        report = _report(8.0)
        finding = _finding(report)
        assert finding.status == FINDING_ALERT
        assert kill_switch.evaluate_triggers(report, finding) == []

    @pytest.mark.parametrize("status", [STATUS_ERROR, STATUS_UNVERIFIABLE])
    def test_never_on_error_or_unverifiable(self, cfg, status):
        report = _report(500.0, day_usd=500.0, status=status)
        cfg.SPEND_GUARD_DAILY_CEILING_ANTHROPIC_USD = 1.0
        assert kill_switch.evaluate_triggers(report, _finding(report)) == []

    def test_gatewayz_side_unreadable_never_fires(self, cfg):
        report = _report(500.0, day_usd=500.0)
        cfg.SPEND_GUARD_DAILY_CEILING_ANTHROPIC_USD = 1.0
        finding = reconcile_provider(report, None, 1.25, 5.0)
        assert kill_switch.evaluate_triggers(report, finding) == []

    def test_daily_ceiling(self, cfg):
        cfg.SPEND_GUARD_DAILY_CEILING_ANTHROPIC_USD = 50.0
        under = _report(0.0, day_usd=50.0)
        over = _report(0.0, day_usd=50.5)
        assert kill_switch.evaluate_triggers(under, _finding(under)) == []
        (trigger,) = kill_switch.evaluate_triggers(over, _finding(over))
        assert trigger.kind == kill_switch.TRIGGER_CEILING and trigger.threshold_usd == 50.0

    def test_openai_day_usd_is_current_utc_day_bucket(self):
        def bucket(start, value):
            return {
                "start_time": int(start.timestamp()),
                "results": [{"amount": {"value": value, "currency": "usd"}}],
            }

        body = {
            "data": [
                bucket(datetime(2026, 11, 30, tzinfo=UTC), 40.0),
                bucket(datetime(2026, 12, 1, tzinfo=UTC), 2.5),
            ],
            "has_more": False,
        }
        fetcher = OpenAICostFetcher(ADMIN_KEY, lambda url, headers, params: _resp(body))
        report = fetcher.fetch(NOW)
        assert report.day_usd == 2.5
        assert report.windows[0].provider_usd == 42.5


def _resp(body):
    return httpx.Response(200, json=body, request=httpx.Request("GET", "https://x"))


# --------------------------------------------------------------------------- act


def _gap_trigger(amount=93.0):
    return kill_switch.Trigger(kill_switch.TRIGGER_GAP, "anthropic", amount, 10.0, "24h gap")


class _Disabler:
    def __init__(self, ok=True):
        self.calls = 0
        self.ok = ok

    def disable(self):
        self.calls += 1
        return provider_keys.DisableResult(
            provider="anthropic",
            ok=self.ok,
            action=provider_keys.ACTION_DEACTIVATED if self.ok else provider_keys.ACTION_FAILED,
            key_id="apikey_mine",
            key_name="gatewayz-prod",
            detail=None if self.ok else "HTTP 500",
            restore=provider_keys.RESTORE["anthropic"],
        )


class TestAct:
    def _act(self, db, disabler, triggers=None):
        send = MagicMock()
        with patch("src.db.spend_guard", db):
            outcome = kill_switch.act(
                "anthropic",
                triggers if triggers is not None else [_gap_trigger()],
                disablers={"anthropic": disabler},
                send_fn=send,
            )
        return outcome, send

    def test_switch_off_alerts_only(self, cfg):
        db, disabler = MagicMock(), _Disabler()
        outcome, send = self._act(db, disabler)
        assert outcome.state == kill_switch.OUTCOME_DISARMED
        assert disabler.calls == 0
        db.engage_provider_stop.assert_not_called()
        send.assert_not_called()
        assert not emergency_stop.is_provider_stopped("anthropic")

    def test_no_trigger_no_action(self, cfg):
        cfg.SPEND_GUARD_KILL_SWITCH = True
        db, disabler = MagicMock(), _Disabler()
        outcome, send = self._act(db, disabler, triggers=[])
        assert outcome is None and disabler.calls == 0
        db.engage_provider_stop.assert_not_called()

    def test_engaged_disables_stops_and_alerts_once(self, cfg):
        cfg.SPEND_GUARD_KILL_SWITCH = True
        db = MagicMock()
        db.engage_provider_stop.return_value = "engaged"
        disabler = _Disabler()
        outcome, send = self._act(db, disabler)
        assert outcome.state == kill_switch.OUTCOME_ENGAGED
        assert disabler.calls == 1
        assert emergency_stop.is_provider_stopped("anthropic")
        db.record_stop_outcome.assert_called_once()
        (alert,) = [c.args[0] for c in send.call_args_list]
        assert alert.kind == kill_switch.KIND_KILL and alert.subject == "anthropic"
        text = "\n".join([alert.title, *alert.lines])
        assert "apikey_mine" in text and "deactivated" in text
        assert "/admin/spend-guard/provider-stops/anthropic/clear" in text
        assert "Create a new key" in text

        # Next run: already stopped in this process -> no second disable, no alert.
        outcome2, send2 = self._act(db, disabler)
        assert outcome2.state == kill_switch.OUTCOME_ALREADY_ACTIVE
        assert disabler.calls == 1 and db.engage_provider_stop.call_count == 1
        send2.assert_not_called()

    def test_other_replica_already_engaged(self, cfg):
        cfg.SPEND_GUARD_KILL_SWITCH = True
        db = MagicMock()
        db.engage_provider_stop.return_value = "already_active"
        disabler = _Disabler()
        outcome, send = self._act(db, disabler)
        assert outcome.state == kill_switch.OUTCOME_ALREADY_ACTIVE
        assert disabler.calls == 0
        send.assert_not_called()
        assert emergency_stop.is_provider_stopped("anthropic")

    def test_rearm_hold_after_admin_clear(self, cfg):
        cfg.SPEND_GUARD_KILL_SWITCH = True
        db = MagicMock()
        db.engage_provider_stop.return_value = "rearm_hold"
        disabler = _Disabler()
        outcome, send = self._act(db, disabler)
        assert outcome.state == kill_switch.OUTCOME_REARM_HOLD
        assert disabler.calls == 0
        send.assert_not_called()
        assert not emergency_stop.is_provider_stopped("anthropic")

    def test_database_down_still_acts_and_says_so(self, cfg):
        cfg.SPEND_GUARD_KILL_SWITCH = True
        db = MagicMock()
        db.engage_provider_stop.side_effect = RuntimeError("db down")
        disabler = _Disabler()
        outcome, send = self._act(db, disabler)
        assert outcome.state == kill_switch.OUTCOME_ENGAGED and outcome.persisted is False
        assert disabler.calls == 1
        assert emergency_stop.is_provider_stopped("anthropic")
        assert any("could not be saved" in line for line in send.call_args.args[0].lines)

    def test_failed_disable_alerts_for_manual_action(self, cfg):
        cfg.SPEND_GUARD_KILL_SWITCH = True
        db = MagicMock()
        db.engage_provider_stop.return_value = "engaged"
        outcome, send = self._act(db, _Disabler(ok=False))
        alert = send.call_args.args[0]
        assert "NOT disabled" in alert.title
        assert emergency_stop.is_provider_stopped("anthropic")


# --------------------------------------------------------------------------- runner


class _Fetcher:
    slug = "anthropic"
    source = "fake"

    def __init__(self, report):
        self._report = report

    def fetch(self, now):
        return self._report


class TestRunner:
    def _run(self, report):
        db = MagicMock()
        db.provider_recorded_cost.return_value = {}
        db.engage_provider_stop.return_value = "engaged"
        with (
            patch("src.db.spend_guard", db),
            patch.object(runner.alerts, "deliver") as deliver,
            patch.object(alerts, "send") as send,
            patch.object(provider_keys, "build_disablers", return_value={"anthropic": _Disabler()}),
        ):
            findings = runner.run_provider_reconciliation(NOW, [_Fetcher(report)])
        return db, deliver, send, findings

    def test_switch_off_gap_alert_says_nothing_disabled(self, cfg):
        db, deliver, send, findings = self._run(_report(93.0))
        (gap_alert,) = [c.args[0] for c in deliver.call_args_list]
        assert gap_alert.kind == alerts.KIND_PROVIDER_GAP
        assert any("SPEND_GUARD_KILL_SWITCH=false" in line for line in gap_alert.lines)
        assert findings[0].kill_switch == kill_switch.OUTCOME_DISARMED
        db.engage_provider_stop.assert_not_called()
        send.assert_not_called()

    def test_switch_on_kills_once(self, cfg):
        cfg.SPEND_GUARD_KILL_SWITCH = True
        db, deliver, send, findings = self._run(_report(93.0))
        assert findings[0].kill_switch == kill_switch.OUTCOME_ENGAGED
        db.engage_provider_stop.assert_called_once()
        (kill_alert,) = [c.args[0] for c in send.call_args_list]
        assert kill_alert.kind == kill_switch.KIND_KILL

    def test_switch_on_error_report_never_kills(self, cfg):
        cfg.SPEND_GUARD_KILL_SWITCH = True
        report = ProviderCostReport(provider="anthropic", status=STATUS_ERROR, reason="HTTP 500")
        db, deliver, send, findings = self._run(report)
        db.engage_provider_stop.assert_not_called()
        send.assert_not_called()
        assert findings[0].kill_switch is None

    def test_ceiling_alert_with_switch_off(self, cfg):
        cfg.SPEND_GUARD_DAILY_CEILING_ANTHROPIC_USD = 20.0
        db, deliver, send, _ = self._run(_report(0.0, day_usd=25.0))
        kinds = [c.args[0].kind for c in deliver.call_args_list]
        assert kinds == [kill_switch.KIND_CEILING]
        lines = deliver.call_args.args[0].lines
        assert any("SPEND_GUARD_KILL_SWITCH=false" in line for line in lines)
        db.engage_provider_stop.assert_not_called()


# --------------------------------------------------------------------------- emergency stop


class TestEmergencyStop:
    def test_ensure_raises_503_provider_disabled(self):
        emergency_stop.mark_stopped("anthropic")
        with pytest.raises(emergency_stop.ProviderDisabledError) as exc:
            emergency_stop.ensure_provider_enabled("anthropic")
        assert exc.value.status_code == 503
        assert exc.value.detail["error"]["type"] == "provider_disabled"
        emergency_stop.ensure_provider_enabled("openai")  # other providers unaffected

    def test_refresh_replaces_and_keeps_on_failure(self):
        emergency_stop.mark_stopped("openai")
        assert emergency_stop.refresh_from_db(lambda: [{"provider": "anthropic", "active": True}])
        assert emergency_stop.snapshot()["stopped_providers"] == ["anthropic"]

        def broken():
            raise RuntimeError("db down")

        assert emergency_stop.refresh_from_db(broken) is False
        assert emergency_stop.is_provider_stopped("anthropic")
        assert emergency_stop.snapshot()["last_refresh_error"] == "RuntimeError"

    def test_platform_key_clients_are_blocked(self, cfg):
        from src.services import connection_pool

        emergency_stop.mark_stopped("openai")
        emergency_stop.mark_stopped("anthropic")
        with patch.object(connection_pool, "get_pooled_client", return_value="client"):
            with pytest.raises(emergency_stop.ProviderDisabledError):
                connection_pool.get_openai_pooled_client()
            with pytest.raises(emergency_stop.ProviderDisabledError):
                connection_pool.get_anthropic_pooled_client()
            emergency_stop.mark_cleared("openai")
            assert connection_pool.get_openai_pooled_client() == "client"

    def test_byok_key_is_not_blocked(self, cfg):
        from src.services import connection_pool

        emergency_stop.mark_stopped("anthropic")
        customer_key = "customer-own-key-" + "1" * 10
        with (
            patch.object(connection_pool, "get_pooled_client", return_value="client") as pooled,
            patch("src.services.byok.get_byok_key_for", return_value=customer_key),
        ):
            assert connection_pool.get_anthropic_pooled_client() == "client"
        assert pooled.call_args.kwargs["api_key"] == customer_key

    def test_native_anthropic_transport_is_blocked(self, cfg):
        from src.services.providers import anthropic_native_client

        emergency_stop.mark_stopped("anthropic")
        with pytest.raises(emergency_stop.ProviderDisabledError):
            anthropic_native_client._api_key()

    def test_embeddings_are_blocked(self, cfg):
        from src.routes.embeddings import resolve_provider

        emergency_stop.mark_stopped("openai")
        with pytest.raises(emergency_stop.ProviderDisabledError) as exc:
            resolve_provider("openai/text-embedding-3-small")
        assert exc.value.status_code == 503


# --------------------------------------------------------------------------- no key in logs


def test_keys_never_logged_or_alerted(cfg, caplog):
    cfg.SPEND_GUARD_KILL_SWITCH = True
    cfg.SPEND_GUARD_ALERT_EMAIL = "ops@example.com"
    mine = _akey("apikey_mine", ANTHROPIC_HINT)
    http = FakeHttp([(200, _anthropic_keys(mine)), (200, {**mine, "status": "inactive"})])
    disablers = {
        "anthropic": provider_keys.AnthropicKeyDisabler(ADMIN_KEY, ANTHROPIC_KEY, None, http)
    }
    db = MagicMock()
    db.engage_provider_stop.return_value = "engaged"
    send_email = MagicMock(return_value=SimpleNamespace(sent=True, error=None))
    with (
        caplog.at_level(logging.DEBUG),
        patch("src.db.spend_guard", db),
        patch("src.services.email.send_email", send_email),
        patch("sentry_sdk.capture_message") as capture,
    ):
        outcome = kill_switch.act("anthropic", [_gap_trigger()], disablers=disablers)
    assert outcome.disable["ok"] is True
    emitted = "\n".join(r.getMessage() for r in caplog.records)
    emitted += json.dumps(send_email.call_args.kwargs, default=str)
    emitted += json.dumps(capture.call_args.kwargs, default=str)
    emitted += json.dumps(db.record_stop_outcome.call_args.args, default=str)
    for secret in (ANTHROPIC_KEY, ADMIN_KEY, ANTHROPIC_HINT):
        assert secret not in emitted
    assert "SPEND_GUARD_ALERT" in emitted
