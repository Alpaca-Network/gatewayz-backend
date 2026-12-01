"""Database access for the spend guard (migration 20261201120000_spend_guard.sql).

Read functions raise on failure: a database error must surface as an
``error`` finding, never as "nothing to report".
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from src.config.supabase_config import get_supabase_client

logger = logging.getLogger(__name__)


def _rows(result) -> list[dict[str, Any]]:
    data = result.data
    if data is None:
        return []
    if isinstance(data, dict):
        return [data]
    return list(data)


def provider_recorded_cost(start: datetime, end: datetime) -> dict[str, dict[str, float]]:
    """{provider_slug: {"billed_usd": ..., "requests": ...}} for requests in [start, end)."""
    result = (
        get_supabase_client()
        .rpc(
            "spend_guard_provider_recorded_cost",
            {"p_start": start.isoformat(), "p_end": end.isoformat()},
        )
        .execute()
    )
    out: dict[str, dict[str, float]] = {}
    for row in _rows(result):
        slug = row.get("provider_slug")
        if not slug:
            continue
        out[str(slug)] = {
            "billed_usd": float(row.get("recorded_usd") or 0),
            "requests": int(row.get("requests") or 0),
        }
    return out


def account_usage(start: datetime, end: datetime) -> list[dict[str, Any]]:
    result = (
        get_supabase_client()
        .rpc(
            "spend_guard_account_usage",
            {"p_start": start.isoformat(), "p_end": end.isoformat()},
        )
        .execute()
    )
    return _rows(result)


def claim_alert(kind: str, subject: str, cooldown_seconds: int, amount_usd: float | None) -> bool:
    """True when this caller may send the alert (none sent within the cooldown)."""
    result = (
        get_supabase_client()
        .rpc(
            "spend_guard_claim_alert",
            {
                "p_kind": kind,
                "p_subject": subject,
                "p_cooldown_seconds": int(cooldown_seconds),
                "p_amount_usd": amount_usd,
            },
        )
        .execute()
    )
    data = result.data
    if isinstance(data, list):
        data = data[0] if data else False
    if isinstance(data, dict):
        data = next(iter(data.values()), False)
    return data is True


def save_state(scope: str, payload: dict[str, Any], updated_at: datetime) -> None:
    get_supabase_client().table("spend_guard_state").upsert(
        {"scope": scope, "payload": payload, "updated_at": updated_at.isoformat()},
        on_conflict="scope",
    ).execute()


def load_states() -> dict[str, dict[str, Any]]:
    result = (
        get_supabase_client()
        .table("spend_guard_state")
        .select("scope, payload, updated_at")
        .execute()
    )
    return {
        row["scope"]: {"payload": row.get("payload") or {}, "updated_at": row.get("updated_at")}
        for row in _rows(result)
        if row.get("scope")
    }


def active_keys(user_id: int) -> list[dict[str, Any]]:
    """id and name of the account's active API keys (never the key itself)."""
    result = (
        get_supabase_client()
        .table("api_keys_new")
        .select("id, key_name")
        .eq("user_id", user_id)
        .eq("is_active", True)
        .execute()
    )
    return [{"id": row.get("id"), "key_name": row.get("key_name")} for row in _rows(result)]


def suspend_account_keys(user_id: int) -> dict[str, Any]:
    """Deactivate every API key of the account (and its legacy key).

    Returns ``{"keys": [{id, key_name}, ...], "revoked": <rows deactivated>}``;
    ``revoked`` below ``len(keys)`` means the deactivation did not (fully) apply.
    """
    from src.db.staff import revoke_user_keys

    keys = active_keys(user_id)
    revoked = revoke_user_keys(user_id)
    return {"keys": keys, "revoked": int(revoked or 0)}
