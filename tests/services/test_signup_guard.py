"""Sign-up guard rules (src/services/signup_guard.py). No network, no database."""

from __future__ import annotations

import asyncio
import itertools
import logging
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

import src.db.signup_guard as db
from src.config import usage_limits
from src.services import privy_migration, signup_guard
from src.services.spend_guard import alerts

DID = "did:privy:testuser"
_accounts = itertools.count(1)
CLIENT_ADDRESS = "203.0.113.77"
PERSON = "person.one@example-company.test"


class FakeRedis:
    def __init__(self, fail: bool = False):
        self.values: dict[str, int | str] = {}
        self.sets: dict[str, set[str]] = {}
        self.ttls: dict[str, int] = {}
        self.fail = fail

    def incr(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        self.values[key] = int(self.values.get(key, 0)) + 1
        return self.values[key]

    def scard(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        return len(self.sets.get(key, ()))

    def sadd(self, key, member):
        members = self.sets.setdefault(key, set())
        added = member not in members
        members.add(member)
        return int(added)

    def expire(self, key, ttl):
        self.ttls[key] = ttl

    def set(self, key, value, nx=False, ex=None):
        if self.fail:
            raise ConnectionError("redis down")
        if nx and key in self.values:
            return None
        self.values[key] = value
        self.ttls[key] = ex
        return True


def _privy_user(*accounts, is_guest=False):
    return {"id": DID, "linked_accounts": list(accounts), "is_guest": is_guest}


def _email_account(address=PERSON):
    return {"type": "email", "address": address, "verified_at": 1700000000}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in (
        "SIGNUP_GUARD_ENABLED",
        "SIGNUP_REQUIRE_VERIFIED_IDENTITY",
        "SIGNUP_STRONG_IDENTITY_TYPES",
        "SIGNUP_TRUST_CLIENT_IDENTITY",
        "SIGNUP_BLOCKED_DOMAINS",
        "SIGNUP_MAJOR_EMAIL_DOMAINS",
        "SIGNUP_MAX_PER_IP_PER_DAY",
        "SIGNUP_MAX_PER_DOMAIN_PER_DAY",
        "SIGNUP_EMAIL_VALIDATION_ENABLED",
        "SIGNUP_ALERT_GATED_PER_HOUR",
        "SIGNUP_GUARD_RESTRICT_FREE_MODELS",
    ):
        monkeypatch.delenv(name, raising=False)
    signup_guard.reset_caches()
    monkeypatch.setattr(db, "list_blocked_domains", lambda: [])
    yield
    signup_guard.reset_caches()


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(signup_guard, "_redis", lambda: fake)
    return fake


@pytest.fixture
def privy(monkeypatch):
    """Server-side Privy answer for the DID; set ``privy.user`` per test."""

    class Box:
        user: dict | None = _privy_user(_email_account())
        calls = 0

    async def fetch(did):
        Box.calls += 1
        assert did.startswith(DID)
        return Box.user

    monkeypatch.setattr(privy_migration, "_fetch_privy_user", fetch)
    return Box


def _evaluate(**overrides):
    """One sign-up. Each call is a different account unless ``privy_user_id`` is given."""
    args = {
        "email": PERSON,
        "client_ip": CLIENT_ADDRESS,
        "auth_method": "email",
        "privy_user_id": f"{DID}-{next(_accounts)}",
        "token_verified": True,
        "linked_accounts": [],
        "is_guest": False,
    }
    args.update(overrides)
    return asyncio.run(signup_guard.evaluate_signup(**args))


# --- identity ------------------------------------------------------------------------


def test_verified_email_on_a_real_domain_is_eligible(redis, privy):
    decision = _evaluate()
    assert decision.eligible and decision.reason == "eligible"
    assert decision.identity_source == "privy_api" and decision.identity_types == ("email",)
    assert decision.email_domain == "example-company.test"
    assert decision.ip_hash and CLIENT_ADDRESS not in decision.ip_hash


@pytest.mark.parametrize("kind", ["google_oauth", "github_oauth", "apple_oauth", "linkedin_oauth"])
def test_social_login_is_a_strong_identity_without_an_email(redis, privy, kind):
    privy.user = _privy_user({"type": kind, "subject": "1234"})
    decision = _evaluate(email=None)
    assert decision.eligible


@pytest.mark.parametrize(
    "accounts",
    [
        [],
        [{"type": "wallet", "address": "0x" + "a1" * 20, "wallet_client_type": "privy"}],
        [{"type": "phone", "number": "+10000000000"}],
        [{"type": "twitter_oauth", "subject": "1"}],
    ],
)
def test_placeholder_email_without_strong_identity_is_gated(redis, privy, accounts):
    privy.user = _privy_user(*accounts)
    decision = _evaluate(email=None)
    assert not decision.eligible and decision.reason == "no_verified_identity"


def test_guest_account_is_gated(redis, privy):
    privy.user = _privy_user(_email_account(), is_guest=True)
    assert _evaluate().reason == "no_verified_identity"


def test_explicitly_unverified_account_does_not_count(redis, privy):
    privy.user = _privy_user({"type": "email", "address": PERSON, "verified_at": None})
    assert _evaluate().reason == "no_verified_identity"


def test_identity_claimed_by_the_client_does_not_count(redis, privy):
    """The request body's linked accounts are client input."""
    privy.user = _privy_user()
    decision = _evaluate(linked_accounts=[{"type": "email", "address": PERSON}])
    assert decision.reason == "no_verified_identity"


def test_privy_unavailable_withholds_the_grant_unless_client_identity_is_trusted(
    redis, privy, monkeypatch
):
    privy.user = None
    accounts = [{"type": "google_oauth", "email": PERSON}]
    assert _evaluate(linked_accounts=accounts).reason == "identity_unverifiable"
    monkeypatch.setenv("SIGNUP_TRUST_CLIENT_IDENTITY", "true")
    trusted = _evaluate(linked_accounts=accounts)
    assert trusted.eligible and trusted.identity_source == "client"


def test_unverified_token_never_asks_privy(redis, privy):
    decision = _evaluate(token_verified=False)
    assert privy.calls == 0 and decision.reason == "identity_unverifiable"


def test_no_privy_identity_at_all_is_gated(redis):
    decision = _evaluate(email=None, privy_user_id=None, token_verified=False, auth_method="wallet")
    assert decision.reason == "no_verified_identity" and decision.identity_source == "none"


def test_strong_identity_types_are_configurable(redis, privy, monkeypatch):
    privy.user = _privy_user({"type": "phone", "number": "+10000000000"})
    monkeypatch.setenv("SIGNUP_STRONG_IDENTITY_TYPES", "email, phone, google_oauth")
    assert _evaluate(email=None).eligible


# --- blocked domains -------------------------------------------------------------------


@pytest.mark.parametrize("domain", ["mailinator.com", "inbox.mailinator.com"])
def test_disposable_domain_and_its_subdomains_are_gated(redis, privy, domain):
    address = f"someone@{domain}"
    privy.user = _privy_user(_email_account(address))
    decision = _evaluate(email=address)
    assert decision.reason == "blocked_domain"
    assert decision.details["blocked_domain_source"] == "builtin"


def test_a_domain_that_only_ends_with_a_blocked_name_is_not_gated(redis, privy, monkeypatch):
    monkeypatch.setenv("SIGNUP_BLOCKED_DOMAINS", "throwaway.test")
    address = "someone@notthrowaway.test"
    privy.user = _privy_user(_email_account(address))
    assert _evaluate(email=address).eligible


def test_operator_table_is_honoured_with_subdomains(redis, privy, monkeypatch):
    monkeypatch.setattr(db, "list_blocked_domains", lambda: [{"domain": "bulk-signups.test"}])
    for domain in ("bulk-signups.test", "mx1.bulk-signups.test"):
        address = f"a@{domain}"
        privy.user = _privy_user(_email_account(address))
        decision = _evaluate(email=address)
        assert decision.reason == "blocked_domain"
        assert decision.details["blocked_domain_source"] == "table"


def test_env_list_is_honoured(redis, privy, monkeypatch):
    monkeypatch.setenv("SIGNUP_BLOCKED_DOMAINS", " Throwaway.Test , other.test")
    address = "a@mail.throwaway.test"
    privy.user = _privy_user(_email_account(address))
    decision = _evaluate(email=address)
    assert decision.reason == "blocked_domain"
    assert decision.details["blocked_domain_source"] == "env"


def test_blocked_domain_claimed_in_the_request_is_gated_even_with_a_good_verified_email(
    redis, privy
):
    assert _evaluate(email="a@mailinator.com").reason == "blocked_domain"


def test_unreadable_operator_table_keeps_the_other_lists(redis, privy, monkeypatch):
    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "list_blocked_domains", boom)
    assert _evaluate().eligible
    assert _evaluate(email="a@mailinator.com").reason == "blocked_domain"


def test_major_providers_are_not_on_the_builtin_blocklist():
    for domain in signup_guard.MAJOR_EMAIL_DOMAINS:
        assert signup_guard.blocked_domain_source(domain) is None


# --- velocity ----------------------------------------------------------------------------


def test_ip_velocity_gates_only_past_the_threshold(redis, privy):
    decisions = [_evaluate() for _ in range(4)]
    assert [d.eligible for d in decisions] == [True, True, True, False]
    assert decisions[3].reason == "ip_velocity"
    # A different client address starts from zero.
    assert _evaluate(client_ip="203.0.113.78").eligible
    key = f"signup_guard:ip_hash:{decisions[0].ip_hash}"
    assert redis.ttls[key] == 24 * 60 * 60
    assert not any(CLIENT_ADDRESS in k for k in redis.sets)
    assert not any(DID in member for member in redis.sets[key])


def test_a_repeated_request_for_the_same_account_is_counted_once(redis, privy):
    repeats = [_evaluate(privy_user_id=f"{DID}-same") for _ in range(6)]
    assert all(d.eligible for d in repeats)
    assert [_evaluate().eligible for _ in range(3)] == [True, True, False]


def test_counter_set_stops_growing_past_the_limit(redis, privy, monkeypatch):
    monkeypatch.setattr(signup_guard, "_SET_HEADROOM", 2)
    decisions = [_evaluate() for _ in range(12)]
    assert [d.eligible for d in decisions] == [True] * 3 + [False] * 9
    key = f"signup_guard:ip_hash:{decisions[0].ip_hash}"
    assert len(redis.sets[key]) == 3 + 2 + 1


def test_ipv6_addresses_in_one_64_share_a_counter(redis, privy, monkeypatch):
    monkeypatch.setenv("SIGNUP_MAX_PER_IP_PER_DAY", "1")
    assert _evaluate(client_ip="2001:db8:1:2::1").eligible
    assert _evaluate(client_ip="2001:db8:1:2::ffff").reason == "ip_velocity"


def test_domain_cap_applies_to_other_domains_and_exempts_major_providers(redis, privy, monkeypatch):
    monkeypatch.setenv("SIGNUP_MAX_PER_DOMAIN_PER_DAY", "2")
    monkeypatch.setenv("SIGNUP_MAX_PER_IP_PER_DAY", "1000")

    def run(address):
        privy.user = _privy_user(_email_account(address))
        return _evaluate(email=address)

    small = [run(f"user{i}@small-company.test") for i in range(3)]
    assert [d.reason for d in small] == ["eligible", "eligible", "domain_velocity"]
    major = [run(f"user{i}@gmail.com") for i in range(5)]
    assert all(d.eligible for d in major)
    assert not any("gmail.com" in k for k in redis.sets)


def test_default_thresholds():
    s = signup_guard.settings()
    assert (s.max_per_ip_per_day, s.max_per_domain_per_day, s.alert_gated_per_hour) == (3, 20, 50)
    assert s.enabled and s.require_identity
    assert not s.email_validation_enabled and not s.trust_client_identity
    assert not s.restrict_free_models
    assert s.strong_identity_types == ("email", "google", "apple", "github", "linkedin")


def test_redis_down_falls_back_to_counting_decisions(privy, monkeypatch):
    monkeypatch.setattr(signup_guard, "_redis", lambda: FakeRedis(fail=True))
    seen = []

    def count_recent(column, value, since):
        seen.append(column)
        return 3 if column == "ip_hash" else 0

    monkeypatch.setattr(db, "count_recent", count_recent)
    decision = _evaluate()
    assert decision.reason == "ip_velocity" and seen == ["ip_hash", "email_domain"]

    monkeypatch.setattr(db, "count_recent", lambda *_a: 2)
    assert _evaluate().eligible


def test_redis_and_database_down_withholds_the_grant_and_warns(privy, monkeypatch, caplog):
    monkeypatch.setattr(signup_guard, "_redis", lambda: None)

    def boom(*_a):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "count_recent", boom)
    with caplog.at_level(logging.WARNING, logger="src.services.signup_guard"):
        decision = _evaluate()
    assert not decision.eligible and decision.reason == "velocity_unavailable"
    assert any("count unavailable" in r.getMessage() for r in caplog.records)


