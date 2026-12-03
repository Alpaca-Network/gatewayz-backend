"""Database access for the sign-up guard (migration 20261202150000_signup_guard.sql).

Functions raise on failure; callers decide what a failure means.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from src.config.supabase_config import get_supabase_client

logger = logging.getLogger(__name__)

DECISION_COLUMNS = (
    "id, user_id, decision, reason, details, email_domain, auth_method, identity_source,"
    " created_at, trial_granted_at, trial_granted_by"
)
COUNT_COLUMNS = frozenset({"ip_hash", "email_domain"})


def _rows(result) -> list[dict[str, Any]]:
    data = result.data
    if data is None:
        return []
    if isinstance(data, dict):
        return [data]
    return list(data)


def _object(result, name: str) -> dict[str, Any]:
    data = result.data
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        raise RuntimeError(f"{name} returned no object")
    return data


def insert_decision(row: dict[str, Any]) -> None:
    """One row per account; a second insert for the same account is ignored."""
    get_supabase_client().table("signup_decisions").upsert(
        row, on_conflict="user_id", ignore_duplicates=True
    ).execute()


def count_recent(column: str, value: str, since: datetime) -> int:
    """Sign-ups recorded since ``since`` with ``column = value`` (indexed)."""
    if column not in COUNT_COLUMNS:
        raise ValueError("unsupported column")
    result = (
        get_supabase_client()
        .table("signup_decisions")
        .select("id", count="exact")
        .eq(column, value)
        .gte("created_at", since.isoformat())
        .limit(1)
        .execute()
    )
    count = getattr(result, "count", None)
    if not isinstance(count, int):
        raise RuntimeError("signup_decisions count unavailable")
    return count


def get_decision(user_id: int) -> dict[str, Any] | None:
    rows = _rows(
        get_supabase_client()
        .table("signup_decisions")
        .select(DECISION_COLUMNS)
        .eq("user_id", int(user_id))
        .limit(1)
        .execute()
    )
    return rows[0] if rows else None


def claim_trial_grant(user_id: int, granted_by: str, now: datetime | None = None) -> bool:
    """Mark the gated account's trial as granted. True for the one caller that wins."""
    now = now or datetime.now(UTC)
    result = (
        get_supabase_client()
        .table("signup_decisions")
        .update({"trial_granted_at": now.isoformat(), "trial_granted_by": granted_by[:200]})
        .eq("user_id", int(user_id))
        .eq("decision", "gated")
        .is_("trial_granted_at", "null")
        .execute()
    )
    return bool(_rows(result))


def release_trial_grant(user_id: int) -> None:
    """Undo ``claim_trial_grant`` after a failed credit grant."""
    get_supabase_client().table("signup_decisions").update(
        {"trial_granted_at": None, "trial_granted_by": None}
    ).eq("user_id", int(user_id)).execute()


def summary(since: datetime, top: int = 10) -> dict[str, Any]:
    """``{total, gated, by_reason, top_domains, top_ip_hashes}`` since ``since``."""
    result = (
        get_supabase_client()
        .rpc("signup_guard_summary", {"p_since": since.isoformat(), "p_top": int(top)})
        .execute()
    )
    return _object(result, "signup_guard_summary")


def retro(
    blocked: list[str], major: list[str], placeholder: list[str], domain_day_cap: int, top: int
) -> dict[str, Any]:
    """Counts of existing accounts each rule would have gated. Read-only."""
    result = (
        get_supabase_client()
        .rpc(
            "signup_guard_retro",
            {
                "p_blocked": blocked,
                "p_major": major,
                "p_placeholder": placeholder,
                "p_domain_day_cap": int(domain_day_cap),
                "p_top": int(top),
            },
        )
        .execute()
    )
    return _object(result, "signup_guard_retro")


def list_blocked_domains() -> list[dict[str, Any]]:
    return _rows(
        get_supabase_client()
        .table("signup_blocked_domains")
        .select("domain, reason, created_at, created_by")
        .order("domain")
        .limit(5000)
        .execute()
    )


def add_blocked_domain(domain: str, reason: str | None, created_by: str) -> dict[str, Any]:
    rows = _rows(
        get_supabase_client()
        .table("signup_blocked_domains")
        .upsert(
            {"domain": domain, "reason": reason, "created_by": created_by[:200]},
            on_conflict="domain",
        )
        .execute()
    )
    return rows[0] if rows else {"domain": domain, "reason": reason}


def remove_blocked_domain(domain: str) -> int:
    client = get_supabase_client()
    result = client.table("signup_blocked_domains").delete().eq("domain", domain).execute()
    return len(_rows(result))
