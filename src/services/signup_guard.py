"""Sign-up guard: decides whether a new account receives the free sign-up grant.

Anyone may create an account and sign in. The free grant (trial credits, see
``trial_grant``) is only given when the sign-up looks like a real person. A
gated account is created normally, gets its API key and can add credits.

``evaluate_signup`` is the single entry point, called once per new account by
the sign-up routes. It never raises and never blocks a sign-up. A sign-up is
gated when any of these holds (reason code in brackets):

* no strong identity (``no_verified_identity``): the Privy account, read from
  Privy with the server credentials for the DID of the verified access token,
  has none of the linked-account types in ``SIGNUP_STRONG_IDENTITY_TYPES``.
  Linked accounts in the request body are client input and do not count unless
  ``SIGNUP_TRUST_CLIENT_IDENTITY`` is set. When Privy cannot be asked the
  reason is ``identity_unverifiable``.
* the email domain is blocked (``blocked_domain``): built-in disposable list,
  the ``signup_blocked_domains`` table and ``SIGNUP_BLOCKED_DOMAINS``, all
  matched on the domain and its subdomains.
* velocity (``ip_velocity`` / ``domain_velocity``): more sign-ups in 24 hours
  from one client address, or on one email domain that is not a major
  provider, than the configured maximum. Counted in Redis; without Redis the
  ``signup_decisions`` table is counted; without both the reason is
  ``velocity_unavailable``.
* optional deliverability check (``email_undeliverable``), off by default.

An unexpected fault inside the guard gives ``guard_error``: the account is
still created, without the free grant.

Nothing here logs an email address or a client address. Addresses are stored
only as a keyed hash.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from src.config import usage_limits
from src.utils.security_validators import BLOCKED_EMAIL_DOMAINS, TEMPORARY_EMAIL_DOMAINS

logger = logging.getLogger(__name__)

REASON_ELIGIBLE = "eligible"
REASON_GUARD_DISABLED = "guard_disabled"
REASON_NO_IDENTITY = "no_verified_identity"
REASON_IDENTITY_UNVERIFIABLE = "identity_unverifiable"
REASON_BLOCKED_DOMAIN = "blocked_domain"
REASON_IP_VELOCITY = "ip_velocity"
REASON_DOMAIN_VELOCITY = "domain_velocity"
REASON_VELOCITY_UNAVAILABLE = "velocity_unavailable"
REASON_EMAIL_UNDELIVERABLE = "email_undeliverable"
REASON_GUARD_ERROR = "guard_error"

GATED_REASONS = (
    REASON_NO_IDENTITY,
    REASON_IDENTITY_UNVERIFIABLE,
    REASON_BLOCKED_DOMAIN,
    REASON_IP_VELOCITY,
    REASON_DOMAIN_VELOCITY,
    REASON_VELOCITY_UNAVAILABLE,
    REASON_EMAIL_UNDELIVERABLE,
    REASON_GUARD_ERROR,
)

DECISION_ELIGIBLE = "eligible"
DECISION_GATED = "gated"

ALERT_KIND = "signup_abuse_wave"
ALERT_COOLDOWN_SECONDS = 3600

DEFAULT_MESSAGE = "Account created successfully"
GATED_MESSAGE = (
    "Trial credits are not available for this sign-up. Add credits to start using the API."
)

# Stored emails that stand in for "no email": never a verified identity.
PLACEHOLDER_EMAIL_DOMAINS = frozenset({"privy.user", "privy.placeholder", "wallet.placeholder"})

# Large consumer mail providers: exempt from the per-domain cap (many real
# people share them). They are still subject to every other rule.
MAJOR_EMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "yahoo.com",
        "ymail.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "proton.me",
        "protonmail.com",
        "pm.me",
        "aol.com",
        "gmx.com",
        "gmx.net",
        "gmx.de",
        "web.de",
        "zoho.com",
        "fastmail.com",
        "hey.com",
        "yandex.com",
        "yandex.ru",
        "qq.com",
        "163.com",
        "126.com",
        "naver.com",
        "tutanota.com",
        "tuta.io",
    }
)

DEFAULT_STRONG_IDENTITY_TYPES = ("email", "google", "apple", "github", "linkedin")

WINDOW_SECONDS = 24 * 60 * 60
_DOMAIN_TABLE_TTL_SECONDS = 60
_FREE_TIER_CACHE_SECONDS = 300
_ALERT_DB_CHECK_SECONDS = 60
_SET_HEADROOM = 50

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


# --- settings ----------------------------------------------------------------------


def _flag(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


def _int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Signup guard: %s is not a whole number, using %s", name, default)
        return default
    if value < 0:
        logger.warning("Signup guard: %s is negative, using %s", name, default)
        return default
    return value


def _csv(name: str) -> list[str]:
    return [p.strip().lower() for p in (os.environ.get(name) or "").split(",") if p.strip()]


def canonical_identity_type(account_type: str | None) -> str:
    """``google_oauth`` and ``google`` are the same identity type."""
    value = (account_type or "").strip().lower()
    return value[: -len("_oauth")] if value.endswith("_oauth") else value


@dataclass(frozen=True)
class Settings:
    enabled: bool
    require_identity: bool
    strong_identity_types: tuple[str, ...]
    trust_client_identity: bool
    env_blocked_domains: tuple[str, ...]
    extra_major_domains: tuple[str, ...]
    max_per_ip_per_day: int
    max_per_domain_per_day: int
    email_validation_enabled: bool
    alert_gated_per_hour: int
    restrict_free_models: bool


def settings() -> Settings:
    """Read from the environment on every call (no restart to change a threshold)."""
    types = tuple(canonical_identity_type(t) for t in _csv("SIGNUP_STRONG_IDENTITY_TYPES"))
    return Settings(
        enabled=_flag("SIGNUP_GUARD_ENABLED", True),
        require_identity=_flag("SIGNUP_REQUIRE_VERIFIED_IDENTITY", True),
        strong_identity_types=types or DEFAULT_STRONG_IDENTITY_TYPES,
        trust_client_identity=_flag("SIGNUP_TRUST_CLIENT_IDENTITY", False),
        env_blocked_domains=tuple(normalize_domain(d) for d in _csv("SIGNUP_BLOCKED_DOMAINS")),
        extra_major_domains=tuple(normalize_domain(d) for d in _csv("SIGNUP_MAJOR_EMAIL_DOMAINS")),
        max_per_ip_per_day=_int("SIGNUP_MAX_PER_IP_PER_DAY", 3),
        max_per_domain_per_day=_int("SIGNUP_MAX_PER_DOMAIN_PER_DAY", 20),
        email_validation_enabled=_flag("SIGNUP_EMAIL_VALIDATION_ENABLED", False),
        alert_gated_per_hour=_int("SIGNUP_ALERT_GATED_PER_HOUR", 50),
        restrict_free_models=_flag("SIGNUP_GUARD_RESTRICT_FREE_MODELS", False),
    )


def config_snapshot() -> dict[str, Any]:
    """Current settings for the admin page. No secrets, no addresses."""
    from src.config import Config

    s = settings()
    return {
        "enabled": s.enabled,
        "require_verified_identity": s.require_identity,
        "strong_identity_types": list(s.strong_identity_types),
        "trust_client_identity": s.trust_client_identity,
        "privy_lookup_configured": bool(Config.PRIVY_APP_ID and Config.PRIVY_APP_SECRET),
        "max_per_ip_per_day": s.max_per_ip_per_day,
        "max_per_domain_per_day": s.max_per_domain_per_day,
        "builtin_blocked_domains": len(TEMPORARY_EMAIL_DOMAINS | BLOCKED_EMAIL_DOMAINS),
        "env_blocked_domains": list(s.env_blocked_domains),
        "major_email_domains": len(major_domains(s)),
        "email_validation_enabled": s.email_validation_enabled,
        "alert_gated_per_hour": s.alert_gated_per_hour,
        "restrict_free_models": s.restrict_free_models,
        "ip_hash_salt_configured": bool((os.environ.get("SIGNUP_IP_HASH_SALT") or "").strip()),
        "trial_credits_usd": float(usage_limits.TRIAL_CREDITS_AMOUNT),
    }


# --- domains -----------------------------------------------------------------------


def normalize_domain(value: str | None) -> str:
    return (value or "").strip().lower().strip(".")


def email_domain(email: str | None) -> str | None:
    """Lower-cased domain of an email address, or None."""
    if not email or "@" not in email:
        return None
    return normalize_domain(email.rsplit("@", 1)[1]) or None


def is_placeholder_email(email: str | None) -> bool:
    """True for a missing email or one of the stand-in addresses stored for it."""
    domain = email_domain(email)
    return domain is None or domain in PLACEHOLDER_EMAIL_DOMAINS


def domain_matches(domain: str, blocked: Any) -> bool:
    """``domain`` is on ``blocked`` itself or is a subdomain of an entry."""
    labels = domain.split(".")
    return any(".".join(labels[i:]) in blocked for i in range(len(labels) - 1))


def major_domains(s: Settings | None = None) -> frozenset[str]:
    s = s or settings()
    return MAJOR_EMAIL_DOMAINS | frozenset(s.extra_major_domains)


_table_cache: dict[str, Any] = {"at": 0.0, "domains": frozenset()}
_table_lock = threading.Lock()


def table_blocked_domains(force: bool = False) -> frozenset[str]:
    """Domains in ``signup_blocked_domains``, cached per process for a minute.

    A read failure keeps the last known list: the built-in and environment
    lists still apply.
    """
    now = time.monotonic()
    with _table_lock:
        fresh = now - _table_cache["at"] < _DOMAIN_TABLE_TTL_SECONDS
        if fresh and not force and _table_cache["at"]:
            return _table_cache["domains"]
    try:
        from src.db import signup_guard as db

        domains = frozenset(normalize_domain(r.get("domain")) for r in db.list_blocked_domains())
    except Exception as e:  # noqa: BLE001 - the other lists still apply
        logger.warning("Signup guard: blocked-domain table unreadable (%s)", type(e).__name__)
        with _table_lock:
            _table_cache["at"] = now
            return _table_cache["domains"]
    with _table_lock:
        _table_cache["at"] = now
        _table_cache["domains"] = domains
    return domains


def blocked_domain_source(domain: str | None, s: Settings | None = None) -> str | None:
    """``builtin`` | ``env`` | ``table`` when the domain is blocked, else None."""
    domain = normalize_domain(domain)
    if not domain:
        return None
    s = s or settings()
    if domain_matches(domain, TEMPORARY_EMAIL_DOMAINS) or domain_matches(
        domain, BLOCKED_EMAIL_DOMAINS
    ):
        return "builtin"
    if s.env_blocked_domains and domain_matches(domain, frozenset(s.env_blocked_domains)):
        return "env"
    table = table_blocked_domains()
    if table and domain_matches(domain, table):
        return "table"
    return None


# --- client address ------------------------------------------------------------------


def hash_ip(client_ip: str | None) -> str | None:
    """Keyed hash of the client address (IPv6 by /64). Never reversible to the address."""
    if not client_ip or client_ip == "unknown":
        return None
    from src.services.anonymous_rate_limiter import _bucket_ip

    salt = (
        os.environ.get("SIGNUP_IP_HASH_SALT")
        or os.environ.get("KEY_HASH_SALT")
        or "gatewayz-signup-guard"
    )
    digest = hmac.new(
        salt.encode(), f"signup-ip:{_bucket_ip(client_ip)}".encode(), hashlib.sha256
    ).hexdigest()
    return digest[:32]


# --- identity ------------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    # "privy_api" (read from Privy server-side), "client" (request body, only
    # when SIGNUP_TRUST_CLIENT_IDENTITY is set), "unavailable" or "none".
    source: str
    types: tuple[str, ...] = ()
    strong: bool = False
    verified_emails: tuple[str, ...] = ()


def _account_field(account: Any, name: str) -> Any:
    if isinstance(account, dict):
        return account.get(name)
    return getattr(account, name, None)


def _explicitly_unverified(account: Any) -> bool:
    if isinstance(account, dict):
        if "verified" in account and account.get("verified") is False:
            return True
        return "verified_at" in account and account.get("verified_at") is None
    return False


def _identity_from_accounts(
    accounts: Any, *, is_guest: bool, source: str, strong_types: tuple[str, ...]
) -> Identity:
    types: list[str] = []
    emails: list[str] = []
    for account in accounts if isinstance(accounts, list) else []:
        if _explicitly_unverified(account):
            continue
        kind = canonical_identity_type(_account_field(account, "type"))
        if not kind:
            continue
        types.append(kind)
        if kind not in strong_types:
            continue
        # Privy's email account carries the address in ``address``; the OAuth
        # accounts carry the provider's email in ``email``.
        for name in ("address", "email") if kind == "email" else ("email",):
            value = _account_field(account, name)
            if isinstance(value, str) and "@" in value:
                emails.append(value.strip().lower())
                break
    strong = (not is_guest) and any(t in strong_types for t in types)
    return Identity(
        source=source,
        types=tuple(sorted(set(types))),
        strong=strong,
        verified_emails=tuple(dict.fromkeys(emails)),
    )


async def resolve_identity(
    *,
    privy_user_id: str | None,
    token_verified: bool,
    linked_accounts: Any,
    is_guest: bool,
    s: Settings,
) -> Identity:
    """Which identity this sign-up has proven.

    The Privy access token proves the DID only. The linked accounts are read
    from Privy for that DID; the copy in the request body is client input.
    """
    if privy_user_id and token_verified:
        from src.services import privy_migration

        privy_user = await privy_migration._fetch_privy_user(privy_user_id)
        if isinstance(privy_user, dict):
            return _identity_from_accounts(
                privy_user.get("linked_accounts"),
                is_guest=bool(privy_user.get("is_guest")),
                source="privy_api",
                strong_types=s.strong_identity_types,
            )
    if privy_user_id and s.trust_client_identity:
        return _identity_from_accounts(
            linked_accounts,
            is_guest=bool(is_guest),
            source="client",
            strong_types=s.strong_identity_types,
        )
    return Identity(source="unavailable" if privy_user_id else "none")


# --- velocity --------------------------------------------------------------------------


def _redis():
    try:
        from src.config.redis_config import get_redis_client

        return get_redis_client()
    except Exception:  # noqa: BLE001
        return None


def _bump(redis_client: Any, key: str, ttl: int) -> int:
    count = int(redis_client.incr(key))
    if count == 1:
        redis_client.expire(key, ttl)
    return count


def _bump_distinct(redis_client: Any, key: str, member: str, ttl: int, limit: int) -> int:
    """Add ``member`` to the set at ``key`` and return how many it holds.

    A set, not a counter, so a repeated request for the same account is counted
    once. The set stops growing a little past ``limit``.
    """
    size = int(redis_client.scard(key))
    if size > limit + _SET_HEADROOM:
        return size + 1
    added = int(redis_client.sadd(key, member))
    if size == 0:
        redis_client.expire(key, ttl)
    return size + added


def _count(column: str, value: str, subject: str, limit: int) -> int:
    """How many accounts signed up in 24 hours with ``column = value``, this one included.

    Redis first. Without Redis: rows in ``signup_decisions`` (indexed) plus
    this one. Raises when neither can be read.
    """
    redis_client = _redis()
    if redis_client is not None:
        try:
            key = f"signup_guard:{column}:{value}"
            return _bump_distinct(redis_client, key, subject, WINDOW_SECONDS, limit)
        except Exception as e:  # noqa: BLE001 - fall back to the database
            logger.warning("Signup guard: Redis counter failed (%s)", type(e).__name__)
    from src.db import signup_guard as db

    since = datetime.now(UTC) - timedelta(seconds=WINDOW_SECONDS)
    return db.count_recent(column, value, since) + 1


def _velocity_reasons(
    ip_hash: str | None, domain: str | None, subject: str, s: Settings
) -> list[str]:
    reasons: list[str] = []
    unavailable = False
    if ip_hash:
        try:
            limit = s.max_per_ip_per_day
            if _count("ip_hash", ip_hash, subject, limit) > limit:
                reasons.append(REASON_IP_VELOCITY)
        except Exception as e:  # noqa: BLE001
            logger.warning("Signup guard: address count unavailable (%s)", type(e).__name__)
            unavailable = True
    if domain and domain not in PLACEHOLDER_EMAIL_DOMAINS and domain not in major_domains(s):
        try:
            limit = s.max_per_domain_per_day
            if _count("email_domain", domain, subject, limit) > limit:
                reasons.append(REASON_DOMAIN_VELOCITY)
        except Exception as e:  # noqa: BLE001
            logger.warning("Signup guard: domain count unavailable (%s)", type(e).__name__)
            unavailable = True
    if unavailable:
        # Sign-in is not affected; the free grant is withheld until counted.
        reasons.append(REASON_VELOCITY_UNAVAILABLE)
    return reasons


# --- decision ----------------------------------------------------------------------------


@dataclass(frozen=True)
class SignupDecision:
    eligible: bool
    reason: str
    reasons: tuple[str, ...] = ()
    ip_hash: str | None = None
    email_domain: str | None = None
    auth_method: str | None = None
    identity_source: str = "none"
    identity_types: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def decision(self) -> str:
        return DECISION_ELIGIBLE if self.eligible else DECISION_GATED


@dataclass(frozen=True)
class TrialGrant:
    credits: float
    subscription_status: str
    withheld: bool


def trial_grant(decision: SignupDecision | None) -> TrialGrant:
    """What the new account is created with.

    An eligible sign-up gets the standard grant, ``TRIAL_CREDITS_AMOUNT``
    (src/config/usage_limits.py). A gated one gets no credits. Both are created
    with the standard ``inactive`` subscription status.
    """
    standard = float(usage_limits.TRIAL_CREDITS_AMOUNT)
    if decision is None or decision.eligible:
        return TrialGrant(credits=standard, subscription_status="inactive", withheld=False)
    return TrialGrant(credits=0.0, subscription_status="inactive", withheld=standard > 0)


def signup_message(decision: SignupDecision | None) -> str:
    """Response message for a new account. Never says which rule applied."""
    return GATED_MESSAGE if trial_grant(decision).withheld else DEFAULT_MESSAGE


async def _email_undeliverable(emails: list[str]) -> bool:
    from src.services.email_verification import verify_email

    for email in emails:
        try:
            result = await verify_email(email)
        except Exception as e:  # noqa: BLE001 - an outage of the checker gates nobody
            logger.warning("Signup guard: email check failed (%s)", type(e).__name__)
            continue
        if result.should_block or result.is_bot:
            return True
    return False


async def evaluate_signup(
    *,
    email: str | None,
    client_ip: str | None,
    auth_method: str | None = None,
    privy_user_id: str | None = None,
    token_verified: bool = False,
    linked_accounts: Any = None,
    is_guest: bool = False,
    account_ref: str | None = None,
) -> SignupDecision:
    """Decide whether a new account gets the free sign-up grant. Never raises.

    ``account_ref`` identifies the account being created when there is no Privy
    DID (a wallet address); it is only hashed, to count a repeated request once.
    """
    try:
        return await _evaluate(
            email=email,
            client_ip=client_ip,
            auth_method=auth_method,
            privy_user_id=privy_user_id,
            token_verified=token_verified,
            linked_accounts=linked_accounts,
            is_guest=is_guest,
            account_ref=account_ref,
        )
    except Exception as e:  # noqa: BLE001 - a guard fault must never break sign-up
        logger.error("Signup guard: evaluation failed (%s); no free grant", type(e).__name__)
        return SignupDecision(
            eligible=False,
            reason=REASON_GUARD_ERROR,
            reasons=(REASON_GUARD_ERROR,),
            auth_method=auth_method,
            details={"error": type(e).__name__},
        )


async def _evaluate(
    *,
    email: str | None,
    client_ip: str | None,
    auth_method: str | None,
    privy_user_id: str | None,
    token_verified: bool,
    linked_accounts: Any,
    is_guest: bool,
    account_ref: str | None,
) -> SignupDecision:
    s = settings()
    claimed_domain = None if is_placeholder_email(email) else email_domain(email)
    if not s.enabled:
        return SignupDecision(
            eligible=True,
            reason=REASON_GUARD_DISABLED,
            email_domain=claimed_domain,
            auth_method=auth_method,
        )

    reasons: list[str] = []
    details: dict[str, Any] = {}

    identity = await resolve_identity(
        privy_user_id=privy_user_id,
        token_verified=token_verified,
        linked_accounts=linked_accounts,
        is_guest=is_guest,
        s=s,
    )
    if s.require_identity and not identity.strong:
        reasons.append(
            REASON_IDENTITY_UNVERIFIABLE if identity.source == "unavailable" else REASON_NO_IDENTITY
        )

    # Domains to judge: the verified addresses, plus the address stored on the
    # account (client input, so it can only add a reason, never remove one).
    verified_domains = [d for d in (email_domain(e) for e in identity.verified_emails) if d]
    domains = list(dict.fromkeys(verified_domains + ([claimed_domain] if claimed_domain else [])))
    primary_domain = verified_domains[0] if verified_domains else claimed_domain

    for domain in domains:
        source = await asyncio.to_thread(blocked_domain_source, domain, s)
        if source:
            reasons.append(REASON_BLOCKED_DOMAIN)
            details["blocked_domain_source"] = source
            primary_domain = domain
            break

    ip_hash = hash_ip(client_ip)
    # The account being created, so a repeated request is not counted twice.
    ref = account_ref or privy_user_id or email or secrets.token_hex(8)
    subject = hashlib.sha256(ref.encode()).hexdigest()[:16]
    reasons.extend(await asyncio.to_thread(_velocity_reasons, ip_hash, primary_domain, subject, s))

    if s.email_validation_enabled and not reasons:
        candidates = list(identity.verified_emails)
        if not candidates and email and not is_placeholder_email(email):
            candidates = [email]
        if await _email_undeliverable(candidates):
            reasons.append(REASON_EMAIL_UNDELIVERABLE)

    decision = SignupDecision(
        eligible=not reasons,
        reason=reasons[0] if reasons else REASON_ELIGIBLE,
        reasons=tuple(reasons),
        ip_hash=ip_hash,
        email_domain=primary_domain,
        auth_method=auth_method,
        identity_source=identity.source,
        identity_types=identity.types,
        details=details,
    )
    logger.info(
        "Signup guard: decision=%s reason=%s identity_source=%s",
        decision.decision,
        decision.reason,
        decision.identity_source,
    )
    return decision


# --- recording and alerting ----------------------------------------------------------------


def record_signup(user_id: int, decision: SignupDecision | None) -> None:
    """Store the decision for the new account and check the alert. Never raises."""
    if decision is None or decision.reason == REASON_GUARD_DISABLED:
        return
    try:
        from src.db import signup_guard as db

        db.insert_decision(
            {
                "user_id": int(user_id),
                "decision": decision.decision,
                "reason": decision.reason,
                "details": {
                    **decision.details,
                    "reasons": list(decision.reasons),
                    "identity_types": list(decision.identity_types),
                    "trial_withheld": trial_grant(decision).withheld,
                },
                "ip_hash": decision.ip_hash,
                "email_domain": (decision.email_domain or "")[:255] or None,
                "auth_method": (decision.auth_method or "")[:64] or None,
                "identity_source": decision.identity_source,
            }
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "Signup guard: decision for user %s not stored (%s)", user_id, type(e).__name__
        )
    if not decision.eligible:
        try:
            maybe_alert()
        except Exception as e:  # noqa: BLE001
            logger.warning("Signup guard: alert check failed (%s)", type(e).__name__)


_last_db_alert_check = 0.0


def maybe_alert(now: datetime | None = None) -> bool:
    """Raise one ``signup_abuse_wave`` alert when gated sign-ups pass the hourly threshold.

    Called after each gated sign-up. Returns True when an alert was sent.
    """
    global _last_db_alert_check

    s = settings()
    threshold = s.alert_gated_per_hour
    if threshold <= 0:
        return False
    now = now or datetime.now(UTC)
    bucket = now.strftime("%Y%m%d%H")

    redis_client = _redis()
    counted = False
    if redis_client is not None:
        try:
            if _bump(redis_client, f"signup_guard:gated:{bucket}", 2 * 3600) <= threshold:
                return False
            counted = True
            # One replica builds the alert; the database claim below dedupes too.
            if not redis_client.set(f"signup_guard:alerted:{bucket}", "1", nx=True, ex=3600):
                return False
        except Exception as e:  # noqa: BLE001 - fall back to the database count
            logger.warning("Signup guard: Redis alert counter failed (%s)", type(e).__name__)
    if not counted:
        # No Redis: count in the database, at most once a minute per process.
        mono = time.monotonic()
        if _last_db_alert_check and mono - _last_db_alert_check < _ALERT_DB_CHECK_SECONDS:
            return False
        _last_db_alert_check = mono

    from src.db import signup_guard as db
    from src.services.spend_guard import alerts

    summary = db.summary(now - timedelta(hours=1), 5)
    gated = int(summary.get("gated") or 0)
    if not counted and gated <= threshold:
        return False
    by_reason = summary.get("by_reason") or {}
    top_domains = [
        {"domain": d.get("domain"), "gated": d.get("gated"), "signups": d.get("signups")}
        for d in (summary.get("top_domains") or [])[:5]
    ]
    lines = [
        f"Gated sign-ups in the last hour: {gated} (threshold {threshold})",
        f"All sign-ups in the last hour: {int(summary.get('total') or 0)}",
        "By reason: " + (", ".join(f"{k}={v}" for k, v in sorted(by_reason.items())) or "n/a"),
        "Top domains: "
        + (", ".join(f"{d['domain']} ({d['gated']} gated)" for d in top_domains) or "n/a"),
        "Review: GET /admin/signup-guard",
    ]
    alert = alerts.SpendAlert(
        kind=ALERT_KIND,
        subject="gated_signups_hourly",
        title=f"Sign-up wave: {gated} sign-ups gated in the last hour",
        amount_usd=None,
        lines=lines,
        details={
            "gated": gated,
            "total": int(summary.get("total") or 0),
            "threshold": threshold,
            "by_reason": by_reason,
            "top_domains": top_domains,
        },
        cooldown_s=ALERT_COOLDOWN_SECONDS,
    )
    return bool(alerts.deliver(alert).claimed)


# --- optional: free models for gated accounts ------------------------------------------------

_free_tier_cache: dict[int, tuple[float, bool]] = {}


def reset_caches() -> None:
    """Test helper."""
    global _last_db_alert_check

    _free_tier_cache.clear()
    _last_db_alert_check = 0.0
    with _table_lock:
        _table_cache["at"] = 0.0
        _table_cache["domains"] = frozenset()


def free_models_withheld(user_id: int | None) -> bool:
    """True when this account's sign-up was gated and no admin has cleared it.

    Only consulted when ``SIGNUP_GUARD_RESTRICT_FREE_MODELS`` is on. Fails open.
    """
    if user_id is None or not settings().restrict_free_models:
        return False
    now = time.monotonic()
    cached = _free_tier_cache.get(int(user_id))
    if cached and now - cached[0] < _FREE_TIER_CACHE_SECONDS:
        return cached[1]
    try:
        from src.db import signup_guard as db

        row = db.get_decision(int(user_id))
    except Exception as e:  # noqa: BLE001 - never block inference on a guard fault
        logger.warning("Signup guard: decision lookup failed (%s)", type(e).__name__)
        return False
    withheld = bool(
        row and row.get("decision") == DECISION_GATED and not row.get("trial_granted_at")
    )
    if len(_free_tier_cache) > 50_000:
        _free_tier_cache.clear()
    _free_tier_cache[int(user_id)] = (now, withheld)
    return withheld


def forget_user(user_id: int) -> None:
    _free_tier_cache.pop(int(user_id), None)