def test_guard_fault_never_raises(redis, monkeypatch):
    async def boom(**_kw):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(signup_guard, "resolve_identity", boom)
    decision = _evaluate()
    assert not decision.eligible and decision.reason == "guard_error"


def test_guard_disabled_makes_everything_eligible(monkeypatch):
    monkeypatch.setenv("SIGNUP_GUARD_ENABLED", "false")
    decision = _evaluate(email=None, privy_user_id=None, token_verified=False)
    assert decision.eligible and decision.reason == "guard_disabled"


# --- optional email check ------------------------------------------------------------------


def test_email_check_is_off_by_default_and_gates_when_enabled(redis, privy, monkeypatch):
    calls = []

    class Result:
        should_block = False
        is_bot = True

    async def verify(email):
        calls.append(email)
        return Result()

    monkeypatch.setattr("src.services.email_verification.verify_email", verify)
    assert _evaluate().eligible and calls == []
    monkeypatch.setenv("SIGNUP_EMAIL_VALIDATION_ENABLED", "true")
    assert _evaluate().reason == "email_undeliverable" and calls == [PERSON]

    async def outage(email):
        raise TimeoutError

    monkeypatch.setattr("src.services.email_verification.verify_email", outage)
    assert _evaluate().eligible


# --- the grant -------------------------------------------------------------------------------


