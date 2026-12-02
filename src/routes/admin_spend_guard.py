"""Spend guard admin endpoints.

GET /admin/spend-guard: latest spend reconciliation per provider, the
provider emergency stops, the provider registry check (providers rows against
the code allowlist of key destinations), and the accounts with the most usage
not backed by paid money. Read-only. Snapshots come from ``spend_guard_state`` (written by
the scheduled job on whichever replica ran last); ``?live=true`` recomputes
the account view from the database now, without sending alerts or suspending
anything. Never returns secrets: only whether each credential is set.

POST /admin/spend-guard/provider-stops/{provider}/clear: lift the kill switch's
emergency stop for a provider (after the provider key was rotated). The
switch then stays disarmed for that provider for ``rearm_after_hours``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field

from src.config import Config
from src.routes.admin_abuse_guard import active_blocks_summary as _key_blocks_summary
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
        "kill_switch": {
            "enabled": Config.SPEND_GUARD_KILL_SWITCH,
            "gap_usd": Config.SPEND_GUARD_KILL_GAP_USD,
            "rearm_hours": Config.SPEND_GUARD_KILL_REARM_HOURS,
            "daily_ceiling_usd": {
                "anthropic": Config.SPEND_GUARD_DAILY_CEILING_ANTHROPIC_USD,
                "openai": Config.SPEND_GUARD_DAILY_CEILING_OPENAI_USD,
            },
            "anthropic_key_id_configured": bool(Config.SPEND_GUARD_ANTHROPIC_KEY_ID),
            "openai_project_id_configured": bool(Config.SPEND_GUARD_OPENAI_PROJECT_ID),
            "openai_key_id_configured": bool(Config.SPEND_GUARD_OPENAI_KEY_ID),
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


def _live_provider_registry() -> dict[str, Any]:
    from src.db import spend_guard as db
    from src.services.spend_guard.provider_registry_check import evaluate_rows

    return evaluate_rows(db.list_provider_registry_rows(), datetime.now(UTC))


@router.get("/admin/spend-guard", tags=["admin"])
async def get_spend_guard(
    live: bool = Query(False, description="Recompute the account view now (no alerts)"),
    limit: int = Query(20, ge=1, le=100),
    _admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    from src.db import spend_guard as db
    from src.services.scheduled_sync import get_spend_guard_status
    from src.services.spend_guard import emergency_stop

    try:
        states = await asyncio.to_thread(db.load_states)
    except Exception as e:  # noqa: BLE001
        logger.error("spend guard state read failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Spend guard state unavailable")
    try:
        stops: list[dict[str, Any]] | None = await asyncio.to_thread(db.list_provider_stops)
    except Exception as e:  # noqa: BLE001
        logger.error("spend guard provider stop read failed: %s", type(e).__name__)
        stops = None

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

    # providers rows checked against the code allowlist for provider key
    # destinations: slug, field, reason and hostname only.
    registry_state = states.get("provider_registry") or {}
    provider_registry = dict(registry_state.get("payload") or {})
    provider_registry["updated_at"] = registry_state.get("updated_at")
    if live:
        try:
            provider_registry = await asyncio.to_thread(_live_provider_registry)
            provider_registry["live"] = True
        except Exception as e:  # noqa: BLE001 - keep the snapshot, say it is not live
            logger.error("spend guard live provider registry read failed: %s", type(e).__name__)
            provider_registry["live"] = False
            provider_registry["live_error"] = type(e).__name__

    return {
        "success": True,
        "data": {
            "config": _config_block(),
            "providers": providers,
            "provider_registry": provider_registry,
            "unverifiable_providers": unverifiable,
            "accounts": accounts,
            "provider_stops": stops,
            "key_blocks": await asyncio.to_thread(_key_blocks_summary),
            "this_replica": {
                **get_spend_guard_status(),
                "emergency_stop": emergency_stop.snapshot(),
            },
        },
    }


class ClearStopRequest(BaseModel):
    rearm_after_hours: float | None = Field(
        None,
        ge=0,
        le=24 * 30,
        description="Keep the kill switch disarmed for this provider this long "
        "(default SPEND_GUARD_KILL_REARM_HOURS).",
    )


@router.post("/admin/spend-guard/provider-stops/{provider}/clear", tags=["admin"])
async def clear_provider_stop(
    request: Request,
    provider: str = Path(..., pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$"),
    body: ClearStopRequest | None = Body(None),
    admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    """Lift the emergency stop for ``provider``. Rotate the provider key first."""
    from src.db import spend_guard as db
    from src.db.audit import record_audit
    from src.services.spend_guard import emergency_stop

    hours = body.rearm_after_hours if body and body.rearm_after_hours is not None else None
    if hours is None:
        hours = float(Config.SPEND_GUARD_KILL_REARM_HOURS)
    actor = admin_user.get("email") or admin_user.get("id") or admin_user.get("auth") or "admin"
    try:
        cleared = await asyncio.to_thread(
            db.clear_provider_stop, provider, f"admin:{actor}", int(hours * 3600)
        )
    except Exception as e:  # noqa: BLE001
        logger.error("spend guard provider stop clear failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Spend guard provider stops unavailable")
    if not cleared:
        raise HTTPException(status_code=404, detail="No active stop for this provider")

    emergency_stop.mark_cleared(provider)
    record_audit(
        admin_user,
        action="spend_guard.provider_stop_cleared",
        target_type="provider",
        target_id=provider,
        request=request,
        metadata={"rearm_after_hours": hours},
    )
    logger.warning("Spend guard: provider stop for %s cleared by an admin", provider)
    return {
        "success": True,
        "data": {
            "provider": provider,
            "cleared": True,
            "rearm_after_hours": hours,
            "other_replicas_within_seconds": emergency_stop.REFRESH_SECONDS,
        },
    }
