"""Stablecoin top-up: an account funds its credits with an on-chain transfer.

Flow (docs/api/crypto-topup.md):

1. The account sends an ERC-20 ``transfer`` of a supported stablecoin from a
   wallet linked to it (SIWE sign-up or /auth/wallet/link) to the chain's
   treasury address.
2. It calls ``POST /v1/credits/crypto/claim {chain, tx_hash}``.
3. ``claim()`` reads the receipt over plain JSON-RPC and credits only what the
   chain says: receipt ``status == 1``; ``Transfer`` logs emitted by a
   configured token contract, to the treasury, from a wallet linked to the
   caller; at least the chain's confirmations deep; total within the per-claim
   min/max and the account's daily cap. Nothing the client sends besides the
   chain and the hash is used.
4. The transfers are recorded (crypto_topups, UNIQUE (chain, tx_hash,
   log_index)) BEFORE the credit is added, then credited through the same
   ``add_credits_to_user`` -> ``atomic_add_credits`` path as Stripe top-ups,
   idempotent on a request_id derived from the transfers. A transfer can
   therefore be credited once, to one account, however many times or from
   however many accounts it is claimed.
5. Once credited, the claim gets one completed ``payments`` row
   (payment_method ``crypto``, chain and tx hash in metadata), idempotent on
   the same request_id, so it shows in payment history and admin revenue.

1 token unit = 1 USD of credits, computed with integers only (raw amount and
the token's decimals) and turned into the ledger's float dollars at the last
step. No top-up fee and no first-top-up bonus apply (see the PR notes).
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from src.config import crypto_topup as cfg
from src.db import crypto_topups as db

logger = logging.getLogger(__name__)

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
TRANSACTION_TYPE = "crypto_topup"

EVM_TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_TOPIC_ADDRESS_RE = re.compile(r"^0x0{24}([0-9a-fA-F]{40})$")
_RPC_TIMEOUT_SECONDS = 10.0
# A claim recorded less than this long ago whose credit has not finished is
# assumed to be in flight in another request; the caller is asked to retry.
_IN_FLIGHT_SECONDS = 60
_USD_MICROS = 10**6

# Never change: existing request_ids are derived from it.
_GRANT_NAMESPACE = uuid.UUID("3b7c1d2e-5f40-4a8e-9c61-0d2f6b9a7e15")


# ==================== Results ====================


class ClaimError(Exception):
    """A claim that cannot succeed as sent. Rendered as
    ``{"error": {"type", "code", "message"}}``; ``message`` is safe to show."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        retry_after: int | None = None,
        extra: dict[str, Any] | None = None,
    ):
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.error_type = error_type
        self.retry_after = retry_after
        self.extra = extra or {}

    def detail(self) -> dict[str, Any]:
        error: dict[str, Any] = {
            "type": self.error_type,
            "code": self.code,
            "message": self.message,
        }
        if self.retry_after is not None:
            error["retry_after_seconds"] = self.retry_after
        error.update(self.extra)
        return {"error": error}


@dataclass
class ClaimOutcome:
    """A successful (200) or not-yet (202) claim."""

    http_status: int
    data: dict[str, Any]
    retry_after: int | None = None


@dataclass(frozen=True)
class Transfer:
    log_index: int
    token: cfg.TokenSpec
    from_address: str
    to_address: str
    amount_raw: int


@dataclass
class _Receipt:
    chain_id: int
    head_block: int
    receipt: dict[str, Any] | None = field(default=None)


# ==================== Pure helpers ====================


def raw_to_usd(amount_raw: int, decimals: int) -> Decimal:
    """Token base units -> USD, 1 token = 1 USD, integers only.

    Exact for decimals <= 6 (USDC/USDT); for more decimals the sub-micro-dollar
    remainder is dropped (never rounded up). 1234567 raw at 6 decimals is
    exactly Decimal("1.234567").
    """
    if amount_raw < 0 or decimals < 0:
        raise ValueError("amount and decimals must be non-negative")
    micros = amount_raw * _USD_MICROS // (10**decimals)
    return Decimal(micros).scaleb(-6)


