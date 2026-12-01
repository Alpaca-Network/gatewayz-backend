"""Per-API-key dollar spending caps.

A key can carry ``spend_limit_usd`` over ``spend_limit_period`` (columns on
``api_keys_new``, migration 20261130000000). Once the key's spend in the
current period reaches the cap, every paid inference route refuses it with
HTTP 402 ``key_spend_limit_reached`` until the period resets or the owner
raises the cap. The refusal is terminal: retrying cannot help.

Spend source: the billing ledger. ``deduct_credits`` stamps the charging
key's id into ``credit_transactions.metadata.api_key_id`` on every api_usage
row, so the cap counts exactly what the key was charged (after discounts),
on every route that bills through ``deduct_credits``.

Periods are UTC: ``daily`` from today 00:00, ``monthly`` from the 1st of the
month 00:00, ``total`` with no lower bound.

Cost of the check: none for a key without a cap (the cap is read from the
key row ``get_user`` already loaded). A capped key costs one aggregate query
per request. Failure policy: if a capped key's spend cannot be read, the
request is refused (fail closed); keys without a cap are never affected.

The cap is a soft ceiling under concurrency: requests already in flight when
the cap is reached still complete and are billed, so a key can end a period
slightly above its cap. Each request is bounded to what is left (see
``bound_max_tokens_to_cap`` in the chat route), which keeps that small.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

logger = logging.getLogger(__name__)

PERIODS: tuple[str, ...] = ("daily", "monthly", "total")
DEFAULT_PERIOD = "monthly"
# Largest cap a key may carry (fits numeric(12,4) with room to spare).
MAX_SPEND_LIMIT_USD = 100_000.0

ERROR_CODE = "key_spend_limit_reached"
ERROR_TYPE = "key_spend_limit_reached"

_PAGE_SIZE = 1000  # PostgREST default max rows per request


class KeySpendLimitReached(Exception):
    """The key has spent its cap for the current period."""

    def __init__(self, limit: float, period: str, spent: float):
        self.limit = limit
        self.period = period
        self.spent = spent
        super().__init__(key_spend_limit_message(limit, period))


class KeySpendUnavailable(Exception):
    """A capped key's spend could not be determined (DB/RPC failure)."""


def normalize_period(period: Any) -> str:
    """The stored period, or ``monthly`` when missing/unknown."""
    value = str(period or "").strip().lower()
    return value if value in PERIODS else DEFAULT_PERIOD


def validate_spend_limit(limit: Any) -> float | None:
    """A cap as sent to the API: None clears it, else 0 < limit <= max.

    Raises ValueError with a message safe to return to the caller.
    """
    if limit is None:
        return None
    if isinstance(limit, bool):
        raise ValueError("spend_limit_usd must be a number or null")
    try:
        value = float(limit)
    except (TypeError, ValueError):
        raise ValueError("spend_limit_usd must be a number or null") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError("spend_limit_usd must be greater than 0 (or null for no limit)")
    if value > MAX_SPEND_LIMIT_USD:
        raise ValueError(f"spend_limit_usd must be at most {MAX_SPEND_LIMIT_USD:,.0f}")
    return round(value, 4)


def validate_spend_period(period: Any) -> str:
    """A period as sent to the API. Raises ValueError for anything else."""
    value = str(period or "").strip().lower()
    if value not in PERIODS:
        raise ValueError(f"spend_limit_period must be one of: {', '.join(PERIODS)}")
    return value


