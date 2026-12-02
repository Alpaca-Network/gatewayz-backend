"""Key abuse guard admin endpoints (src/services/abuse_guard/).

GET /admin/abuse-guard: thresholds, the blocks in force, and the detections
and time of the last scheduled run (from ``spend_guard_state``, written by
whichever replica ran last). ``?live=true`` re-reads the detections from the
database now, without blocking or alerting.

POST /admin/abuse-guard/blocks/{api_key_id}/lift: end the key's block now.
POST /admin/abuse-guard/blocks/{api_key_id}: block a key by hand for a number
of minutes.

Keys are identified by id and last four characters only.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field

from src.security.deps import require_admin_or_env_key
from src.services.abuse_guard import settings

logger = logging.getLogger(__name__)

router = APIRouter()


def _actor(admin_user: dict[str, Any]) -> str:
    actor = admin_user.get("email") or admin_user.get("id") or admin_user.get("auth") or "admin"
    return f"admin:{actor}"


def active_blocks_summary() -> dict[str, Any] | None:
    """``{"active": n, "api_key_ids": [...]}`` for GET /admin/spend-guard; None if unreadable."""
    from src.db import abuse_guard as db

    try:
        ids = sorted({int(row["api_key_id"]) for row in db.active_blocks()})
    except Exception as e:  # noqa: BLE001 - a summary line never fails the page
        logger.warning("abuse guard block summary unavailable: %s", type(e).__name__)
        return None
    return {"active": len(ids), "api_key_ids": ids[:50]}


@router.get("/admin/abuse-guard", tags=["admin"])
async def get_abuse_guard(
    live: bool = Query(False, description="Re-read detections now (no block, no alert)"),
    _admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    from src.db import abuse_guard as db
    from src.db import spend_guard as state_db
    from src.services.abuse_guard import runner

    try:
        active = await asyncio.to_thread(db.active_blocks)
    except Exception as e:  # noqa: BLE001
        logger.error("abuse guard block read failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Abuse guard blocks unavailable")

    try:
        states = await asyncio.to_thread(state_db.load_states)
    except Exception as e:  # noqa: BLE001 - blocks are still worth showing
        logger.error("abuse guard state read failed: %s", type(e).__name__)
        states = {}
    state = states.get(runner.STATE_SCOPE) or {}
    last_run = dict(state.get("payload") or {})
    detections = last_run.pop("detections", [])
    is_live = False
    if live:
        try:
            found = await asyncio.to_thread(runner.detect)
        except Exception as e:  # noqa: BLE001
            logger.error("abuse guard live read failed: %s", type(e).__name__)
            raise HTTPException(status_code=503, detail="Key activity unavailable")
        detections = [d.to_dict() for d in found]
        is_live = True

    return {
        "success": True,
        "data": {
            "config": settings.snapshot(),
            "active_blocks": active,
            "detections": detections,
            "detections_live": is_live,
            "last_run_time": last_run.get("ran_at"),
            "last_run": last_run,
            "this_replica": runner.get_status(),
        },
    }


@router.post("/admin/abuse-guard/blocks/{api_key_id}/lift", tags=["admin"])
async def lift_block(
    request: Request,
    api_key_id: int = Path(..., ge=1),
    admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    """End the key's temporary block now. The key itself is not changed."""
    from src.db import abuse_guard as db
    from src.db.audit import record_audit
    from src.services.abuse_guard import blocks

    actor = _actor(admin_user)
    try:
        before = await asyncio.to_thread(db.active_blocks, api_key_id)
        lifted = await asyncio.to_thread(db.lift_blocks, api_key_id, actor)
    except Exception as e:  # noqa: BLE001
        logger.error("abuse guard lift failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Abuse guard blocks unavailable")
    # Always cleared, so a stale Redis entry cannot outlive the database row.
    redis_cleared = await asyncio.to_thread(blocks.clear_redis, api_key_id)
    if not lifted:
        raise HTTPException(status_code=404, detail="No active block for this API key")

    user_id = next((b.get("user_id") for b in before if b.get("user_id") is not None), None)
    await asyncio.to_thread(
        db.write_key_audit,
        user_id,
        api_key_id,
        db.AUDIT_BLOCK_LIFTED,
        {"source": "admin", "lifted_by": actor, "blocks_lifted": lifted},
    )
    record_audit(
        admin_user,
        action="abuse_guard.block_lifted",
        target_type="api_key",
        target_id=api_key_id,
        request=request,
        metadata={"blocks_lifted": lifted},
    )
    logger.warning("Abuse guard: block for key id %s lifted by an admin", api_key_id)
    return {
        "success": True,
        "data": {
            "api_key_id": api_key_id,
            "lifted": lifted,
            "redis_cleared": redis_cleared,
            "other_replicas_within_seconds": blocks.LOCAL_CACHE_SECONDS,
        },
    }


class ManualBlockRequest(BaseModel):
    minutes: int = Field(
        ..., ge=1, le=settings.MAX_MANUAL_BLOCK_MINUTES, description="How long to block the key"
    )
    reason: str = Field(..., min_length=1, max_length=500, description="Why (kept on the block)")


@router.post("/admin/abuse-guard/blocks/{api_key_id}", tags=["admin"])
async def block_key(
    request: Request,
    api_key_id: int = Path(..., ge=1),
    body: ManualBlockRequest = Body(...),
    admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    """Temporarily block a key by hand. It unblocks on its own at ``expires_at``."""
    from src.db import abuse_guard as db
    from src.db.audit import record_audit
    from src.services.abuse_guard import blocks
    from src.services.abuse_guard.detector import RULE_MANUAL

    actor = _actor(admin_user)
    try:
        info = (await asyncio.to_thread(db.key_info, [api_key_id])).get(api_key_id)
    except Exception as e:  # noqa: BLE001
        logger.error("abuse guard key read failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="API key lookup unavailable")
    if info is None:
        raise HTTPException(status_code=404, detail="API key not found")

    user_id = info.get("user_id")
    try:
        block = await asyncio.to_thread(
            lambda: db.place_block(
                api_key_id,
                user_id,
                RULE_MANUAL,
                {"note": body.reason, "blocked_by": actor},
                body.minutes,
                escalated_minutes=body.minutes,
                escalation_window_minutes=0,
                observed_at=None,
            )
        )
    except Exception as e:  # noqa: BLE001
        logger.error("abuse guard manual block failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Abuse guard blocks unavailable")

    redis_written = await asyncio.to_thread(blocks.write_redis, api_key_id, block["expires_at"])
    await asyncio.to_thread(
        db.write_key_audit,
        user_id,
        api_key_id,
        db.AUDIT_BLOCK_PLACED,
        {
            "source": "admin",
            "rule": RULE_MANUAL,
            "blocked_by": actor,
            "minutes": body.minutes,
            "note": body.reason,
            "block_id": block.get("block_id"),
            "expires_at": block.get("expires_at"),
        },
    )
    record_audit(
        admin_user,
        action="abuse_guard.block_placed",
        target_type="api_key",
        target_id=api_key_id,
        request=request,
        metadata={"minutes": body.minutes, "reason": body.reason},
    )
    logger.warning(
        "Abuse guard: key id %s blocked by an admin until %s", api_key_id, block["expires_at"]
    )
    return {
        "success": True,
        "data": {
            "api_key_id": api_key_id,
            "key_last4": info.get("last4"),
            "block_id": block.get("block_id"),
            "blocked_at": block.get("blocked_at"),
            "expires_at": block.get("expires_at"),
            "redis_written": redis_written,
        },
    }