def test_eligible_grant_is_exactly_the_existing_constants(redis, privy):
    grant = signup_guard.trial_grant(_evaluate())
    assert grant.credits == usage_limits.TRIAL_CREDITS_AMOUNT == 0.0
    assert grant.subscription_status == "inactive" and grant.withheld is False
    assert signup_guard.trial_grant(None) == grant


def test_gated_grant_is_zero_and_message_is_neutral(redis, privy, monkeypatch):
    privy.user = _privy_user()
    gated = _evaluate(email=None)
    assert signup_guard.trial_grant(gated).credits == 0.0
    # Nothing is withheld while the standard grant is zero: same message as before.
    assert signup_guard.signup_message(gated) == "Account created successfully"

    monkeypatch.setattr(usage_limits, "TRIAL_CREDITS_AMOUNT", 5.0)
    grant = signup_guard.trial_grant(gated)
    assert grant.credits == 0.0 and grant.withheld
    message = signup_guard.signup_message(gated)
    assert message == signup_guard.GATED_MESSAGE
    for reason in signup_guard.GATED_REASONS:
        assert reason not in message
    privy.user = _privy_user(_email_account())
    eligible = _evaluate()
    assert signup_guard.trial_grant(eligible).credits == 5.0
    assert signup_guard.signup_message(eligible) == "Account created successfully"


