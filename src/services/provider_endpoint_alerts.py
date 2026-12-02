"""Admin alert when a provider key was withheld ("provider_endpoint_blocked").

``src/security/upstream_guard.py`` refuses to attach a provider key to a
request whose destination, or whose key env var, is not on the code allowlist.
The request is not sent; this module tells the team through the spend guard
alert channel (``SPEND_GUARD_ALERT`` log line + Sentry + email to
``SPEND_GUARD_ALERT_EMAIL``), deduped to one alert per provider per hour across
replicas (``spend_guard_claim_alert``).

Same two rules as ``provider_auth_alerts``:

* **Never on the caller's path.** ``report_provider_endpoint_blocked`` checks an
  in-process cooldown and hands delivery to a background thread. It never
  raises and never waits.
* **Slug, reason code and hostname only.** No URL path or query, no header, no
  key or env var value.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

logger = logging.getLogger(__name__)

PROVIDER_ENDPOINT_ALERT_COOLDOWN_SECONDS = 3600

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="provider-endpoint-alert")
_alerted_at: dict[str, float] = {}
_lock = threading.Lock()


def _submit(fn: Any, *args: Any) -> None:
    """Hand work to the background thread. Tests replace this to run it inline."""
    _executor.submit(fn, *args)


def report_provider_endpoint_blocked(
    slug: str | None,
    *,
    reason: str,
    hostname: str | None = None,
    source: str | None = None,
) -> bool:
    """Queue a "provider_endpoint_blocked" alert. Returns True if one was queued.

    Never raises and never blocks; callers must not act on the return value.
    """
    try:
        provider = str(slug or "unknown")[:128]
        now = time.monotonic()
        with _lock:
            last = _alerted_at.get(provider)
            if last is not None and (now - last) < PROVIDER_ENDPOINT_ALERT_COOLDOWN_SECONDS:
                return False
            _alerted_at[provider] = now
        _submit(
            _deliver,
            provider,
            str(reason)[:64],
            str(hostname)[:253] if hostname else None,
            str(source)[:64] if source else None,
        )
        return True
    except Exception:  # noqa: BLE001 - alerting must never break a caller
        logger.warning("Could not queue provider_endpoint_blocked alert", exc_info=True)
        return False


def _deliver(provider: str, reason: str, hostname: str | None, source: str | None) -> bool:
    """Claim and send the alert. Runs on the background thread. Never raises."""
    try:
        from src.services.spend_guard import alerts as spend_alerts

        alert = spend_alerts.SpendAlert(
            kind=spend_alerts.KIND_PROVIDER_ENDPOINT_BLOCKED,
            subject=provider,
            title=f"Provider key withheld, destination not allowed: {provider}",
            amount_usd=None,
            lines=[
                f"Provider: {provider}",
                f"Reason: {reason}",
                f"Host: {hostname or 'n/a'}",
                f"Code path: {source or 'unknown'}",
                "Nothing was sent. The providers row for this slug names a host or a key "
                "env var that is not on the code allowlist (src/security/upstream_guard.py).",
                "Check who changed the row (providers_audit), restore it, and rotate the "
                "provider key if the change was not made by the team.",
            ],
            details={
                "provider": provider,
                "reason": reason,
                "hostname": hostname,
                "source": source,
            },
            cooldown_s=PROVIDER_ENDPOINT_ALERT_COOLDOWN_SECONDS,
        )
        result = spend_alerts.deliver(alert)
        return not result.deduped
    except Exception:  # noqa: BLE001 - a failed alert must not kill the worker
        logger.warning(
            "provider_endpoint_blocked alert failed (provider=%s)", provider, exc_info=True
        )
        with _lock:
            # Let the next refusal try again rather than going quiet for an hour.
            _alerted_at.pop(provider, None)
        return False


def forget_alert(provider: str) -> None:
    """Let the next refusal for ``provider`` alert again on this replica."""
    with _lock:
        _alerted_at.pop(provider, None)
