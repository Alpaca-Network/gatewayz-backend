"""Stablecoin top-up routes (src/services/billing/crypto_topup.py).

Mounted under /v1:

* ``GET  /v1/credits/crypto/config`` -- public: how to pay (chains, token
  contracts, decimals, treasury, confirmations, limits).
* ``POST /v1/credits/crypto/claim`` -- API key: verify a transfer on-chain
  and credit the account.
* ``GET  /v1/credits/crypto/claims`` -- API key: the account's claims.

All three return 404 ``crypto_topup_disabled`` while CRYPTO_TOPUP_ENABLED is
off. Errors are ``{"error": {"type", "code", "message"}}``.

The config is public on purpose: everything in it is public information (the
treasury address is published so people can pay it; token contracts are the
issuers'), an agent should be able to see how to pay before it holds a key,
and it is rate limited per IP.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.config import crypto_topup as cfg
from src.db import crypto_topups as db
from src.security.deps import get_current_user
from src.services.billing import crypto_topup as service
from src.services.endpoint_rate_limiter import create_endpoint_rate_limit

logger = logging.getLogger(__name__)

router = APIRouter(tags=["crypto_topup"])

claim_user_rl = create_endpoint_rate_limit("crypto_claim", max_requests=12, window_seconds=60)
claim_ip_rl = create_endpoint_rate_limit(
    "crypto_claim_ip", max_requests=30, window_seconds=60, key_by_ip=True
)
config_rl = create_endpoint_rate_limit(
    "crypto_config", max_requests=60, window_seconds=60, key_by_ip=True
)
claims_read_rl = create_endpoint_rate_limit("crypto_claims", max_requests=60, window_seconds=60)


def _raise(error: service.ClaimError) -> None:
    headers = {"Retry-After": str(error.retry_after)} if error.retry_after else None
    raise HTTPException(status_code=error.status_code, detail=error.detail(), headers=headers)


def _require_enabled() -> None:
    if not cfg.topup_enabled():
        _raise(
            service.ClaimError(404, "crypto_topup_disabled", "Stablecoin top-ups are not enabled.")
        )


class ClaimRequest(BaseModel):
    chain: str = Field(
        ...,
        min_length=1,
        max_length=32,
        description="Chain key from GET /v1/credits/crypto/config, e.g. `base`.",
        examples=["base"],
    )
    tx_hash: str = Field(
        ...,
        min_length=1,
        max_length=80,
        description="Hash of the transaction that transferred the stablecoin to the treasury.",
        examples=["0x" + "ab" * 32],
    )


@router.get(
    "/credits/crypto/config",
    summary="How to top up credits with stablecoins",
    description=(
        "Public. Lists the chains that accept stablecoin top-ups with, for each, the token "
        "contracts and decimals, the treasury address to send to and the confirmations "
        "required, plus the per-claim minimum/maximum and the daily cap per account. "
        "1 token = 1 USD of credits. Returns 404 `crypto_topup_disabled` when top-ups are off."
    ),
)
async def get_crypto_topup_config(_rl: None = Depends(config_rl)) -> dict[str, Any]:
    _require_enabled()
    return {"success": True, "data": service.public_config()}


@router.post(
    "/credits/crypto/claim",
    summary="Claim a stablecoin transfer as account credits",
    description=(
        "Verifies the transaction on-chain and credits the account 1 USD per token. The "
        "transfer must be a successful ERC-20 transfer of a listed token, to the chain's "
        "treasury address, from a wallet linked to this account, and at least "
        "`required_confirmations` deep. Only on-chain data is used.\n\n"
        "* **200** `credited` (or `already_credited` for a repeat by the same account): "
        "safe to retry, a transfer is credited exactly once.\n"
        "* **202** `pending`: not mined or not confirmed yet. Retry after "
        "`retry_after_seconds` (also in the `Retry-After` header).\n"
        "* **4xx/5xx** `{error: {type, code, message}}`, e.g. `invalid_tx_hash`, "
        "`unsupported_chain`, `tx_failed`, `wrong_recipient`, `unsupported_token`, "
        "`sender_not_linked`, `amount_below_minimum`, `amount_above_maximum`, "
        "`daily_cap_exceeded`, `tx_already_claimed` (409), `chain_unavailable` (503)."
    ),
    responses={202: {"description": "Pending: retry after retry_after_seconds"}},
)
async def post_crypto_claim(
    body: ClaimRequest,
    user: dict[str, Any] = Depends(get_current_user),
    _rl_user: None = Depends(claim_user_rl),
    _rl_ip: None = Depends(claim_ip_rl),
) -> Any:
    try:
        outcome = await service.claim(user["id"], body.chain, body.tx_hash)
    except service.ClaimError as e:
        _raise(e)
    content = {"success": outcome.http_status == 200, "data": outcome.data}
    headers = {"Retry-After": str(outcome.retry_after)} if outcome.retry_after else None
    return JSONResponse(status_code=outcome.http_status, content=content, headers=headers)


@router.get(
    "/credits/crypto/claims",
    summary="List this account's stablecoin top-ups",
    description=(
        "The account's recorded stablecoin transfers, newest first, with their status "
        "(`credited`, `pending_credit`, `credit_failed`; a `credit_failed` claim is finished "
        "by claiming the same tx_hash again). Filter with `tx_hash`."
    ),
)
async def get_crypto_claims(
    user: dict[str, Any] = Depends(get_current_user),
    _rl: None = Depends(claims_read_rl),
    limit: int = Query(50, ge=1, le=200),
    tx_hash: str | None = Query(None, max_length=80),
) -> dict[str, Any]:
    _require_enabled()
    normalized = None
    if tx_hash is not None:
        if not service.EVM_TX_HASH_RE.match(tx_hash):
            _raise(
                service.ClaimError(
                    400, "invalid_tx_hash", "tx_hash must be a 0x-prefixed 32-byte hex hash."
                )
            )
        normalized = tx_hash.lower()
    try:
        rows = await asyncio.to_thread(
            db.list_claims_for_user, user["id"], limit=limit, tx_hash=normalized
        )
    except db.CryptoTopupDBError:
        _raise(
            service.ClaimError(
                503,
                "temporarily_unavailable",
                "Top-up history is temporarily unavailable. Retry shortly.",
                error_type="service_unavailable",
                retry_after=10,
            )
        )
    return {"success": True, "data": {"claims": service.claim_history_view(rows)}}