# --- recording, privacy, alert ---------------------------------------------------------------


def test_record_stores_hash_and_domain_only(redis, privy, monkeypatch):
    rows = []
    monkeypatch.setattr(db, "insert_decision", rows.append)
    monkeypatch.setattr(signup_guard, "maybe_alert", lambda: False)
    privy.user = _privy_user()
    signup_guard.record_signup(42, _evaluate(email="a@mailinator.com"))
    (row,) = rows
    assert row["user_id"] == 42 and row["decision"] == "gated"
    assert row["reason"] == "no_verified_identity"
    assert row["details"]["reasons"] == ["no_verified_identity", "blocked_domain"]
    assert row["email_domain"] == "mailinator.com"
    assert CLIENT_ADDRESS not in str(row) and "a@mailinator.com" not in str(row)


def test_record_never_raises(redis, privy, monkeypatch):
    def boom(_row):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "insert_decision", boom)
    signup_guard.record_signup(42, _evaluate())


def test_nothing_logs_an_email_or_client_address(redis, privy, monkeypatch, caplog):
    monkeypatch.setattr(db, "insert_decision", lambda _row: None)
    monkeypatch.setattr(signup_guard, "maybe_alert", lambda: False)
    with caplog.at_level(logging.DEBUG):
        for _ in range(5):
            decision = _evaluate()
            signup_guard.record_signup(7, decision)
        privy.user = _privy_user()
        signup_guard.record_signup(8, _evaluate(email="a@mailinator.com"))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "decision=gated" in text
    for secret in (PERSON, "a@mailinator.com", CLIENT_ADDRESS, DID):
        assert secret not in text


