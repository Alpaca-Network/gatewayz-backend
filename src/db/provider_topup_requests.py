"""User "please top up this provider" pings (``public.provider_topup_requests``).

Written by POST /v1/support/topup-request. The table is also that endpoint's rate-limit
ledger: ``claim_provider_topup_request`` (migration
20261201150000_provider_outages_topup_requests.sql) checks the limits and records the
ping in one transaction, under a per-user advisory lock, so the limits hold across
replicas and restarts. No message text is stored.
"""

from __future__ import annotations

import logging
from typing import Any

from src.config.supabase_config import get_supabase_client

logger = logging.getLogger(__name__)

STATUS_OK = "ok"
STATUS_PROVIDER_LIMIT = "provider_limit"
STATUS_DAILY_LIMIT = "daily_limit"


def claim_request(
    user_id: int,
    provider: str,
    model: str | None,
    provider_flagged: bool,
    provider_window_seconds: int,
    daily_limit: int,
) -> tuple[str, int | None]:
    """(status, request_id). Raises on database failure."""
    result = (
        get_supabase_client()
        .rpc(
            "claim_provider_topup_request",
            {
                "p_user_id": int(user_id),
                "p_provider": provider,
                "p_model": model,
                "p_provider_flagged": bool(provider_flagged),
                "p_provider_window_seconds": int(provider_window_seconds),
                "p_daily_limit": int(daily_limit),
            },
        )
        .execute()
    )
    data: Any = result.data
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict) or not data.get("status"):
        raise RuntimeError("claim_provider_topup_request returned no status")
    request_id = data.get("request_id")
    return str(data["status"]), (int(request_id) if request_id is not None else None)


def mark_email_sent(request_id: int, sent: bool) -> None:
    """Best effort: record whether the admin email went out."""
    try:
        get_supabase_client().table("provider_topup_requests").update({"email_sent": sent}).eq(
            "id", request_id
        ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning("topup request: could not record email status (%s)", type(e).__name__)
