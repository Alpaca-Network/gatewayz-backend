"""Spend guard alert delivery: dedupe, structured log, Sentry, email.

Every alert that passes the dedupe gate is:

1. logged at ERROR as one ``SPEND_GUARD_ALERT {json}`` line (log-based alerting
   can match on the prefix);
2. captured to Sentry;
3. emailed to ``SPEND_GUARD_ALERT_EMAIL`` through ``src.services.email``
   (Resend). Unset: an extra ERROR line says so, nothing is sent.

Dedupe: one alert per (kind, subject) per ``SPEND_GUARD_DEDUPE_HOURS`` (or the
alert's own ``cooldown_s``),
claimed atomically in the database (``spend_guard_claim_alert``) so several
API replicas send it once. If the claim itself fails (database down) the
alert is delivered anyway: a duplicate is better than a missed leak.
"""

from __future__ import annotations

import html
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from src.config import Config

logger = logging.getLogger(__name__)

KIND_PROVIDER_GAP = "provider_gap"
KIND_PROVIDER_ERROR = "provider_cost_api_error"
KIND_UNBACKED = "unbacked_usage"
KIND_UNBILLED = "unbilled_usage"
# One of our provider accounts is out of credit / over its spend limit
# (src/services/provider_budget_alerts.py). Subject = provider slug.
KIND_PROVIDER_OUT_OF_CREDIT = "provider_out_of_credit"
# A provider rejected Gatewayz's OWN API key (upstream 401/403: revoked, rotated,
# expired). src/services/provider_auth_alerts.py. Subject = provider slug.
KIND_PROVIDER_AUTH_FAILED = "provider_auth_failed"
# A provider key was NOT sent because the destination or the key's env var is
# not on the code allowlist (src/security/upstream_guard.py). Subject = slug.
KIND_PROVIDER_ENDPOINT_BLOCKED = "provider_endpoint_blocked"
# The scheduled check found providers rows that break the same allowlist
# (src/services/spend_guard/provider_registry_check.py). Subject = slug + digest.
KIND_PROVIDER_REGISTRY_TAMPERED = "provider_registry_tampered"

SUBJECT_PREFIX = "[Gatewayz spend guard]"


@dataclass
class SpendAlert:
    kind: str
    subject: str
    title: str
    amount_usd: float | None
    lines: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    # Dedupe window for this alert; None = SPEND_GUARD_DEDUPE_HOURS.
    cooldown_s: int | None = None


@dataclass
class DeliveryResult:
    claimed: bool
    deduped: bool = False
    emailed: bool = False
    email_error: str | None = None


def cooldown_seconds() -> int:
    return max(0, int(float(Config.SPEND_GUARD_DEDUPE_HOURS) * 3600))


def claim(alert: SpendAlert, claim_fn: Callable[..., bool] | None = None) -> bool:
    """True when this alert should go out now (dedupe gate). Fails open."""
    if claim_fn is None:
        from src.db import spend_guard as db

        claim_fn = db.claim_alert
    try:
        cooldown = cooldown_seconds() if alert.cooldown_s is None else max(0, alert.cooldown_s)
        return bool(claim_fn(alert.kind, alert.subject, cooldown, alert.amount_usd))
    except Exception as e:  # noqa: BLE001 - never let the gate swallow an alert
        logger.warning(
            "Spend guard: dedupe claim failed for %s/%s (%s); sending anyway",
            alert.kind,
            alert.subject,
            type(e).__name__,
        )
        return True


def _email_body(alert: SpendAlert) -> tuple[str, str]:
    text = "\n".join([alert.title, "", *alert.lines])
    items = "".join(f"<li>{html.escape(line)}</li>" for line in alert.lines)
    body = f"<p><strong>{html.escape(alert.title)}</strong></p><ul>{items}</ul>"
    return body, text


def send(
    alert: SpendAlert,
    send_email_fn: Callable[..., Any] | None = None,
    reply_to: str | None = None,
) -> DeliveryResult:
    """Deliver an alert that already passed ``claim``."""
    record = {
        "kind": alert.kind,
        "subject": alert.subject,
        "amount_usd": alert.amount_usd,
        "title": alert.title,
        "details": alert.details,
    }
    logger.error("SPEND_GUARD_ALERT %s", json.dumps(record, default=str, sort_keys=True))

    try:
        import sentry_sdk

        sentry_sdk.capture_message(
            f"Spend guard: {alert.title}",
            level="error",
            extras=record,
        )
    except Exception as e:  # noqa: BLE001 - alerting must not break the job
        logger.warning("Spend guard: Sentry capture failed: %s", type(e).__name__)

    result = DeliveryResult(claimed=True)
    recipient = (Config.SPEND_GUARD_ALERT_EMAIL or "").strip()
    if not recipient:
        logger.error(
            "Spend guard: SPEND_GUARD_ALERT_EMAIL not set, alert %s/%s not emailed",
            alert.kind,
            alert.subject,
        )
        result.email_error = "not_configured"
        return result

    if send_email_fn is None:
        from src.services.email import send_email as send_email_fn
    html_body, text_body = _email_body(alert)
    extra: dict[str, Any] = {"reply_to": reply_to} if reply_to else {}
    try:
        outcome = send_email_fn(
            to=recipient,
            subject=f"{SUBJECT_PREFIX} {alert.title}",
            html=html_body,
            text=text_body,
            tags=[{"name": "category", "value": "spend_guard"}],
            **extra,
        )
        result.emailed = bool(getattr(outcome, "sent", False))
        result.email_error = getattr(outcome, "error", None)
    except Exception as e:  # noqa: BLE001
        result.email_error = type(e).__name__
    if not result.emailed:
        logger.error(
            "Spend guard: alert email failed for %s/%s: %s",
            alert.kind,
            alert.subject,
            result.email_error,
        )
    return result


def deliver(
    alert: SpendAlert,
    *,
    claim_fn: Callable[..., bool] | None = None,
    send_email_fn: Callable[..., Any] | None = None,
    before_send: Callable[[SpendAlert], None] | None = None,
) -> DeliveryResult:
    """Claim, then (optionally) run ``before_send`` -- e.g. auto-suspend -- then send."""
    if not claim(alert, claim_fn):
        logger.info("Spend guard: %s/%s already alerted recently", alert.kind, alert.subject)
        return DeliveryResult(claimed=False, deduped=True)
    if before_send is not None:
        before_send(alert)
    return send(alert, send_email_fn)
