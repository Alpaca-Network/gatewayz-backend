"""Admin alert when a provider rejects Gatewayz's OWN API key ("provider_auth_failed").

A revoked or rotated platform key takes every model on that provider down until
someone replaces it, and the callers can do nothing about it. They get a 503
``provider_unavailable`` (``provider_failover.provider_credentials_unavailable``);
this module tells the team, through the spend guard alert channel
(``SPEND_GUARD_ALERT`` log line + Sentry + email to ``SPEND_GUARD_ALERT_EMAIL``),
deduped to one alert per provider per hour across replicas
(``spend_guard_claim_alert``).

Two rules:

* **Never on the request path.** ``report_provider_auth_failed`` only checks an
  in-process cooldown and hands the delivery (a database claim and an email) to
  a dedicated background thread. It never raises and never waits.
* **Nothing from the upstream body.** Provider auth errors quote key fragments
  ("Incorrect API key provided: sk-proj-...abcd"). The alert carries only the
  provider slug and the model id, both ours.

BYOK requests never reach here: a customer's own key being rejected is the
customer's problem, not an outage.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

logger = logging.getLogger(__name__)

PROVIDER_AUTH_ALERT_COOLDOWN_SECONDS = 3600

# One worker: at most one delivery per provider per hour per replica.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="provider-auth-alert")
_alerted_at: dict[str, float] = {}
_lock = threading.Lock()


def _submit(fn: Any, *args: Any) -> None:
    """Hand work to the background thread. Tests replace this to run it inline."""
    _executor.submit(fn, *args)


def report_provider_auth_failed(provider: str | None, model: str | None) -> bool:
    """Queue a "provider_auth_failed" alert. Returns True if one was queued.

    Never raises and never blocks; callers must not act on the return value.
    """
    try:
        provider_name = str(provider or "unknown")[:128]
        now = time.monotonic()
        with _lock:
            last = _alerted_at.get(provider_name)
            if last is not None and (now - last) < PROVIDER_AUTH_ALERT_COOLDOWN_SECONDS:
                return False
            _alerted_at[provider_name] = now
        _submit(_deliver, provider_name, str(model) if model else None)
        return True
    except Exception:  # noqa: BLE001 - alerting must never break a request
        logger.warning("Could not queue provider_auth_failed alert", exc_info=True)
        return False


def _deliver(provider: str, model: str | None) -> bool:
    """Claim and send the alert. Runs on the background thread. Never raises."""
    try:
        from src.services.spend_guard import alerts as spend_alerts

        alert = spend_alerts.SpendAlert(
            kind=spend_alerts.KIND_PROVIDER_AUTH_FAILED,
            subject=provider,
            title=f"Provider rejected Gatewayz's API key: {provider}",
            amount_usd=None,
            lines=[
                f"Provider: {provider}",
                f"Model: {model or 'unknown'}",
                "The provider answered 401/403 to our platform key (revoked, rotated "
                "or expired). Every request it serves fails over or gets a 503 "
                "provider_unavailable until the key is replaced.",
                "Fix: set a valid key for this provider in the deployment env, then "
                "redeploy.",
            ],
            details={"provider": provider, "model": model},
            cooldown_s=PROVIDER_AUTH_ALERT_COOLDOWN_SECONDS,
        )
        result = spend_alerts.deliver(alert)
        return not result.deduped
    except Exception:  # noqa: BLE001 - a failed alert must not kill the worker
        logger.warning("provider_auth_failed alert failed (provider=%s)", provider, exc_info=True)
        with _lock:
            # Let the next failure try again rather than going quiet for an hour.
            _alerted_at.pop(provider, None)
        return False


def forget_alert(provider: str) -> None:
    """Let the next failure for ``provider`` alert again on this replica."""
    with _lock:
        _alerted_at.pop(provider, None)
