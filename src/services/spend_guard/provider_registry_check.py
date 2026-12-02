"""Provider registry check: every ``providers`` row against the code allowlist.

The ``providers`` table names, per provider, the URLs its key is sent to and
the env var that holds the key. ``src/security/upstream_guard.py`` refuses, at
the point of use, anything not on its code allowlist. This job looks at the
rows themselves on the spend guard schedule, so a row that would be refused is
reported even before anything tries to use it.

* A violation on an **active** row raises the ``provider_registry_tampered``
  ops alert through the spend guard channel. Dedupe: one alert per slug per
  set of violations per day (a changed set alerts again at once).
* A violation on an inactive row is listed but not alerted: the gateway
  registry only loads active rows, and activating the row alerts on the next
  run.

The result carries slug, field name, reason code and hostname only: never a
URL path or query, never an env var value.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any

from src.security.upstream_guard import check_provider_row, safe_slug
from src.services.spend_guard import alerts

logger = logging.getLogger(__name__)

STATE_PROVIDER_REGISTRY = "provider_registry"
REGISTRY_ALERT_COOLDOWN_SECONDS = 24 * 3600


def evaluate_rows(rows: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """Pure check of *rows*. No alerts, no database."""
    violations: list[dict[str, Any]] = []
    for row in rows:
        active = bool(row.get("is_active"))
        for violation in check_provider_row(row):
            violations.append({**violation.to_dict(), "active": active})
    violations.sort(key=lambda v: (not v["active"], v["slug"], v["field"]))
    active_count = sum(1 for v in violations if v["active"])
    return {
        "checked_at": now.isoformat(),
        "rows_checked": len(rows),
        "ok": active_count == 0,
        "active_violations": active_count,
        "inactive_violations": len(violations) - active_count,
        "violations": violations,
    }


def _digest(items: list[dict[str, Any]]) -> str:
    text = "|".join(sorted(f"{v['field']}={v['reason']}={v.get('hostname') or ''}" for v in items))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _alert(slug: str, items: list[dict[str, Any]]) -> alerts.SpendAlert:
    lines = [
        f"{v['field']}: {v['reason']}" + (f" (host {v['hostname']})" if v.get("hostname") else "")
        for v in items
    ]
    lines.append(
        "The gateway refuses to send this provider's key while the row looks like this. "
        "Check who changed it (providers_audit), restore the row, and rotate the provider "
        "key if the change was not made by the team."
    )
    return alerts.SpendAlert(
        kind=alerts.KIND_PROVIDER_REGISTRY_TAMPERED,
        subject=f"{slug}:{_digest(items)}",
        title=f"providers row for {slug} is outside the code allowlist",
        amount_usd=None,
        lines=lines,
        details={"provider": slug, "violations": items},
        cooldown_s=REGISTRY_ALERT_COOLDOWN_SECONDS,
    )


def run_provider_registry_check(
    now: datetime, rows: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Load every providers row, check it, alert on active violations, save the
    snapshot for GET /admin/spend-guard. Raises if the rows cannot be read."""
    from src.db import spend_guard as db

    if rows is None:
        rows = db.list_provider_registry_rows()
    result = evaluate_rows(rows, now)

    by_slug: dict[str, list[dict[str, Any]]] = {}
    for violation in result["violations"]:
        if violation["active"]:
            by_slug.setdefault(safe_slug(violation["slug"]), []).append(violation)
    sent = 0
    for slug, items in sorted(by_slug.items()):
        logger.warning(
            "Provider registry check: slug=%s fields=%s",
            slug,
            ",".join(sorted({v["field"] for v in items})),
        )
        if alerts.deliver(_alert(slug, items)).claimed:
            sent += 1
    result["alerts_sent"] = sent

    try:
        db.save_state(STATE_PROVIDER_REGISTRY, result, now)
    except Exception as e:  # noqa: BLE001 - the snapshot is for the admin page only
        logger.warning("Provider registry check: could not save state: %s", type(e).__name__)
    return result