SUMMARY = {
    "total": 80,
    "gated": 60,
    "by_reason": {"no_verified_identity": 50, "blocked_domain": 10},
    "top_domains": [{"domain": "bulk-signups.test", "signups": 12, "gated": 10}],
    "top_ip_hashes": [{"ip_hash": "abc", "signups": 9, "gated": 9}],
}


def test_alert_fires_once_per_hour(redis, monkeypatch):
    monkeypatch.setenv("SIGNUP_ALERT_GATED_PER_HOUR", "3")
    monkeypatch.setattr(db, "summary", lambda since, top: SUMMARY)
    sent = []

    def deliver(alert, **_kw):
        sent.append(alert)
        return alerts.DeliveryResult(claimed=True)

    monkeypatch.setattr(alerts, "deliver", deliver)
    now = datetime(2026, 12, 2, 10, 15, tzinfo=UTC)
    results = [signup_guard.maybe_alert(now) for _ in range(8)]
    assert results == [False, False, False, True, False, False, False, False]
    (alert,) = sent
    assert alert.kind == "signup_abuse_wave" and alert.cooldown_s == 3600
    assert alert.details["by_reason"] == SUMMARY["by_reason"]
    assert alert.details["top_domains"][0]["domain"] == "bulk-signups.test"
    assert "ip_hash" not in str(alert.details) and "abc" not in "\n".join(alert.lines)
    # The next hour is counted separately.
    later = datetime(2026, 12, 2, 11, 5, tzinfo=UTC)
    assert [signup_guard.maybe_alert(later) for _ in range(4)][-1] is True
    assert len(sent) == 2


def test_alert_is_deduped_by_the_shared_claim(redis, monkeypatch):
    """Two replicas that both pass the threshold send one alert (database claim)."""
    monkeypatch.setenv("SIGNUP_ALERT_GATED_PER_HOUR", "1")
    monkeypatch.setattr(db, "summary", lambda since, top: SUMMARY)
    claims = []

    def claim_alert(kind, subject, cooldown, amount):
        claims.append((kind, subject, cooldown))
        return len(claims) == 1

    emails = []
    monkeypatch.setattr("src.db.spend_guard.claim_alert", claim_alert)
    monkeypatch.setattr("src.services.spend_guard.alerts.Config.SPEND_GUARD_ALERT_EMAIL", "")
    with patch("src.services.email.send_email", side_effect=emails.append):
        now = datetime(2026, 12, 2, 10, 15, tzinfo=UTC)
        assert [signup_guard.maybe_alert(now) for _ in range(2)] == [False, True]
        redis.values.pop("signup_guard:alerted:2026120210")  # a second replica
        assert signup_guard.maybe_alert(now) is False
    assert claims[0] == ("signup_abuse_wave", "gated_signups_hourly", 3600) and emails == []


