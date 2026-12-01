"""Provider accounts out of credit: list current outages, clear one after a top-up.

- GET  /admin/provider-outages: open (not cleared) rows of ``provider_budget_events``
  seen in the last ``window_hours`` (default 24), grouped by provider.
- POST /admin/provider-outages/{provider}/clear: mark the provider's rows cleared and
  re-arm its "provider_out_of_credit" alert, so a new failure alerts at once.

Admin only (``require_admin_or_env_key``). Rows hold only gateway-owned fields
(provider, reason constant, our model id, counts, times), never upstream error text.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from src.config import Config
from src.security.deps import require_admin_or_env_key

logger = logging.getLogger(__name__)

router = APIRouter()

_PROVIDER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
_PROVIDER_RE = re.compile(_PROVIDER_PATTERN)


def _group(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per provider: its reasons, earliest first_seen, latest last_seen."""
    by_provider: dict[str, dict[str, Any]] = {}
    for row in rows:
        provider = str(row.get("provider") or "unknown")
        entry = by_provider.setdefault(
            provider,
            {
                "provider": provider,
                "reasons": [],
                "first_seen": None,
                "last_seen": None,
                "occurrences": 0,
                "sample_model": None,
            },
        )
        reason = row.get("reason")
        if reason and reason not in entry["reasons"]:
            entry["reasons"].append(reason)
        first, last = row.get("first_seen_at"), row.get("last_seen_at")
        if first and (entry["first_seen"] is None or str(first) < str(entry["first_seen"])):
            entry["first_seen"] = first
        if last and (entry["last_seen"] is None or str(last) > str(entry["last_seen"])):
            entry["last_seen"] = last
        entry["occurrences"] += int(row.get("occurrences") or 0)
        entry["sample_model"] = entry["sample_model"] or row.get("sample_model")
    return sorted(by_provider.values(), key=lambda e: str(e["last_seen"] or ""), reverse=True)


@router.get("/admin/provider-outages", tags=["admin"])
async def list_provider_outages(
    window_hours: int = Query(24, ge=1, le=24 * 30),
    _admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    from src.db.provider_budget_events import list_open_outages

    try:
        rows = await asyncio.to_thread(list_open_outages, window_hours)
    except Exception as e:  # noqa: BLE001
        logger.error("provider outages read failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Provider outage data unavailable") from e

    return {
        "success": True,
        "data": {
            "window_hours": window_hours,
            "outages": _group(rows),
            "alert_email_configured": bool((Config.SPEND_GUARD_ALERT_EMAIL or "").strip()),
        },
    }


@router.post("/admin/provider-outages/{provider}/clear", tags=["admin"])
async def clear_provider_outage(
    request: Request,
    provider: str = Path(..., min_length=1, max_length=128, pattern=_PROVIDER_PATTERN),
    admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    from src.db.audit import record_audit
    from src.db.provider_budget_events import clear_outage
    from src.services.provider_budget_alerts import forget_alert

    if not _PROVIDER_RE.match(provider):  # defence in depth; Path() already checks
        raise HTTPException(status_code=400, detail="Invalid provider")

    try:
        cleared = await asyncio.to_thread(clear_outage, provider)
    except Exception as e:  # noqa: BLE001
        logger.error("provider outage clear failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Could not clear provider outage") from e

    forget_alert(provider)
    await asyncio.to_thread(
        record_audit,
        admin_user,
        "provider_outage.cleared",
        "provider",
        provider,
        request,
        {"rows_cleared": cleared},
    )
    logger.info("provider outage cleared: provider=%s rows=%s", provider, cleared)
    return {"success": True, "provider": provider, "cleared": cleared}
