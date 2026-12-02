"""Key abuse guard: rules, blocks, alerts, the block lookup and its fallbacks.

Redis and the database are faked; no network, no Supabase.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import src.db.abuse_guard as db
import src.db.spend_guard as spend_db
from src.config import Config
from src.services.abuse_guard import blocks, runner, settings
from src.services.abuse_guard.detector import (
    RULE_FLOOD,
    RULE_REQUEST_BURST,
    RULE_TOKEN_BURST,
    evaluate,
)

KEY_ID = 4711
USER_ID = 88
# Built at runtime: a full key must never appear in an alert, and never in this file.
FULL_KEY = "gw_" + "live_" + "A1b2C3d4" * 4 + "wxyz"
LAST4 = FULL_KEY[-4:]
ENV_VARS = (
    "ABUSE_GUARD_ENABLED",
    "ABUSE_GUARD_AUTO_BLOCK",
    "ABUSE_GUARD_BLOCK_MINUTES",
    "ABUSE_GUARD_FLOOD_FAILS_PER_HOUR",
    "ABUSE_GUARD_FLOOD_FAIL_SHARE",
    "ABUSE_GUARD_TOKEN_BURST_15M",
    "ABUSE_GUARD_REQUEST_BURST_15M",
    "ABUSE_GUARD_EXEMPT_KEY_IDS",
)


class FakeRedis:
    def __init__(self):
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.gets = 0

    def set(self, key, value, ex=None):
        self.values[key] = value
        self.ttls[key] = ex
        return True

    def get(self, key):
        self.gets += 1
        return self.values.get(key)

    def delete(self, key):
        self.ttls.pop(key, None)
        return 1 if self.values.pop(key, None) is not None else 0


def _raise(exc):
    def _fn(*_a, **_k):
        raise exc

    return _fn


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    blocks.reset_caches()
    yield
    blocks.reset_caches()


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(blocks, "_redis", lambda: fake)
    return fake


@pytest.fixture
def redis_down(monkeypatch):
    monkeypatch.setattr(blocks, "_redis", _raise(blocks.RedisUnavailable("down")))


def _row(**overrides):
    row = {
        "api_key_id": KEY_ID,
        "user_id": USER_ID,
        "requests_15m": 10,
        "failed_15m": 0,
        "tokens_15m": 1000,
        "requests_60m": 40,
        "failed_60m": 0,
        "tokens_60m": 4000,
        "distinct_models_60m": 2,
        "first_request_at": "2026-12-01T11:00:00+00:00",
        "last_request_at": "2026-12-01T11:59:00+00:00",
        "top_models": [
            {"model": "model-a", "requests": 30},
            {"model": "model-b", "requests": 10},
        ],
        "observed_at": "2026-12-01T12:00:00+00:00",
    }
    row.update(overrides)
    return row


FLOOD_ROW = {"requests_60m": 700, "failed_60m": 650, "requests_15m": 200, "failed_15m": 190}


# --- rules ------------------------------------------------------------------------


def test_default_thresholds():
    th = settings.thresholds()
    assert th.flood_fails_per_hour == 600
    assert th.flood_fail_share == 0.8
    assert th.token_burst_15m == 5_000_000
    assert th.request_burst_15m == 3000
    assert settings.block_minutes() == 60
    assert settings.auto_block() is True
    assert settings.enabled() is True


def test_thresholds_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("ABUSE_GUARD_FLOOD_FAILS_PER_HOUR", "50")
    monkeypatch.setenv("ABUSE_GUARD_FLOOD_FAIL_SHARE", "0.5")
    monkeypatch.setenv("ABUSE_GUARD_TOKEN_BURST_15M", "1000")
    monkeypatch.setenv("ABUSE_GUARD_REQUEST_BURST_15M", "not-a-number")
    monkeypatch.setenv("ABUSE_GUARD_BLOCK_MINUTES", "15")
    monkeypatch.setenv("ABUSE_GUARD_AUTO_BLOCK", "false")
    monkeypatch.setenv("ABUSE_GUARD_EXEMPT_KEY_IDS", "7, 9,x,")
    th = settings.thresholds()
    assert (th.flood_fails_per_hour, th.flood_fail_share, th.token_burst_15m) == (50, 0.5, 1000)
    assert th.request_burst_15m == 3000  # unparseable: default
    assert settings.block_minutes() == 15
    assert settings.auto_block() is False
    assert settings.exempt_key_ids() == {7, 9}


@pytest.mark.parametrize(
    ("failed", "total", "fires"),
    [
        (600, 750, True),  # at both thresholds: 600 failed, 80% share
        (599, 600, False),  # one failure short
        (600, 751, False),  # share just under 80%
        (5000, 5000, True),
    ],
)
def test_flood_rule(failed, total, fires):
    found = evaluate([_row(requests_60m=total, failed_60m=failed)], settings.thresholds())
    assert bool(found) is fires
    if fires:
        assert found[0].rules == [RULE_FLOOD]


@pytest.mark.parametrize(("tokens", "fires"), [(5_000_000, True), (4_999_999, False)])
def test_token_burst_rule(tokens, fires):
    found = evaluate([_row(tokens_15m=tokens)], settings.thresholds())
    assert ([d.rules for d in found] == [[RULE_TOKEN_BURST]]) is fires


@pytest.mark.parametrize(("requests", "fires"), [(3000, True), (2999, False)])
def test_request_burst_rule(requests, fires):
    row = _row(requests_15m=requests, requests_60m=requests)
    found = evaluate([row], settings.thresholds())
    assert ([d.rules for d in found] == [[RULE_REQUEST_BURST]]) is fires


def test_one_key_can_trip_several_rules_and_null_keys_are_ignored():
    rows = [
        _row(requests_15m=4000, requests_60m=4000, failed_60m=3900, tokens_15m=6_000_000),
        _row(api_key_id=None, requests_15m=9000, requests_60m=9000),
    ]
    found = evaluate(rows, settings.thresholds())
    assert len(found) == 1
    assert found[0].rules == [RULE_FLOOD, RULE_TOKEN_BURST, RULE_REQUEST_BURST]
    assert found[0].fail_share_60m == 0.975


# --- the block lookup -------------------------------------------------------------


def test_blocked_key_is_read_from_redis_and_then_from_memory(redis):
    expiry = time.time() + 600
    redis.values[blocks.redis_key(KEY_ID)] = repr(expiry)
    assert blocks.blocked_until(KEY_ID) == expiry
    assert blocks.blocked_until(KEY_ID) == expiry
    assert redis.gets == 1


def test_unblocked_key_is_cached_too(redis):
    assert blocks.blocked_until(KEY_ID) is None
    assert blocks.blocked_until(KEY_ID) is None
    assert redis.gets == 1
    assert blocks.cached(KEY_ID) is None


def test_expired_block_lets_traffic_through(redis):
    redis.values[blocks.redis_key(KEY_ID)] = repr(time.time() - 1)
    assert blocks.blocked_until(KEY_ID) is None


def test_cache_entry_expires(redis, monkeypatch):
    assert blocks.blocked_until(KEY_ID) is None
    redis.values[blocks.redis_key(KEY_ID)] = repr(time.time() + 600)
    monkeypatch.setattr(blocks, "LOCAL_CACHE_SECONDS", 0.0)
    assert blocks.blocked_until(KEY_ID) is not None
    assert redis.gets == 2


def test_redis_down_falls_back_to_the_database_once_per_minute(redis_down, monkeypatch):
    expires_at = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    active = MagicMock(return_value=[{"api_key_id": KEY_ID, "expires_at": expires_at}])
    monkeypatch.setattr(db, "active_blocks", active)
    monkeypatch.setattr(blocks, "LOCAL_CACHE_SECONDS", 0.0)  # every call misses memory
    for _ in range(20):
        assert blocks.blocked_until(KEY_ID) == pytest.approx(blocks.to_epoch(expires_at))
    active.assert_called_once_with(KEY_ID)


def test_redis_error_also_falls_back_and_redis_is_skipped_for_a_while(monkeypatch):
    client = MagicMock()
    client.get.side_effect = ConnectionError("boom")
    monkeypatch.setattr(blocks, "_redis", lambda: client)
    active = MagicMock(return_value=[])
    monkeypatch.setattr(db, "active_blocks", active)
    monkeypatch.setattr(blocks, "LOCAL_CACHE_SECONDS", 0.0)
    for _ in range(5):
        assert blocks.blocked_until(KEY_ID) is None
    assert client.get.call_count == 1
    active.assert_called_once()


def test_redis_and_database_down_fails_open_with_a_warning(redis_down, monkeypatch, caplog):
    active = MagicMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(db, "active_blocks", active)
    monkeypatch.setattr(blocks, "LOCAL_CACHE_SECONDS", 0.0)
    with caplog.at_level(logging.WARNING, logger=blocks.logger.name):
        for _ in range(10):
            assert blocks.blocked_until(KEY_ID) is None
    active.assert_called_once()
    warnings = [r for r in caplog.records if "block lookup unavailable" in r.getMessage()]
    assert len(warnings) == 1


def test_write_and_clear_redis(redis):
    expires_at = datetime.now(UTC) + timedelta(minutes=60)
    assert blocks.write_redis(KEY_ID, expires_at.isoformat()) is True
    key = blocks.redis_key(KEY_ID)
    assert key == f"abuse_block:{KEY_ID}"
    assert 3595 <= redis.ttls[key] <= 3600
    assert blocks.blocked_until(KEY_ID) == pytest.approx(expires_at.timestamp())
    assert blocks.clear_redis(KEY_ID) is True
    assert key not in redis.values
    assert blocks.blocked_until(KEY_ID) is None


def test_write_redis_refuses_a_past_expiry_and_survives_redis_down(redis_down):
    assert blocks.write_redis(KEY_ID, datetime.now(UTC) - timedelta(minutes=1)) is False
    future = datetime.now(UTC) + timedelta(minutes=5)
    assert blocks.write_redis(KEY_ID, future) is False
    # Still enforced on this replica, from memory.
    assert blocks.blocked_until(KEY_ID) == pytest.approx(future.timestamp())


def test_rejections_are_logged_once_per_key_per_minute(caplog):
    expiry = time.time() + 600
    with caplog.at_level(logging.WARNING, logger=blocks.logger.name):
        logged = [blocks.note_rejection(KEY_ID, "/v1/chat/completions", expiry) for _ in range(500)]
        other = blocks.note_rejection(KEY_ID + 1, "/v1/messages", expiry)
    assert logged.count(True) == 1 and other is True
    lines = [r.getMessage() for r in caplog.records if "ABUSE_GUARD_BLOCKED_REQUEST" in r.message]
    assert len(lines) == 2
    assert f"key_id={KEY_ID} " in lines[0]


# --- the job: block and alert -----------------------------------------------------


class FakeDb:
    """Stands in for src.db.abuse_guard and the alert dedupe table."""

    def __init__(self, monkeypatch, rows, *, escalated=False, placed=True):
        self.rows = rows
        self.escalated = escalated
        self.placed = placed
        self.place_calls: list[dict] = []
        self.audits: list[tuple] = []
        self.claims: dict[tuple, float] = {}
        self.claim_calls: list[tuple] = []
        self.state: dict = {}
        self.emails: list[dict] = []
        self.active: list[dict] = []
        monkeypatch.setattr(db, "key_activity", lambda *a: list(self.rows))
        monkeypatch.setattr(db, "place_block", self.place_block)
        monkeypatch.setattr(
            db, "key_info", lambda ids: {i: {"last4": LAST4, "user_id": USER_ID} for i in ids}
        )
        monkeypatch.setattr(db, "write_key_audit", lambda *a: self.audits.append(a) or True)
        monkeypatch.setattr(db, "active_blocks", lambda *a, **k: list(self.active))
        monkeypatch.setattr(spend_db, "claim_alert", self.claim_alert)
        monkeypatch.setattr(spend_db, "save_state", lambda s, p, n: self.state.update({s: p}))
        monkeypatch.setattr(Config, "SPEND_GUARD_ALERT_EMAIL", "ops@example.com")
        monkeypatch.setattr("src.services.email.send_email", self.send_email)
        monkeypatch.setattr("sentry_sdk.capture_message", lambda *a, **k: None)

    def place_block(self, api_key_id, user_id, rule, reason, minutes, **kwargs):
        self.place_calls.append(
            {"api_key_id": api_key_id, "user_id": user_id, "rule": rule, "reason": reason}
            | {"minutes": minutes, **kwargs}
        )
        length = kwargs["escalated_minutes"] if self.escalated else minutes
        return {
            "placed": self.placed,
            "block_id": 501,
            "blocked_at": datetime.now(UTC).isoformat(),
            "expires_at": (datetime.now(UTC) + timedelta(minutes=length)).isoformat(),
            "escalated": self.escalated,
            "active": True,
        }

    def claim_alert(self, kind, subject, cooldown_seconds, amount_usd):
        self.claim_calls.append((kind, subject, cooldown_seconds))
        if (kind, subject) in self.claims:
            return False
        self.claims[(kind, subject)] = time.time()
        return True

    def send_email(self, **kwargs):
        self.emails.append(kwargs)
        return SimpleNamespace(sent=True, error=None)


def test_flood_key_is_blocked_for_an_hour_with_redis_ttl(monkeypatch, redis):
    fake = FakeDb(monkeypatch, [_row(**FLOOD_ROW)])
    summary = runner.run_abuse_guard_once()

    assert summary["ok"] is True and summary["blocked"] == 1 and summary["detected"] == 1
    (call,) = fake.place_calls
    assert call["api_key_id"] == KEY_ID and call["user_id"] == USER_ID
    assert call["rule"] == RULE_FLOOD and call["minutes"] == 60
    assert call["escalated_minutes"] == 24 * 60 and call["escalation_window_minutes"] == 24 * 60
    assert call["observed_at"] == "2026-12-01T12:00:00+00:00"
    assert call["reason"]["failed_60m"] == 650 and call["reason"]["requests_60m"] == 700

    key = f"abuse_block:{KEY_ID}"
    assert 3595 <= redis.ttls[key] <= 3600
    assert float(redis.values[key]) == pytest.approx(time.time() + 3600, abs=5)
    assert blocks.blocked_until(KEY_ID) is not None

    (audit,) = fake.audits
    assert audit[:3] == (USER_ID, KEY_ID, "abuse_block_placed")
    assert audit[3]["rule"] == RULE_FLOOD and audit[3]["escalated"] is False
    assert fake.state[runner.STATE_SCOPE]["detections"][0]["action"] == "blocked"


def test_alert_has_last4_numbers_and_lift_path_but_never_the_key(monkeypatch, redis):
    fake = FakeDb(monkeypatch, [_row(**FLOOD_ROW)])
    runner.run_abuse_guard_once()

    assert fake.claim_calls == [("key_abuse_detected", f"key:{KEY_ID}:flood", 3600)]
    (email,) = fake.emails
    assert email["to"] == "ops@example.com"
    text = email["text"] + email["html"] + email["subject"]
    assert f"...{LAST4}" in text
    assert f"API key id {KEY_ID}" in text and f"user id {USER_ID}" in text
    assert "650 failed of 700 requests" in text
    assert "model-a (30), model-b (10)" in text
    assert f"POST /admin/abuse-guard/blocks/{KEY_ID}/lift" in text
    assert "blocked for 60 min" in text
    assert FULL_KEY not in text and FULL_KEY[:12] not in text
    assert "gw_live_" not in text


def test_alert_is_sent_once_per_key_per_rule_per_hour(monkeypatch, redis):
    fake = FakeDb(monkeypatch, [_row(**FLOOD_ROW)])
    first = runner.run_abuse_guard_once()
    second = runner.run_abuse_guard_once()
    assert first["alerts_sent"] == 1 and second["alerts_sent"] == 0
    assert len(fake.emails) == 1
    assert {c[2] for c in fake.claim_calls} == {3600}


def test_each_tripped_rule_alerts_separately_and_blocks_once(monkeypatch, redis):
    row = _row(requests_15m=4000, requests_60m=4000, failed_60m=3900, tokens_15m=6_000_000)
    fake = FakeDb(monkeypatch, [row])
    summary = runner.run_abuse_guard_once()
    assert len(fake.place_calls) == 1
    assert summary["alerts_sent"] == 3
    assert [c[1] for c in fake.claim_calls] == [
        f"key:{KEY_ID}:flood",
        f"key:{KEY_ID}:token_burst",
        f"key:{KEY_ID}:request_burst",
    ]


def test_tripping_again_escalates_to_24_hours_and_the_alert_says_so(monkeypatch, redis):
    fake = FakeDb(monkeypatch, [_row(**FLOOD_ROW)], escalated=True)
    summary = runner.run_abuse_guard_once()

    assert summary["escalated"] == 1 and summary["blocked"] == 1
    assert 86395 <= redis.ttls[f"abuse_block:{KEY_ID}"] <= 86400
    assert fake.claim_calls[0][1] == f"key:{KEY_ID}:flood:escalated"
    (email,) = fake.emails
    assert "escalated to 24h" in email["subject"]
    assert "block ESCALATED to 24h" in email["text"]
    assert fake.audits[0][3]["escalated"] is True


def test_block_already_placed_by_another_replica_is_not_audited_twice(monkeypatch, redis):
    fake = FakeDb(monkeypatch, [_row(**FLOOD_ROW)], placed=False)
    summary = runner.run_abuse_guard_once()
    assert summary["blocked"] == 0 and summary["detections"][0]["action"] == "already_blocked"
    assert fake.audits == []
    assert f"abuse_block:{KEY_ID}" in redis.values  # still mirrored on this replica's run
    assert "already blocked" in fake.emails[0]["text"]


def test_exempt_key_is_reported_but_never_blocked(monkeypatch, redis):
    monkeypatch.setenv("ABUSE_GUARD_EXEMPT_KEY_IDS", f"12, {KEY_ID}")
    fake = FakeDb(monkeypatch, [_row(**FLOOD_ROW)])
    summary = runner.run_abuse_guard_once()

    assert fake.place_calls == [] and redis.values == {} and fake.audits == []
    assert summary["exempt"] == 1 and summary["blocked"] == 0
    assert summary["detections"][0]["exempt"] is True
    (email,) = fake.emails
    assert "ABUSE_GUARD_EXEMPT_KEY_IDS (reported, never blocked)" in email["text"]
    assert blocks.blocked_until(KEY_ID) is None


def test_auto_block_off_alerts_only(monkeypatch, redis):
    monkeypatch.setenv("ABUSE_GUARD_AUTO_BLOCK", "false")
    fake = FakeDb(monkeypatch, [_row(**FLOOD_ROW)])
    summary = runner.run_abuse_guard_once()
    assert fake.place_calls == [] and redis.values == {}
    assert summary["alerts_sent"] == 1 and summary["blocked"] == 0
    assert "ABUSE_GUARD_AUTO_BLOCK is off" in fake.emails[0]["text"]


def test_quiet_key_does_nothing(monkeypatch, redis):
    fake = FakeDb(monkeypatch, [_row()])
    summary = runner.run_abuse_guard_once()
    assert summary["detected"] == 0 and summary["ok"] is True
    assert fake.place_calls == [] and fake.emails == [] and redis.values == {}


def test_failed_block_still_alerts_and_marks_the_run_not_ok(monkeypatch, redis):
    fake = FakeDb(monkeypatch, [_row(**FLOOD_ROW)])
    monkeypatch.setattr(db, "place_block", _raise(RuntimeError("db down")))
    summary = runner.run_abuse_guard_once()
    assert summary["ok"] is False and summary["block_failures"] == 1
    assert "block FAILED" in fake.emails[0]["text"]


def test_activity_read_failure_is_an_error_not_a_clean_run(monkeypatch, redis):
    FakeDb(monkeypatch, [])
    monkeypatch.setattr(db, "key_activity", _raise(RuntimeError("db down")))
    summary = runner.run_abuse_guard_once()
    assert summary["ok"] is False and summary["errors"] == ["activity: RuntimeError"]


def test_every_run_rewrites_blocks_in_force_to_redis(monkeypatch, redis):
    fake = FakeDb(monkeypatch, [])
    later = datetime.now(UTC) + timedelta(hours=20)
    fake.active = [
        {"api_key_id": 31, "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()},
        {"api_key_id": 31, "expires_at": later.isoformat()},
        {"api_key_id": 32, "expires_at": (datetime.now(UTC) + timedelta(minutes=9)).isoformat()},
    ]
    summary = runner.run_abuse_guard_once()
    assert summary["blocks_synced_to_redis"] == 2
    assert float(redis.values["abuse_block:31"]) == pytest.approx(later.timestamp())
    assert 530 <= redis.ttls["abuse_block:32"] <= 540


def test_job_is_registered_every_five_minutes_unless_disabled(monkeypatch):
    scheduler = MagicMock()
    assert runner.register_job(scheduler) is True
    kwargs = scheduler.add_job.call_args.kwargs
    assert kwargs["id"] == "abuse_guard" and kwargs["max_instances"] == 1
    assert kwargs["trigger"].interval == timedelta(minutes=5)

    broken = MagicMock()
    broken.add_job.side_effect = RuntimeError("scheduler")
    assert runner.register_job(broken) is False  # never raises into the caller

    monkeypatch.setenv("ABUSE_GUARD_ENABLED", "false")
    disabled = MagicMock()
    assert runner.register_job(disabled) is False
    disabled.add_job.assert_not_called()
