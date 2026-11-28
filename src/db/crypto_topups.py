"""DB access for crypto_topups (migration 20261128120000).

Unlike most DB modules here, lookups that guard money RAISE on a database
error instead of returning a safe default: "could not read" must never be
mistaken for "not claimed yet". Callers turn the error into a 503.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from src.config.supabase_config import get_supabase_client

logger = logging.getLogger(__name__)

_TABLE = "crypto_topups"

# Columns returned to the account owner (no internal ids beyond the row id).
PUBLIC_COLUMNS = (
    "id, chain, chain_id, tx_hash, log_index, token_symbol, token_address, from_address, "
    "to_address, amount_raw, decimals, amount_usd, block_number, block_hash, confirmations, "
    "status, created_at, credited_at"
)


class CryptoTopupDBError(RuntimeError):
    """The crypto_topups table could not be read or written."""


def get_claims_for_tx(chain: str, tx_hash: str) -> list[dict[str, Any]]:
    """Every recorded transfer of one transaction (any account). Raises
    CryptoTopupDBError on a database error."""
    try:
        result = (
            get_supabase_client()
            .table(_TABLE)
            .select("*")
            .eq("chain", chain)
            .eq("tx_hash", tx_hash)
            .execute()
        )
        return result.data or []
    except Exception as e:
        logger.error("crypto_topups lookup failed (%s): %s", chain, type(e).__name__)
        raise CryptoTopupDBError("lookup_failed") from e


def record_claim(
    *,
    user_id: int,
    chain: str,
    chain_id: int,
    tx_hash: str,
    block_number: int,
    block_hash: str,
    confirmations: int,
    credit_request_id: str,
    transfers: list[dict[str, Any]],
    daily_cap_usd: str,
) -> dict[str, Any]:
    """Call crypto_topup_record_claim. Returns its JSON result
    ({status: inserted|refused, ...}). Raises CryptoTopupDBError when the
    function cannot be called or returns something unexpected."""
    params = {
        "p_user_id": user_id,
        "p_chain": chain,
        "p_chain_id": chain_id,
        "p_tx_hash": tx_hash,
        "p_block_number": block_number,
        "p_block_hash": block_hash,
        "p_confirmations": confirmations,
        "p_credit_request_id": credit_request_id,
        "p_transfers": transfers,
        "p_daily_cap_usd": daily_cap_usd,
    }
    try:
        result = get_supabase_client().rpc("crypto_topup_record_claim", params).execute()
    except Exception as e:
        logger.error("crypto_topup_record_claim failed (%s): %s", chain, type(e).__name__)
        raise CryptoTopupDBError("record_failed") from e
    data = result.data
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict) or data.get("status") not in ("inserted", "refused"):
        raise CryptoTopupDBError("record_unexpected_result")
    return data


def set_status(ids: list[int], status: str) -> None:
    """Mark rows credited / credit_failed. Logs (does not raise) on failure:
    the credit itself is idempotent, so a stale status only means a later
    claim retries a no-op grant."""
    if not ids:
        return
    update: dict[str, Any] = {"status": status}
    if status == "credited":
        update["credited_at"] = datetime.now(UTC).isoformat()
    try:
        get_supabase_client().table(_TABLE).update(update).in_("id", ids).execute()
    except Exception as e:
        logger.error("crypto_topups status update to %s failed: %s", status, type(e).__name__)


def list_claims_for_user(
    user_id: int, *, limit: int = 50, tx_hash: str | None = None
) -> list[dict[str, Any]]:
    """The account's recorded transfers, newest first. Raises
    CryptoTopupDBError on a database error."""
    try:
        query = (
            get_supabase_client()
            .table(_TABLE)
            .select(PUBLIC_COLUMNS)
            .eq("user_id", user_id)
        )
        if tx_hash:
            query = query.eq("tx_hash", tx_hash)
        result = query.order("created_at", desc=True).limit(limit).execute()
        return result.data or []
    except Exception as e:
        logger.error("crypto_topups list failed: %s", type(e).__name__)
        raise CryptoTopupDBError("list_failed") from e
