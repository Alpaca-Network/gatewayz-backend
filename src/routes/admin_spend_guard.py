"""GET /admin/spend-guard: latest spend reconciliation per provider and the
accounts with the most usage not backed by paid money.

Read-only. Snapshots come from ``spend_guard_state`` (written by the
scheduled job on whichever replica ran last); ``?live=true`` recomputes the
account view from the database now, without sending alerts or suspending
anything. Never returns secrets: only whether each credential is set.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from src.config import Config
from src.security.deps import require_admin_or_env_key

logger = logging.getLogger(__name__)

router = APIRouter()


def _config_block() -> dict[str, Any]:
    from src.services.spend_guard.detectors import parse_exempt_ids

    return {
        "enabled": Config.SPEND_GUARD_ENABLED,
        "interval_minutes": Config.SPEND_GUARD_INTERVAL_MINUTES,
        "gap_threshold_usd": Config.SPEND_GUARD_GAP_USD,
        "unbacked_threshold_usd": Config.SPEND_GUARD_UNBACKED_USD,
        "unbilled_min_usd": Config.SPEND_GUARD_UNBILLED_MIN_USD,
        "dedupe_hours": Config.SPEND_GUARD_DEDUPE_HOURS,
        "auto_suspend": Config.SPEND_GUARD_AUTO_SUSPEND,
        "alert_email_configured": bool((Config.SPEND_GUARD_ALERT_EMAIL or "").strip()),
        "exempt_accounts": len(parse_exempt_ids(Config.SPEND_GUARD_EXEMPT_USER_IDS)),
        "pricing_markup": Config.PRICING_MARKUP,
        "credentials": {
            "ANTHROPIC_ADMIN_KEY": bool(Config.ANTHROPIC_ADMIN_KEY),
            "OPENAI_ADMIN_KEY": bool(Config.OPENAI_ADMIN_KEY),
        },
    }


def _live_accounts(limit: int) -> dict[str, Any]:
    from src.db import spend_guard as db
    from src.services.spend_guard.detectors import evaluate_accounts, parse_exempt_ids
    from src.services.spend_guard.runner import ACCOUNT_WINDOW, ACCOUNT_WINDOW_SETTLE

    end = datetime.now(UTC) - ACCOUNT_WINDOW_SETTLE
    start = end - ACCOUNT_WINDOW
    findings = evaluate_accounts(
        db.account_usage(start, end),
        markup=float(Config.PRICING_MARKUP),
        unbacked_threshold_usd=float(Config.SPEND_GUARD_UNBACKED_USD),
        unbilled_min_usd=float(Config.SPEND_GUARD_UNBILLED_MIN_USD),
        exempt_ids=parse_exempt_ids(Config.SPEND_GUARD_EXEMPT_USER_IDS),
    )
    return {
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "accounts_checked": len(findings),
        "over_unbacked_threshold": sum(1 for f in findings if f.unbacked_alert),
        "with_unbilled_usage": sum(1 for f in findings if f.unbilled_alert),
        "top_unbacked": [f.to_dict() for f in findings[:limit]],
    }


@router.get("/admin/spend-guard", tags=["admin"])
async def get_spend_guard(
    live: bool = Query(False, description="Recompute the account view now (no alerts)"),
    limit: int = Query(20, ge=1, le=100),
    _admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    from src.db import spend_guard as db
    from src.services.scheduled_sync import get_spend_guard_status

    try:
        states = await asyncio.to_thread(db.load_states)
    except Exception as e:  # noqa: BLE001
        logger.error("spend guard state read failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Spend guard state unavailable")

    providers = []
    for scope, state in sorted(states.items()):
        if scope.startswith("provider:"):
            providers.append({**state["payload"], "updated_at": state.get("updated_at")})
    unverifiable_state = states.get("providers_unverifiable") or {}
    unverifiable = (unverifiable_state.get("payload") or {}).get("providers") or []

    accounts_state = states.get("accounts") or {}
    accounts = dict(accounts_state.get("payload") or {})
    accounts["updated_at"] = accounts_state.get("updated_at")
    if live:
        try:
            accounts = await asyncio.to_thread(_live_accounts, limit)
            accounts["live"] = True
        except Exception as e:  # noqa: BLE001
            logger.error("spend guard live account read failed: %s", type(e).__name__)
            raise HTTPException(status_code=503, detail="Account usage unavailable")
    else:
        for key in ("top_unbacked", "top_unbilled"):
            if isinstance(accounts.get(key), list):
                accounts[key] = accounts[key][:limit]

    return {
        "success": True,
        "data": {
            "config": _config_block(),
            "providers": providers,
            "unverifiable_providers": unverifiable,
            "accounts": accounts,
            "this_replica": get_spend_guard_status(),
        },
    }
