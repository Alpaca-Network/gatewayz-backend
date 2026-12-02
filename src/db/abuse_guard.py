"""Database access for the key abuse guard (migration 20261202120000_key_abuse_guard.sql).

Functions raise on failure; callers decide what a failure means (the request
gate fails open, the scheduled job reports an error).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from src.config.supabase_config import get_supabase_client

logger = logging.getLogger(__name__)

BLOCK_COLUMNS = (
    "id, api_key_id, user_id, rule, reason, blocked_at, expires_at, lifted_at, lifted_by"
)

AUDIT_BLOCK_PLACED = "abuse_block_placed"
AUDIT_BLOCK_LIFTED = "abuse_block_lifted"


def _rows(result) -> list[dict[str, Any]]:
    data = result.data
    if data is None:
        return []
    if isinstance(data, dict):
        return [data]
    return list(data)


def key_activity(
    min_failed_60m: int, min_tokens_15m: int, min_requests_15m: int
) -> list[dict[str, Any]]:
    """Per-key activity rows for keys at or above one of the thresholds."""
    result = (
        get_supabase_client()
        .rpc(
            "abuse_guard_key_activity",
            {
                "p_min_failed_60m": int(min_failed_60m),
                "p_min_tokens_15m": int(min_tokens_15m),
                "p_min_requests_15m": int(min_requests_15m),
            },
        )
        .execute()
    )
    return _rows(result)


def place_block(
    api_key_id: int,
    user_id: int | None,
    rule: str,
    reason: dict[str, Any],
    minutes: int,
    *,
    escalated_minutes: int,
    escalation_window_minutes: int,
    observed_at: str | None,
) -> dict[str, Any]:
    """``{placed, block_id, blocked_at, expires_at, escalated, active}``.

    ``observed_at`` None is a manual block (always placed, never escalated).
    """
    result = (
        get_supabase_client()
        .rpc(
            "abuse_guard_place_block",
            {
                "p_api_key_id": int(api_key_id),
                "p_user_id": int(user_id) if user_id is not None else None,
                "p_rule": rule,
                "p_reason": reason,
                "p_minutes": int(minutes),
                "p_escalated_minutes": int(escalated_minutes),
                "p_escalation_window_minutes": int(escalation_window_minutes),
                "p_observed_at": observed_at,
            },
        )
        .execute()
    )
    data = result.data
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict) or not data.get("expires_at"):
        raise RuntimeError("abuse_guard_place_block returned no block")
    return data


def active_blocks(api_key_id: int | None = None, now: datetime | None = None) -> list[dict]:
    """Blocks in force now (not lifted, not expired), latest expiry first."""
    now = now or datetime.now(UTC)
    query = (
        get_supabase_client()
        .table("api_key_blocks")
        .select(BLOCK_COLUMNS)
        .is_("lifted_at", "null")
        .gt("expires_at", now.isoformat())
    )
    if api_key_id is not None:
        query = query.eq("api_key_id", int(api_key_id))
    return _rows(query.order("expires_at", desc=True).limit(1000).execute())


def lift_blocks(api_key_id: int, lifted_by: str, now: datetime | None = None) -> int:
    """Mark every block in force for the key as lifted. Returns rows changed."""
    now = now or datetime.now(UTC)
    result = (
        get_supabase_client()
        .table("api_key_blocks")
        .update({"lifted_at": now.isoformat(), "lifted_by": lifted_by[:200]})
        .eq("api_key_id", int(api_key_id))
        .is_("lifted_at", "null")
        .gt("expires_at", now.isoformat())
        .execute()
    )
    return len(_rows(result))


def key_info(api_key_ids: list[int]) -> dict[int, dict[str, Any]]:
    """``{key_id: {"last4", "user_id"}}``. Never reads the key itself."""
    ids = sorted({int(i) for i in api_key_ids})
    if not ids:
        return {}
    result = (
        get_supabase_client()
        .table("api_keys_new")
        .select("id, user_id, last4")
        .in_("id", ids)
        .execute()
    )
    return {
        int(row["id"]): {"last4": row.get("last4"), "user_id": row.get("user_id")}
        for row in _rows(result)
        if row.get("id") is not None
    }


def write_key_audit(
    user_id: int | None, api_key_id: int, action: str, details: dict[str, Any]
) -> bool:
    """One ``api_key_audit_logs`` row, in the shape the key routes write.

    The table requires a user id; without one nothing is written. Never raises.
    """
    if user_id is None:
        return False
    try:
        get_supabase_client().table("api_key_audit_logs").insert(
            {
                "user_id": int(user_id),
                "api_key_id": int(api_key_id),
                "action": action,
                "details": details,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        ).execute()
        return True
    except Exception as e:  # noqa: BLE001 - the audit row must not undo the block
        logger.warning("Abuse guard: key audit log write failed: %s", type(e).__name__)
        return False