def usd_str(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.000001')):f}"


def normalize_tx_hash(chain: cfg.ChainConfig, raw: Any) -> str:
    if chain.spec.family == cfg.EVM:
        if not isinstance(raw, str) or not EVM_TX_HASH_RE.match(raw):
            raise ClaimError(
                400,
                "invalid_tx_hash",
                "tx_hash must be a 0x-prefixed 32-byte hex transaction hash.",
            )
        return raw.lower()
    raise ClaimError(400, "unsupported_chain", "This chain is not supported.")  # pragma: no cover


def request_id_for(chain: str, tx_hash: str, log_indexes: list[int]) -> str:
    """Deterministic credit_transactions.request_id for one set of transfers."""
    joined = ",".join(str(i) for i in sorted(log_indexes))
    return str(uuid.uuid5(_GRANT_NAMESPACE, f"crypto:{chain}:{tx_hash}:{joined}"))


def _hex_int(value: Any) -> int:
    if not isinstance(value, str) or not value.startswith("0x"):
        raise ValueError("expected hex quantity")
    return int(value, 16)


def _topic_address(topic: Any) -> str | None:
    if not isinstance(topic, str):
        return None
    match = _TOPIC_ADDRESS_RE.match(topic)
    return ("0x" + match.group(1)).lower() if match else None


def _seconds_to_utc_midnight(now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


def _short(address: str) -> str:
    return f"{address[:8]}...{address[-4:]}" if len(address) > 16 else "<address>"


# ==================== JSON-RPC ====================


class RpcError(Exception):
    """The chain's RPC endpoint failed. Carries no URL or response body."""


class EvmRpcClient:
    """Minimal read-only JSON-RPC client. The URL may embed a provider key, so
    it is never logged and never part of an exception message."""

    def __init__(
        self,
        url: str,
        timeout: float = _RPC_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._url = url
        self._timeout = timeout
        self._transport = transport  # tests only

    async def _call(self, client: httpx.AsyncClient, method: str, params: list[Any]) -> Any:
        try:
            response = await client.post(
                self._url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as e:
            raise RpcError(f"{method}: {type(e).__name__}") from None
        if not isinstance(body, dict) or body.get("error") is not None or "result" not in body:
            raise RpcError(f"{method}: rpc error")
        return body["result"]

    async def fetch(self, tx_hash: str) -> _Receipt:
        async with httpx.AsyncClient(
            timeout=self._timeout, follow_redirects=False, transport=self._transport
        ) as client:
            chain_id, head, receipt = await asyncio.gather(
                self._call(client, "eth_chainId", []),
                self._call(client, "eth_blockNumber", []),
                self._call(client, "eth_getTransactionReceipt", [tx_hash]),
            )
        try:
            return _Receipt(
                chain_id=_hex_int(chain_id),
                head_block=_hex_int(head),
                receipt=receipt if isinstance(receipt, dict) else None,
            )
        except ValueError:
            raise RpcError("malformed rpc result") from None


def rpc_client_for(chain: cfg.ChainConfig) -> EvmRpcClient:
    return EvmRpcClient(chain.rpc_url or "")


# ==================== Verification ====================


def transfer_logs(receipt: dict[str, Any], chain: cfg.ChainConfig) -> list[Transfer]:
    """Transfer logs of the chain's configured tokens (any sender/recipient)."""
    found: list[Transfer] = []
    for log in receipt.get("logs") or []:
        if not isinstance(log, dict) or log.get("removed") is True:
            continue
        token = chain.token_by_address(str(log.get("address") or ""))
        if token is None:
            continue
        topics = log.get("topics") or []
        if len(topics) != 3 or str(topics[0]).lower() != TRANSFER_TOPIC:
            continue
        sender, recipient = _topic_address(topics[1]), _topic_address(topics[2])
        if sender is None or recipient is None:
            continue
        try:
            amount = _hex_int(log.get("data"))
            log_index = _hex_int(log.get("logIndex"))
        except ValueError:
            continue
        if amount <= 0:
            continue
        found.append(Transfer(log_index, token, sender, recipient, amount))
    return found


def _any_transfer_to(receipt: dict[str, Any], treasury: str) -> bool:
    for log in receipt.get("logs") or []:
        if not isinstance(log, dict) or log.get("removed") is True:
            continue
        topics = log.get("topics") or []
        if len(topics) == 3 and str(topics[0]).lower() == TRANSFER_TOPIC:
            if _topic_address(topics[2]) == treasury:
                return True
    return False


def linked_evm_wallets(user_id: int) -> set[str]:
    from src.db.user_wallets import get_wallets_for_user, is_evm_wallet

    return {
        str(w.get("wallet_address") or "").lower()
        for w in get_wallets_for_user(user_id)
        if is_evm_wallet(w) and w.get("wallet_address")
    }


def select_transfers(
    receipt: dict[str, Any], chain: cfg.ChainConfig, linked: set[str]
) -> list[Transfer]:
    """The receipt's qualifying transfers, or a ClaimError saying why none."""
    treasury = chain.treasury_address or ""
    token_logs = transfer_logs(receipt, chain)
    if not token_logs:
        if _any_transfer_to(receipt, treasury):
            raise ClaimError(
                422,
                "unsupported_token",
                "The transfer is not of a supported token on this chain. "
                "See GET /v1/credits/crypto/config.",
                error_type="payment_verification_error",
            )
        raise ClaimError(
            422,
            "no_token_transfer",
            "The transaction contains no transfer of a supported token.",
            error_type="payment_verification_error",
        )
    to_treasury = [t for t in token_logs if t.to_address == treasury]
    if not to_treasury:
        raise ClaimError(
            422,
            "wrong_recipient",
            "The transfer was not sent to the Gatewayz treasury address for this chain.",
            error_type="payment_verification_error",
        )
    mine = [t for t in to_treasury if t.from_address in linked]
    if not mine:
        raise ClaimError(
            403,
            "sender_not_linked",
            "The transfer was sent from a wallet that is not linked to this account.",
            error_type="payment_verification_error",
        )
    return sorted(mine, key=lambda t: t.log_index)


# ==================== Claim ====================


def _transfer_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "log_index": row.get("log_index"),
        "token": row.get("token_symbol"),
        "from": row.get("from_address"),
        "amount_raw": str(row.get("amount_raw")),
        "amount_usd": usd_str(Decimal(str(row.get("amount_usd")))),
    }


def _credited_view(
    chain: cfg.ChainConfig, tx_hash: str, rows: list[dict[str, Any]], newly: Decimal, status: str
) -> dict[str, Any]:
    total = sum((Decimal(str(r.get("amount_usd"))) for r in rows), Decimal(0))
    first = rows[0] if rows else {}
    return {
        "status": status,
        "chain": chain.spec.key,
        "tx_hash": tx_hash,
        "credited_usd": usd_str(total),
        "newly_credited_usd": usd_str(newly),
        "block_number": first.get("block_number"),
        "confirmations": first.get("confirmations"),
        "transfers": [_transfer_view(r) for r in sorted(rows, key=lambda r: r["log_index"])],
    }


def _age_seconds(row: dict[str, Any]) -> float:
    raw = row.get("created_at")
    try:
        created = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return (datetime.now(UTC) - created).total_seconds()


def _add_credits(
    *,
    user_id: int,
    chain: cfg.ChainConfig,
    tx_hash: str,
    rows: list[dict[str, Any]],
    request_id: str,
) -> Decimal:
    """Credit one recorded claim through the Stripe top-up path. Blocking."""
    from src.db.users import add_credits_to_user

    amount = sum((Decimal(str(r["amount_usd"])) for r in rows), Decimal(0))
    tokens = sorted({str(r["token_symbol"]) for r in rows})
    first = rows[0]
    add_credits_to_user(
        user_id=user_id,
        credits=float(amount),  # ledger representation: float dollars
        transaction_type=TRANSACTION_TYPE,
        description=f"Crypto top-up - ${usd_str(amount)} {'/'.join(tokens)} on {chain.spec.name}",
        metadata={
            "source": TRANSACTION_TYPE,
            "chain": chain.spec.key,
            "chain_id": chain.spec.chain_id,
            "token": "/".join(tokens),
            "tx_hash": tx_hash,
            "block_number": first.get("block_number"),
            "block_hash": first.get("block_hash"),
            "amount_usd": usd_str(amount),
            "transfers": [
                {
                    "log_index": r["log_index"],
                    "token": r["token_symbol"],
                    "token_address": r["token_address"],
                    "from": r["from_address"],
                    "amount_raw": str(r["amount_raw"]),
                }
                for r in rows
            ],
        },
        request_id=request_id,
    )
    return amount


def _record_payment(
    *,
    user_id: int,
    chain: cfg.ChainConfig,
    tx_hash: str,
    rows: list[dict[str, Any]],
    request_id: str,
) -> None:
    """Write the claim's completed ``payments`` row so it shows in payment
    history and admin revenue like a card top-up. Idempotent per claim
    (request_id). Blocking. Never raises: the credit has already been added,
    so a failure here is logged and sent to Sentry, and the next claim of the
    same transaction that reaches the ledger check writes it."""
    from src.db.payments import record_crypto_payment

    amount = sum((Decimal(str(r["amount_usd"])) for r in rows), Decimal(0))
    tokens = sorted({str(r["token_symbol"]) for r in rows})
    try:
        record_crypto_payment(
            user_id=user_id,
            credit_request_id=request_id,
            amount_usd=amount,
            metadata={
                "source": TRANSACTION_TYPE,
                "provider": "crypto",
                "chain": chain.spec.key,
                "chain_id": chain.spec.chain_id,
                "token": "/".join(tokens),
                "tx_hash": tx_hash,
                "log_indexes": sorted(int(r["log_index"]) for r in rows),
                "from_addresses": sorted({str(r["from_address"]) for r in rows}),
                "block_number": rows[0].get("block_number"),
            },
        )
    except Exception as e:  # noqa: BLE001 - the credit already succeeded
        logger.error(
            "crypto_topup payments row failed: user=%s chain=%s tx=%s err=%s",
            user_id,
            chain.spec.key,
            tx_hash,
            type(e).__name__,
        )
        try:
            from src.utils.sentry_context import capture_error

            capture_error(
                e,
                context_type="crypto_topup",
                context_data={"user_id": user_id, "chain": chain.spec.key, "tx_hash": tx_hash},
                tags={"crypto_topup": "payment_row_failed", "chain": chain.spec.key},
                level="error",
            )
        except Exception:  # noqa: BLE001 - alerting never breaks a credit
            pass


def _alert_if_large(user_id: int, chain: cfg.ChainConfig, tx_hash: str, amount: Decimal) -> None:
    if amount < cfg.limits().alert_usd:
        return
    logger.warning(
        "crypto_topup large grant: user=%s chain=%s tx=%s usd=%s",
        user_id,
        chain.spec.key,
        tx_hash,
        usd_str(amount),
    )
    try:
        from src.utils.sentry_context import capture_error

        capture_error(
            RuntimeError("Large crypto top-up credited"),
            context_type="crypto_topup",
            context_data={
                "user_id": user_id,
                "chain": chain.spec.key,
                "tx_hash": tx_hash,
                "amount_usd": usd_str(amount),
            },
            tags={"crypto_topup": "large_grant", "chain": chain.spec.key},
            level="warning",
        )
    except Exception:  # noqa: BLE001 - alerting never breaks a credit
        pass


async def _credit_group(
    user_id: int, chain: cfg.ChainConfig, tx_hash: str, rows: list[dict[str, Any]]
) -> Decimal:
    """Credit recorded rows of one claim (same credit_request_id); returns the
    amount newly credited (0 when the ledger already had it)."""
    from src.db.credit_transactions import get_transaction_by_request_id

    request_id = str(rows[0]["credit_request_id"])
    ids = [r["id"] for r in rows]
    if await asyncio.to_thread(get_transaction_by_request_id, request_id):
        await asyncio.to_thread(db.set_status, ids, "credited")
        # Heals a claim whose payments row was not written after its credit.
        await asyncio.to_thread(
            _record_payment,
            user_id=user_id,
            chain=chain,
            tx_hash=tx_hash,
            rows=rows,
            request_id=request_id,
        )
        return Decimal(0)
    try:
        amount = await asyncio.to_thread(
            _add_credits,
            user_id=user_id,
            chain=chain,
            tx_hash=tx_hash,
            rows=rows,
            request_id=request_id,
        )
    except Exception as e:
        logger.error(
            "crypto_topup credit failed: user=%s chain=%s tx=%s err=%s",
            user_id,
            chain.spec.key,
            tx_hash,
            type(e).__name__,
        )
        await asyncio.to_thread(db.set_status, ids, "credit_failed")
        raise ClaimError(
            502,
            "credit_failed",
            "The transfer is verified and recorded but the credit could not be added yet. "
            "Retry the same claim; it will be credited exactly once.",
            error_type="service_unavailable",
            retry_after=10,
        ) from None
    await asyncio.to_thread(db.set_status, ids, "credited")
    for r in rows:
        r["status"] = "credited"
    await asyncio.to_thread(
        _record_payment,
        user_id=user_id,
        chain=chain,
        tx_hash=tx_hash,
        rows=rows,
        request_id=request_id,
    )
    logger.info(
        "crypto_topup credited: user=%s chain=%s tx=%s logs=%s usd=%s",
        user_id,
        chain.spec.key,
        tx_hash,
        [r["log_index"] for r in rows],
        usd_str(amount),
    )
    _alert_if_large(user_id, chain, tx_hash, amount)
    return amount


async def _settle_existing(
    user_id: int, chain: cfg.ChainConfig, tx_hash: str, rows: list[dict[str, Any]]
) -> ClaimOutcome:
    """The caller already has recorded transfers for this tx: report them,
    finishing any credit a previous request left undone."""
    unfinished = [r for r in rows if r.get("status") != "credited"]
    if not unfinished:
        return ClaimOutcome(
            200, _credited_view(chain, tx_hash, rows, Decimal(0), "already_credited")
        )
    if any(
        r.get("status") == "pending_credit" and _age_seconds(r) < _IN_FLIGHT_SECONDS
        for r in unfinished
    ):
        data = {
            "status": "processing",
            "chain": chain.spec.key,
            "tx_hash": tx_hash,
            "retry_after_seconds": 5,
        }
        return ClaimOutcome(202, data, retry_after=5)
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in unfinished:
        groups.setdefault(str(r["credit_request_id"]), []).append(r)
    newly = Decimal(0)
    for group in groups.values():
        newly += await _credit_group(user_id, chain, tx_hash, group)
    return ClaimOutcome(200, _credited_view(chain, tx_hash, rows, newly, "credited"))


def _resolve_chain(chain_key: Any) -> cfg.ChainConfig:
    chain = cfg.chain_config(chain_key.strip().lower()) if isinstance(chain_key, str) else None
    if chain is None or not chain.available:
        raise ClaimError(
            400,
            "unsupported_chain",
            "This chain is not enabled for top-ups. See GET /v1/credits/crypto/config.",
        )
    return chain


def _claimed_by_other() -> ClaimError:
    return ClaimError(
        409,
        "tx_already_claimed",
        "This transaction has already been claimed by another account.",
        error_type="payment_verification_error",
    )


def _unavailable(code: str = "temporarily_unavailable", retry_after: int = 10) -> ClaimError:
    messages = {
        "temporarily_unavailable": "Top-ups are temporarily unavailable. Retry shortly.",
        "chain_unavailable": (
            "Could not verify the transaction on the chain right now. Retry shortly."
        ),
    }
    return ClaimError(
        503,
        code,
        messages[code],
        error_type="service_unavailable",
        retry_after=retry_after,
    )


def _verification_error(status: int, code: str, message: str, **kwargs: Any) -> ClaimError:
    return ClaimError(status, code, message, error_type="payment_verification_error", **kwargs)


def _pending(
    chain: cfg.ChainConfig, tx_hash: str, reason: str, confirmations: int, wait: int, message: str
) -> ClaimOutcome:
    data = {
        "status": "pending",
        "reason": reason,
        "chain": chain.spec.key,
        "tx_hash": tx_hash,
        "confirmations": confirmations,
        "required_confirmations": chain.confirmations,
        "retry_after_seconds": wait,
        "message": message,
    }
    return ClaimOutcome(202, data, retry_after=wait)


async def _existing_rows(chain: cfg.ChainConfig, tx_hash: str) -> list[dict[str, Any]]:
    try:
        return await asyncio.to_thread(db.get_claims_for_tx, chain.spec.key, tx_hash)
    except db.CryptoTopupDBError:
        raise _unavailable() from None


async def _fetch_receipt(chain: cfg.ChainConfig, tx_hash: str) -> _Receipt:
    try:
        fetched = await rpc_client_for(chain).fetch(tx_hash)
    except RpcError as e:
        logger.warning("crypto_topup rpc failed: chain=%s err=%s", chain.spec.key, e)
        raise _unavailable("chain_unavailable", 15) from None
    if fetched.chain_id != chain.spec.chain_id:
        # The RPC URL points at another chain: a deployment mistake that must
        # never credit anything. Loud in logs, generic to the caller.
        logger.error(
            "crypto_topup misconfigured RPC: chain=%s expected_id=%s got_id=%s",
            chain.spec.key,
            chain.spec.chain_id,
            fetched.chain_id,
        )
        raise _unavailable("chain_unavailable", 60)
    return fetched


def _check_amount(total: Decimal, limits: cfg.Limits) -> None:
    if total < limits.min_usd:
        raise _verification_error(
            422,
            "amount_below_minimum",
            f"The transfer total ${usd_str(total)} is below the minimum of "
            f"${usd_str(limits.min_usd)} per claim.",
        )
    if total > limits.max_usd:
        raise _verification_error(
            422,
            "amount_above_maximum",
            f"The transfer total ${usd_str(total)} is above the maximum of "
            f"${usd_str(limits.max_usd)} per claim. It was not credited; contact support.",
        )


async def _record(
    user_id: int,
    chain: cfg.ChainConfig,
    tx_hash: str,
    receipt_block: tuple[int, str, int],
    transfers: list[Transfer],
    limits: cfg.Limits,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    block_number, block_hash, confirmations = receipt_block
    request_id = request_id_for(chain.spec.key, tx_hash, [t.log_index for t in transfers])
    rows_in = [
        {
            "log_index": t.log_index,
            "token_symbol": t.token.symbol,
            "token_address": t.token.address.lower(),
            "from_address": t.from_address,
            "to_address": t.to_address,
            "amount_raw": str(t.amount_raw),
            "decimals": t.token.decimals,
            "amount_usd": usd_str(raw_to_usd(t.amount_raw, t.token.decimals)),
        }
        for t in transfers
    ]
    try:
        recorded = await asyncio.to_thread(
            db.record_claim,
            user_id=user_id,
            chain=chain.spec.key,
            chain_id=chain.spec.chain_id,
            tx_hash=tx_hash,
            block_number=block_number,
            block_hash=block_hash,
            confirmations=confirmations,
            credit_request_id=request_id,
            transfers=rows_in,
            daily_cap_usd=usd_str(limits.daily_cap_usd),
        )
    except db.CryptoTopupDBError:
        raise _unavailable() from None
    return recorded, rows_in, request_id


async def claim(user_id: int, chain_key: Any, tx_hash_raw: Any) -> ClaimOutcome:
    """Verify one transaction on-chain and credit the caller. Raises
    ClaimError for anything that is not a 200/202."""
    if not cfg.topup_enabled():
        raise ClaimError(404, "crypto_topup_disabled", "Stablecoin top-ups are not enabled.")
    chain = _resolve_chain(chain_key)
    tx_hash = normalize_tx_hash(chain, tx_hash_raw)

    # Already recorded? Another account's -> 409; ours -> report / finish it.
    existing = await _existing_rows(chain, tx_hash)
    if any(r.get("user_id") != user_id for r in existing):
        raise _claimed_by_other()
    if existing:
        return await _settle_existing(user_id, chain, tx_hash, existing)

    fetched = await _fetch_receipt(chain, tx_hash)
    receipt = fetched.receipt
    if receipt is None:
        wait = chain.spec.block_time_seconds * 5
        message = "Transaction not found yet. If you just sent it, retry shortly."
        return _pending(chain, tx_hash, "not_found", 0, wait, message)
    try:
        status = _hex_int(receipt.get("status"))
        block_number = _hex_int(receipt.get("blockNumber"))
    except ValueError:
        raise _unavailable("chain_unavailable", 15) from None
    if status != 1:
        raise _verification_error(
            422,
            "tx_failed",
            "The transaction failed on-chain (status 0); nothing was transferred.",
        )

    linked = await asyncio.to_thread(linked_evm_wallets, user_id)
    transfers = select_transfers(receipt, chain, linked)

    confirmations = max(0, fetched.head_block - block_number + 1)
    if confirmations < chain.confirmations:
        wait = max(1, (chain.confirmations - confirmations) * chain.spec.block_time_seconds)
        message = (
            f"Waiting for confirmations ({confirmations}/{chain.confirmations}). "
            f"Retry after {wait} seconds."
        )
        return _pending(chain, tx_hash, "confirmations", confirmations, wait, message)

    limits = cfg.limits()
    total = sum((raw_to_usd(t.amount_raw, t.token.decimals) for t in transfers), Decimal(0))
    _check_amount(total, limits)

    block_hash = str(receipt.get("blockHash") or "").lower()
    recorded, rows_in, request_id = await _record(
        user_id, chain, tx_hash, (block_number, block_hash, confirmations), transfers, limits
    )

    if recorded["status"] == "refused":
        reason = recorded.get("reason")
        if reason == "claimed_by_other":
            raise _claimed_by_other()
        if reason == "exists":
            # A concurrent claim recorded it first. Re-read: same account ->
            # report/finish it; another account -> 409. Never credit here.
            rows = await _existing_rows(chain, tx_hash)
            if not rows or any(r.get("user_id") != user_id for r in rows):
                raise _claimed_by_other()
            return await _settle_existing(user_id, chain, tx_hash, rows)
        if reason == "daily_cap":
            raise _verification_error(
                422,
                "daily_cap_exceeded",
                f"This claim would exceed the daily top-up cap of "
                f"${usd_str(limits.daily_cap_usd)} per account. Nothing was recorded; claim "
                "it again after the cap resets at 00:00 UTC.",
                retry_after=_seconds_to_utc_midnight(),
            )
        logger.error("crypto_topup record refused: user=%s reason=%s", user_id, reason)
        raise _unavailable()

    ids = list(recorded.get("ids") or [])
    if len(ids) != len(rows_in):
        logger.error("crypto_topup record returned %s ids for %s rows", len(ids), len(rows_in))
        raise _unavailable()
    rows = [
        {
            **row,
            "id": row_id,
            "credit_request_id": request_id,
            "block_number": block_number,
            "block_hash": block_hash,
            "confirmations": confirmations,
            "status": "pending_credit",
        }
        for row, row_id in zip(rows_in, ids, strict=True)
    ]
    newly = await _credit_group(user_id, chain, tx_hash, rows)
    return ClaimOutcome(200, _credited_view(chain, tx_hash, rows, newly, "credited"))


# ==================== Views ====================


def public_config() -> dict[str, Any]:
    """What an agent needs to pay: enabled chains, tokens, treasury,
    confirmations, limits. No RPC URLs."""
    limits = cfg.limits()
    chains = []
    for chain in cfg.available_chains():
        chains.append(
            {
                "chain": chain.spec.key,
                "name": chain.spec.name,
                "family": chain.spec.family,
                "chain_id": chain.spec.chain_id,
                "testnet": chain.spec.testnet,
                "treasury_address": cfg.to_checksum(chain.treasury_address or ""),
                "required_confirmations": chain.confirmations,
                "approx_block_time_seconds": chain.spec.block_time_seconds,
                "tokens": [
                    {"symbol": t.symbol, "contract_address": t.address, "decimals": t.decimals}
                    for t in chain.tokens
                ],
            }
        )
    return {
        "enabled": True,
        "usd_per_token": "1",
        "min_usd_per_claim": usd_str(limits.min_usd),
        "max_usd_per_claim": usd_str(limits.max_usd),
        "daily_cap_usd_per_account": usd_str(limits.daily_cap_usd),
        "chains": chains,
        "claim_endpoint": "POST /v1/credits/crypto/claim",
        "requirements": [
            "Send an ERC-20 transfer of a listed token to the chain's treasury_address.",
            (
                "Send it from a wallet linked to your Gatewayz account (SIWE sign-in or "
                "/auth/wallet/link). Transfers from exchanges or unlinked wallets cannot "
                "be credited."
            ),
            (
                "Then call the claim endpoint with {chain, tx_hash}; a 202 means retry "
                "after retry_after_seconds."
            ),
        ],
    }


def claim_history_view(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "chain": r.get("chain"),
            "tx_hash": r.get("tx_hash"),
            "log_index": r.get("log_index"),
            "token": r.get("token_symbol"),
            "from": r.get("from_address"),
            "amount_raw": str(r.get("amount_raw")),
            "amount_usd": usd_str(Decimal(str(r.get("amount_usd")))),
            "block_number": r.get("block_number"),
            "confirmations": r.get("confirmations"),
            "status": r.get("status"),
            "created_at": r.get("created_at"),
            "credited_at": r.get("credited_at"),
        }
        for r in rows
    ]
