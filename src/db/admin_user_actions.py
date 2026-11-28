"""Data access for the superadmin user actions in src/routes/admin_user_actions.py.

Kept in its own module so the routes stay thin and the tests can patch one
place. Nothing here creates or changes discount credits: credit changes touch
``users.purchased_credits`` only, through the same ledger paths the rest of
the backend uses (``add_credits_to_user`` and the ``atomic_deduct_credits``
RPC).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from src.config.supabase_config import get_supabase_client

logger = logging.getLogger(__name__)


def get_user_row(user_id: int) -> dict[str, Any] | None:
    """The full ``users`` row for one id, or None when it doesn't exist."""
    client = get_supabase_client()
    result = client.table("users").select("*").eq("id", user_id).limit(1).execute()
    rows = result.data or []
    return rows[0] if rows else None


def update_user_fields(user_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
    """Update columns on one ``users`` row and return the updated row."""
    client = get_supabase_client()
    payload = {**fields, "updated_at": datetime.now(UTC).isoformat()}
    result = client.table("users").update(payload).eq("id", user_id).execute()
    rows = result.data or []
    return rows[0] if rows else None


def count_active_api_keys(user_id: int) -> int:
    client = get_supabase_client()
    result = (
        client.table("api_keys_new")
        .select("id")
        .eq("user_id", user_id)
        .eq("is_active", True)
        .execute()
    )
    return len(result.data or [])


def count_trial_api_keys(user_id: int) -> int:
    client = get_supabase_client()
    result = (
        client.table("api_keys_new")
        .select("id")
        .eq("user_id", user_id)
        .eq("is_trial", True)
        .execute()
    )
    return len(result.data or [])


def clear_trial(user_id: int, current_subscription_status: str | None) -> dict[str, Any]:
    """End a user's trial the same way a first credit purchase does
    (services/billing/payments.py): keys lose ``is_trial`` and are marked
    converted, and a trial/expired subscription status becomes 'inactive'
    (pay-per-use, no subscription). An 'active' subscription is left alone.
    Credits are not touched.

    Returns the updates that were applied.
    """
    client = get_supabase_client()
    key_updates: dict[str, Any] = {"is_trial": False, "trial_converted": True}
    if current_subscription_status != "active":
        key_updates["subscription_status"] = "inactive"
    client.table("api_keys_new").update(key_updates).eq("user_id", user_id).execute()

    user_updates: dict[str, Any] = {}
    if current_subscription_status in ("trial", "expired"):
        user_updates["subscription_status"] = "inactive"
        update_user_fields(user_id, user_updates)

    return {"api_keys": key_updates, "user": user_updates}


def admin_debit_purchased_credits(
    user_id: int,
    amount: float,
    description: str,
    metadata: dict[str, Any],
    request_id: str,
) -> dict[str, Any]:
    """Remove ``amount`` from ``users.purchased_credits`` only, through the
    ``atomic_deduct_credits`` RPC: the balance update and the ledger row
    (type ``admin_debit``) happen in one transaction under a row lock, and the
    subscription allowance is never drawn from (``p_from_allowance`` = 0).

    Returns the RPC result (``success``, ``error``, ``new_purchased`` ...).
    Raises on transport errors so the caller can answer 503 with nothing
    changed.
    """
    client = get_supabase_client()
    result = client.rpc(
        "atomic_deduct_credits",
        {
            "p_user_id": user_id,
            "p_tokens_amount": float(amount),
            "p_from_allowance": 0.0,
            "p_from_purchased": float(amount),
            "p_transaction_type": "admin_debit",
            "p_description": description,
            "p_metadata": metadata,
            "p_request_id": request_id,
        },
    ).execute()
    data = result.data
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        raise RuntimeError("atomic_deduct_credits returned no result")
    return data


def get_system_config_value(key: str) -> Any:
    """Read one ``system_config`` value directly (no cache), or None."""
    client = get_supabase_client()
    result = client.table("system_config").select("value").eq("key", key).limit(1).execute()
    rows = result.data or []
    return rows[0]["value"] if rows else None


def upsert_system_config_value(key: str, value: Any, description: str) -> None:
    client = get_supabase_client()
    client.table("system_config").upsert(
        {"key": key, "value": value, "description": description, "is_active": True},
        on_conflict="key",
    ).execute()