def test_alert_without_redis_counts_in_the_database(monkeypatch):
    monkeypatch.setenv("SIGNUP_ALERT_GATED_PER_HOUR", "50")
    monkeypatch.setattr(signup_guard, "_redis", lambda: None)
    calls = []

    def summary(since, top):
        calls.append(since)
        return SUMMARY

    monkeypatch.setattr(db, "summary", summary)
    monkeypatch.setattr(alerts, "deliver", lambda alert, **_kw: alerts.DeliveryResult(claimed=True))
    assert signup_guard.maybe_alert() is True
    # At most one database check a minute per process.
    assert signup_guard.maybe_alert() is False and len(calls) == 1


def test_alert_stays_quiet_below_the_threshold(redis, monkeypatch):
    monkeypatch.setattr(db, "summary", lambda *_a: pytest.fail("no summary below threshold"))
    assert [signup_guard.maybe_alert() for _ in range(50)] == [False] * 50


# --- optional free-model restriction -----------------------------------------------------------


def test_free_models_are_untouched_by_default(monkeypatch):
    monkeypatch.setattr(db, "get_decision", lambda _id: pytest.fail("no lookup when off"))
    assert signup_guard.free_models_withheld(7) is False


def test_free_models_withheld_for_gated_until_granted(monkeypatch):
    monkeypatch.setenv("SIGNUP_GUARD_RESTRICT_FREE_MODELS", "true")
    rows = {
        1: {"decision": "gated", "trial_granted_at": None},
        2: {"decision": "gated", "trial_granted_at": "2026-12-02T00:00:00+00:00"},
        3: {"decision": "eligible", "trial_granted_at": None},
    }
    calls = []

    def get_decision(user_id):
        calls.append(user_id)
        return rows.get(user_id)

    monkeypatch.setattr(db, "get_decision", get_decision)
    assert [signup_guard.free_models_withheld(i) for i in (1, 2, 3, 4)] == [
        True,
        False,
        False,
        False,
    ]
    assert signup_guard.free_models_withheld(1) is True and calls == [1, 2, 3, 4]  # cached

    def boom(_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "get_decision", boom)
    assert signup_guard.free_models_withheld(99) is False  # fails open


def test_gated_zero_balance_account_gets_402_on_a_free_model_when_restricted(monkeypatch):
    from fastapi import HTTPException

    from src.services import provider_failover

    monkeypatch.setattr(provider_failover, "_is_known_free_model", lambda _m: True)
    monkeypatch.setattr(provider_failover, "_free_providers_for_model", lambda _m: {"openrouter"})
    chain = ["openrouter"]
    restrict = provider_failover.restrict_chain_for_zero_balance_free_model
    user = {"id": 1, "purchased_credits": 0, "subscription_allowance": 0}

    monkeypatch.setattr(signup_guard, "free_models_withheld", lambda _id: False)
    assert restrict("x/y:free", chain, user=user, is_anonymous=False) == chain

    monkeypatch.setattr(signup_guard, "free_models_withheld", lambda _id: True)
    with pytest.raises(HTTPException) as refused:
        restrict("x/y:free", chain, user=user, is_anonymous=False)
    assert refused.value.status_code == 402
    # Credits lift it: a funded account is never looked up.
    funded = {**user, "purchased_credits": 5}
    assert restrict("x/y:free", chain, user=funded, is_anonymous=False) == chain