def period_start(period: str, now: datetime | None = None) -> datetime | None:
    """Start of the current period in UTC; None for ``total``."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    period = normalize_period(period)
    if period == "total":
        return None
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "daily":
        return day
    return day.replace(day=1)


def key_cap(row: dict[str, Any] | None) -> tuple[float | None, str]:
    """``(limit, period)`` from a key row, or from a ``get_user`` dict.

    ``get_user`` copies the key's columns as ``key_spend_limit_usd`` /
    ``key_spend_limit_period``; a raw ``api_keys_new`` row has
    ``spend_limit_usd`` / ``spend_limit_period``. A missing, zero or
    unparseable limit means no cap.
    """
    if not row:
        return None, DEFAULT_PERIOD
    raw = row.get("key_spend_limit_usd", row.get("spend_limit_usd"))
    period = normalize_period(row.get("key_spend_limit_period", row.get("spend_limit_period")))
    if raw is None:
        return None, period
    try:
        limit = float(raw)
    except (TypeError, ValueError):
        return None, period
    if not math.isfinite(limit) or limit <= 0:
        return None, period
    return limit, period


def _word(period: str) -> str:
    period = normalize_period(period)
    return "lifetime" if period == "total" else period


def key_spend_limit_message(limit: float, period: str) -> str:
    return (
        f"This API key has reached its ${limit:,.2f} {_word(period)} spending limit. "
        "Raise the limit in your key settings, or use another key."
    )


def key_spend_limit_error(limit: float, period: str, *, remaining: float | None = None):
    """402 in the gateway's error envelope. Terminal: retrying cannot help.

    With ``remaining`` (> 0), the key is under its cap but this request's
    estimated cost is above what is left.
    """
    if remaining is not None and remaining > 0:
        message = (
            f"This request could cost more than the ${remaining:,.2f} left on this API "
            f"key's ${limit:,.2f} {_word(period)} spending limit. Raise the limit in your "
            "key settings, or use another key."
        )
    else:
        message = key_spend_limit_message(limit, period)
    return HTTPException(
        status_code=402,
        detail={"error": {"message": message, "type": ERROR_TYPE, "code": ERROR_CODE}},
    )


def key_spend_unavailable_error() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "error": {
                "message": "Spending limit check temporarily unavailable. Please retry.",
                "type": "service_unavailable",
                "code": "key_spend_check_unavailable",
            }
        },
    )


def _scalar(data: Any) -> float:
    if isinstance(data, list):
        data = data[0] if data else 0
    if isinstance(data, dict):
        data = next(iter(data.values()), 0)
    return float(data or 0)


def get_key_spend(api_key_id: int, period: str, now: datetime | None = None) -> float:
    """What this key was charged in the current period, in USD.

    Uses the ``get_api_key_spend_total`` RPC (one aggregate). If the RPC is not
    deployed yet, falls back to a paginated sum over the same ledger rows.

    Raises:
        KeySpendUnavailable: spend could not be determined. Never reports a
        false 0.0.
    """
    from src.config.supabase_config import get_supabase_client

    since = period_start(period, now)
    since_iso = since.isoformat() if since is not None else None
    try:
        client = get_supabase_client()
        try:
            res = client.rpc(
                "get_api_key_spend_total",
                {"p_api_key_id": int(api_key_id), "p_since": since_iso},
            ).execute()
            return _scalar(res.data)
        except Exception as rpc_exc:
            logger.info("get_api_key_spend_total RPC unavailable (%s); paginating", rpc_exc)

        total = 0.0
        offset = 0
        while True:
            query = (
                client.table("credit_transactions")
                .select("amount")
                .eq("transaction_type", "api_usage")
                .eq("metadata->>api_key_id", str(int(api_key_id)))
                .lt("amount", 0)
            )
            if since_iso is not None:
                query = query.gte("created_at", since_iso)
            page = query.order("id").range(offset, offset + _PAGE_SIZE - 1).execute().data or []
            total += sum(abs(float(t.get("amount") or 0)) for t in page)
            if len(page) < _PAGE_SIZE:
                break
            offset += _PAGE_SIZE
        return total
    except Exception as e:
        logger.error("Failed to read spend for API key id %s: %s", api_key_id, e)
        raise KeySpendUnavailable(str(e)) from e


def remaining_key_budget(user: dict[str, Any] | None) -> float | None:
    """USD left under the key's cap this period; None when the key has no cap.

    No DB call for an uncapped key.

    Raises:
        KeySpendLimitReached: spend already >= cap.
        KeySpendUnavailable: capped key whose spend (or id) is unknown.
    """
    limit, period = key_cap(user)
    if limit is None:
        return None
    key_id = (user or {}).get("key_id")
    if key_id is None:
        raise KeySpendUnavailable("capped key has no id")
    spent = get_key_spend(int(key_id), period)
    if spent >= limit:
        raise KeySpendLimitReached(limit, period, spent)
    return limit - spent


async def enforce_key_spend_limit(user: dict[str, Any] | None) -> float | None:
    """Pre-inference gate for a paid request. Returns what is left (None = no cap).

    Raises the HTTP errors the routes return: 402 ``key_spend_limit_reached``
    when the cap is spent, 503 when a capped key's spend cannot be read.
    """
    limit, period = key_cap(user)
    if limit is None:
        return None
    try:
        return await asyncio.to_thread(remaining_key_budget, user)
    except KeySpendLimitReached as e:
        logger.info(
            "Key spend limit reached (user=%s, key_id=%s, period=%s)",
            (user or {}).get("id"),
            (user or {}).get("key_id"),
            e.period,
        )
        raise key_spend_limit_error(e.limit, e.period) from e
    except KeySpendUnavailable as e:
        logger.error("Key spend lookup failed, refusing capped key: %s", e)
        raise key_spend_unavailable_error() from e


async def enforce_key_spend_for_cost(user: dict[str, Any] | None, estimated_cost: float) -> None:
    """Gate for flat/usage-priced routes (embeddings, tools, audio): refuse a
    capped key that is spent, or whose estimated cost is above what is left."""
    remaining = await enforce_key_spend_limit(user)
    if remaining is None:
        return
    if float(estimated_cost or 0) > remaining:
        limit, period = key_cap(user)
        raise key_spend_limit_error(limit, period, remaining=remaining)


def key_spend_summary(row: dict[str, Any] | None) -> dict[str, Any]:
    """``spend_limit_usd`` / ``spend_limit_period`` / ``spend_used_usd`` for an
    API response. ``spend_used_usd`` is read only for a capped key, and is
    None if the lookup fails (a display read never fails the response)."""
    limit, period = key_cap(row)
    used = None
    row = row or {}
    # A get_user dict carries the key as key_id ("id" is the user); a raw
    # api_keys_new row (or a key dict from src/db/api_keys.py) as id.
    key_id = row["key_id"] if "key_id" in row else row.get("id")
    if limit is not None and key_id is not None:
        try:
            used = round(get_key_spend(int(key_id), period), 6)
        except KeySpendUnavailable:
            used = None
    return {"spend_limit_usd": limit, "spend_limit_period": period, "spend_used_usd": used}
