"""Tests for src/services/billing/crypto_topup.py (stablecoin top-up).

The chain RPC, the database and the credit ledger are all faked: nothing here
makes a network call or touches Supabase. The fake DB reproduces the
guarantees of crypto_topup_record_claim (UNIQUE (chain, tx_hash, log_index),
other-account refusal, daily cap) so the double-credit tests exercise the real
service logic around them; tests/sql/test_crypto_topups_sql.py proves the SQL
function itself against Postgres.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from src.config import crypto_topup as cfg
from src.services.billing import crypto_topup as svc

USER = 41
OTHER_USER = 42
TREASURY = "0x" + "11" * 20
WALLET = "0x" + "aa" * 20
OTHER_WALLET = "0x" + "cc" * 20
BASE_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ETH_USDT = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
FAKE_TOKEN = "0x" + "dd" * 20
TX = "0x" + "ab" * 32
BLOCK = 1000


def _topic(address: str) -> str:
    return "0x" + "0" * 24 + address[2:].lower()


def _log(token=BASE_USDC, frm=WALLET, to=TREASURY, amount=5_000_000, index=0) -> dict:
    return {
        "address": token,
        "topics": [svc.TRANSFER_TOPIC, _topic(frm), _topic(to)],
        "data": hex(amount),
        "logIndex": hex(index),
        "removed": False,
    }


def _receipt(logs=None, status="0x1", block=BLOCK) -> dict:
    return {
        "status": status,
        "blockNumber": hex(block),
        "blockHash": "0x" + "bb" * 32,
        "logs": [_log()] if logs is None else logs,
    }


class FakeRpc:
    def __init__(self, receipt, head=BLOCK + 29, chain_id=8453, error=False):
        self.receipt, self.head, self.chain_id, self.error = receipt, head, chain_id, error
        self.calls = 0

    async def fetch(self, tx_hash):
        self.calls += 1
        await asyncio.sleep(0)
        if self.error:
            raise svc.RpcError("eth_getTransactionReceipt: ConnectError")
        return svc._Receipt(chain_id=self.chain_id, head_block=self.head, receipt=self.receipt)


class FakeDB:
    """In-memory crypto_topups with the SQL function's guarantees."""

    def __init__(self):
        self.rows: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.next_id = 1
        self.fail_reads = False

    def get_claims_for_tx(self, chain, tx_hash):
        if self.fail_reads:
            raise svc.db.CryptoTopupDBError("lookup_failed")
        with self.lock:
            return [dict(r) for r in self.rows if r["chain"] == chain and r["tx_hash"] == tx_hash]

    def record_claim(self, *, user_id, chain, tx_hash, transfers, daily_cap_usd, **kw):
        with self.lock:
            same_tx = [r for r in self.rows if r["chain"] == chain and r["tx_hash"] == tx_hash]
            if any(r["user_id"] != user_id for r in same_tx):
                return {"status": "refused", "reason": "claimed_by_other"}
            indexes = {t["log_index"] for t in transfers}
            if any(r["log_index"] in indexes for r in same_tx):
                return {"status": "refused", "reason": "exists"}
            used = sum(Decimal(r["amount_usd"]) for r in self.rows if r["user_id"] == user_id)
            total = sum(Decimal(t["amount_usd"]) for t in transfers)
            if used + total > Decimal(daily_cap_usd):
                return {"status": "refused", "reason": "daily_cap", "used_today_usd": str(used)}
            ids = []
            for t in transfers:
                row = {
                    **t,
                    **kw,
                    "id": self.next_id,
                    "user_id": user_id,
                    "chain": chain,
                    "tx_hash": tx_hash,
                    "status": "pending_credit",
                    "created_at": datetime.now(UTC).isoformat(),
                }
                self.rows.append(row)
                ids.append(self.next_id)
                self.next_id += 1
            return {"status": "inserted", "ids": ids}

    def set_status(self, ids, status):
        with self.lock:
            for r in self.rows:
                if r["id"] in ids:
                    r["status"] = status


class FakeLedger:
    """add_credits_to_user idempotent on request_id, like atomic_add_credits."""

    def __init__(self):
        self.grants: dict[str, dict[str, Any]] = {}
        self.calls = 0
        self.fail = False
        self.lock = threading.Lock()

    def add_credits_to_user(self, **kwargs):
        with self.lock:
            self.calls += 1
            if self.fail:
                raise RuntimeError("db down")
            self.grants.setdefault(kwargs["request_id"], kwargs)

    def get_transaction_by_request_id(self, request_id):
        return self.grants.get(request_id)

    def total(self, user_id=USER) -> float:
        return sum(g["credits"] for g in self.grants.values() if g["user_id"] == user_id)


class FakePayments:
    """record_crypto_payment: one row per credit_request_id."""

    def __init__(self):
        self.rows: dict[str, dict[str, Any]] = {}
        self.fail = False
        self.lock = threading.Lock()

    def record_crypto_payment(self, *, user_id, credit_request_id, amount_usd, metadata):
        if self.fail:
            raise RuntimeError("payments insert failed")
        with self.lock:
            return self.rows.setdefault(
                credit_request_id,
                {
                    "user_id": user_id,
                    "credit_request_id": credit_request_id,
                    "amount_usd": amount_usd,
                    "metadata": metadata,
                },
            )


@pytest.fixture
def env(monkeypatch):
    for chain in ("BASE", "ETHEREUM", "BASE_SEPOLIA"):
        monkeypatch.delenv(f"CRYPTO_TOPUP_{chain}_ENABLED", raising=False)
        monkeypatch.delenv(f"CRYPTO_TOPUP_TOKENS_{chain}", raising=False)
        monkeypatch.delenv(f"CRYPTO_TOPUP_CONFIRMATIONS_{chain}", raising=False)
    for name in ("MIN", "MAX", "DAILY_CAP", "ALERT"):
        monkeypatch.delenv(f"CRYPTO_TOPUP_{name}_USD", raising=False)
    monkeypatch.setenv("CRYPTO_TOPUP_ENABLED", "true")
    monkeypatch.setenv("CRYPTO_TOPUP_RPC_URL_BASE", "https://rpc.example/fake-token-123")
    monkeypatch.setenv("CRYPTO_TREASURY_ADDRESS_BASE", TREASURY)
    monkeypatch.setenv("CRYPTO_TOPUP_RPC_URL_ETHEREUM", "https://eth.example/fake-token-456")
    monkeypatch.setenv("CRYPTO_TREASURY_ADDRESS_ETHEREUM", TREASURY)
    return monkeypatch


@pytest.fixture
def world(env, monkeypatch):
    fake_db, ledger, payments = FakeDB(), FakeLedger(), FakePayments()
    rpc = {"client": FakeRpc(_receipt())}
    wallets = {USER: {WALLET}, OTHER_USER: {OTHER_WALLET}}
    monkeypatch.setattr(svc.db, "get_claims_for_tx", fake_db.get_claims_for_tx)
    monkeypatch.setattr(svc.db, "record_claim", fake_db.record_claim)
    monkeypatch.setattr(svc.db, "set_status", fake_db.set_status)
    monkeypatch.setattr(svc, "rpc_client_for", lambda chain: rpc["client"])
    monkeypatch.setattr(svc, "linked_evm_wallets", lambda uid: wallets.get(uid, set()))
    import src.db.credit_transactions as ct
    import src.db.users as users

    monkeypatch.setattr(users, "add_credits_to_user", ledger.add_credits_to_user)
    monkeypatch.setattr(ct, "get_transaction_by_request_id", ledger.get_transaction_by_request_id)
    import src.db.payments as payments_db

    monkeypatch.setattr(payments_db, "record_crypto_payment", payments.record_crypto_payment)
    return {
        "db": fake_db,
        "ledger": ledger,
        "payments": payments,
        "rpc": rpc,
        "wallets": wallets,
    }


def _set_receipt(world, receipt, **kw):
    world["rpc"]["client"] = FakeRpc(receipt, **kw)


async def _error(coro) -> svc.ClaimError:
    with pytest.raises(svc.ClaimError) as exc:
        await coro
    return exc.value


# ==================== Pure helpers ====================


def test_decimals_math_is_exact():
    assert svc.raw_to_usd(1_234_567, 6) == Decimal("1.234567")
    assert svc.usd_str(svc.raw_to_usd(1_234_567, 6)) == "1.234567"
    assert svc.raw_to_usd(1, 6) == Decimal("0.000001")
    assert svc.raw_to_usd(500_000_000, 6) == Decimal("500")
    # 18 decimals: sub-micro-dollar dust is dropped, never rounded up.
    assert svc.raw_to_usd(1_234_567_999_999_999_999, 18) == Decimal("1.234567")


def test_request_id_is_deterministic_and_order_independent():
    a = svc.request_id_for("base", TX, [2, 0])
    assert a == svc.request_id_for("base", TX, [0, 2])
    assert a != svc.request_id_for("base", TX, [0])
    assert a != svc.request_id_for("ethereum", TX, [0, 2])


@pytest.mark.parametrize(
    "value,expected",
    [
        (TREASURY, TREASURY),
        ("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", BASE_USDC.lower()),  # valid EIP-55
        ("0x833589fcD6eDb6E08f4c7C32D4f71b54bdA02913", None),  # one char case flipped
        ("0x" + "0" * 40, None),
        ("0x1234", None),
        ("", None),
        (None, None),
    ],
)
def test_treasury_validation(value, expected):
    assert cfg.normalize_evm_treasury(value) == expected


def test_chain_defaults(env):
    assert cfg.chain_config("base").available
    assert cfg.chain_config("ethereum").available  # enabled by default
    sepolia = cfg.chain_config("base-sepolia")
    assert sepolia.enabled is False and not sepolia.available
    assert cfg.chain_config("solana") is None
    assert cfg.chain_config("base").confirmations == 30
    assert cfg.chain_config("ethereum").confirmations == 12


def test_chain_unavailable_without_treasury_or_rpc(env):
    env.delenv("CRYPTO_TREASURY_ADDRESS_BASE")
    assert not cfg.chain_config("base").available
    env.setenv("CRYPTO_TREASURY_ADDRESS_BASE", "0xnot-an-address")
    assert not cfg.chain_config("base").available
    env.setenv("CRYPTO_TREASURY_ADDRESS_BASE", TREASURY)
    env.delenv("CRYPTO_TOPUP_RPC_URL_BASE")
    assert not cfg.chain_config("base").available


def test_public_config_has_no_rpc_url(env):
    data = svc.public_config()
    text = repr(data)
    assert "fake-token" not in text and "rpc.example" not in text
    chains = {c["chain"]: c for c in data["chains"]}
    assert set(chains) == {"base", "ethereum"}
    assert chains["base"]["tokens"] == [
        {"symbol": "USDC", "contract_address": BASE_USDC, "decimals": 6}
    ]
    assert {t["symbol"] for t in chains["ethereum"]["tokens"]} == {"USDC", "USDT"}
    assert chains["base"]["treasury_address"] == cfg.to_checksum(TREASURY)
    assert data["min_usd_per_claim"] == "1.000000"


def test_token_allow_list(env):
    env.setenv("CRYPTO_TOPUP_TOKENS_ETHEREUM", "usdc")
    symbols = [t.symbol for t in cfg.chain_config("ethereum").tokens]
    assert symbols == ["USDC"]


# ==================== Claim: success ====================


async def test_success_credits_exact_amount_once(world):
    _set_receipt(world, _receipt([_log(amount=1_234_567)]))
    out = await svc.claim(USER, "base", TX.upper().replace("0X", "0x"))
    assert out.http_status == 200
    assert out.data["status"] == "credited"
    assert out.data["credited_usd"] == "1.234567"
    ledger = world["ledger"]
    assert ledger.calls == 1
    grant = next(iter(ledger.grants.values()))
    assert grant["credits"] == 1.234567
    assert grant["transaction_type"] == "crypto_topup"
    assert grant["metadata"]["tx_hash"] == TX
    assert grant["metadata"]["chain"] == "base"
    assert grant["metadata"]["transfers"][0]["from"] == WALLET
    assert grant["metadata"]["transfers"][0]["log_index"] == 0
    assert world["db"].rows[0]["status"] == "credited"


async def test_multiple_transfer_logs_are_summed_one_row_each(world):
    logs = [
        _log(amount=2_000_000, index=3),
        _log(amount=3_500_000, index=7),
        _log(frm=OTHER_WALLET, amount=9_000_000, index=8),  # not this account's wallet
        _log(to=OTHER_WALLET, amount=9_000_000, index=9),  # not to the treasury
        _log(token=FAKE_TOKEN, amount=9_000_000, index=10),  # not a configured token
    ]
    _set_receipt(world, _receipt(logs))
    out = await svc.claim(USER, "base", TX)
    assert out.data["credited_usd"] == "5.500000"
    assert [t["log_index"] for t in out.data["transfers"]] == [3, 7]
    assert len(world["db"].rows) == 2
    assert world["ledger"].total() == 5.5


async def test_ethereum_usdt(world):
    receipt = _receipt([_log(token=ETH_USDT, amount=10_000_000)])
    _set_receipt(world, receipt, chain_id=1, head=BLOCK + 11)
    out = await svc.claim(USER, "ethereum", TX)
    assert out.http_status == 200
    assert out.data["transfers"][0]["token"] == "USDT"


# ==================== Claim: verification failures ====================


async def test_wrong_token_contract(world):
    _set_receipt(world, _receipt([_log(token=FAKE_TOKEN)]))
    err = await _error(svc.claim(USER, "base", TX))
    assert (err.status_code, err.code) == (422, "unsupported_token")
    assert world["ledger"].calls == 0 and not world["db"].rows


async def test_usdt_contract_is_not_accepted_on_base(world):
    _set_receipt(world, _receipt([_log(token=ETH_USDT)]))
    err = await _error(svc.claim(USER, "base", TX))
    assert err.code == "unsupported_token"


async def test_no_token_transfer(world):
    _set_receipt(world, _receipt([]))
    err = await _error(svc.claim(USER, "base", TX))
    assert err.code == "no_token_transfer"


async def test_wrong_recipient(world):
    _set_receipt(world, _receipt([_log(to=OTHER_WALLET)]))
    err = await _error(svc.claim(USER, "base", TX))
    assert (err.status_code, err.code) == (422, "wrong_recipient")


async def test_sender_not_linked(world):
    _set_receipt(world, _receipt([_log(frm=OTHER_WALLET)]))
    err = await _error(svc.claim(USER, "base", TX))
    assert (err.status_code, err.code) == (403, "sender_not_linked")
    assert world["ledger"].calls == 0


async def test_failed_tx(world):
    _set_receipt(world, _receipt(status="0x0"))
    err = await _error(svc.claim(USER, "base", TX))
    assert (err.status_code, err.code) == (422, "tx_failed")


async def test_removed_log_is_ignored(world):
    log = _log()
    log["removed"] = True
    _set_receipt(world, _receipt([log]))
    err = await _error(svc.claim(USER, "base", TX))
    assert err.code == "no_token_transfer"


@pytest.mark.parametrize(
    "amount,code",
    [
        (999_999, "amount_below_minimum"),
        (500_000_001, "amount_above_maximum"),
    ],
)
async def test_amount_limits(world, amount, code):
    _set_receipt(world, _receipt([_log(amount=amount)]))
    err = await _error(svc.claim(USER, "base", TX))
    assert (err.status_code, err.code) == (422, code)
    assert not world["db"].rows and world["ledger"].calls == 0


async def test_limits_apply_to_the_summed_total(world):
    _set_receipt(world, _receipt([_log(amount=600_000, index=0), _log(amount=600_000, index=1)]))
    out = await svc.claim(USER, "base", TX)  # 0.6 + 0.6 >= $1 minimum
    assert out.data["credited_usd"] == "1.200000"


async def test_launch_cap_from_env(world, env):
    env.setenv("CRYPTO_TOPUP_MAX_USD", "50")
    _set_receipt(world, _receipt([_log(amount=50_000_001)]))
    err = await _error(svc.claim(USER, "base", TX))
    assert err.code == "amount_above_maximum"
    _set_receipt(world, _receipt([_log(amount=50_000_000)]))
    assert (await svc.claim(USER, "base", TX)).http_status == 200


async def test_daily_cap(world, env):
    env.setenv("CRYPTO_TOPUP_DAILY_CAP_USD", "8")
    _set_receipt(world, _receipt([_log(amount=5_000_000)]))
    assert (await svc.claim(USER, "base", TX)).http_status == 200
    second = "0x" + "cd" * 32
    err = await _error(svc.claim(USER, "base", second))
    assert (err.status_code, err.code) == (422, "daily_cap_exceeded")
    assert err.retry_after and err.retry_after <= 86400
    assert world["ledger"].calls == 1
    assert len(world["db"].rows) == 1  # nothing recorded for the refused claim


# ==================== Pending ====================


async def test_insufficient_confirmations_is_pending_not_failure(world):
    _set_receipt(world, _receipt(), head=BLOCK + 9)  # 10 of 30
    out = await svc.claim(USER, "base", TX)
    assert out.http_status == 202
    assert out.data["status"] == "pending"
    assert out.data["confirmations"] == 10
    assert out.data["required_confirmations"] == 30
    assert out.retry_after == out.data["retry_after_seconds"] == 40  # 20 blocks x 2 s
    assert not world["db"].rows and world["ledger"].calls == 0
    # Once deep enough the same claim succeeds.
    _set_receipt(world, _receipt(), head=BLOCK + 29)
    assert (await svc.claim(USER, "base", TX)).http_status == 200


async def test_confirmations_env_override(world, env):
    env.setenv("CRYPTO_TOPUP_CONFIRMATIONS_BASE", "100")
    _set_receipt(world, _receipt(), head=BLOCK + 29)
    out = await svc.claim(USER, "base", TX)
    assert out.http_status == 202 and out.data["required_confirmations"] == 100


async def test_not_mined_yet_is_pending(world):
    _set_receipt(world, None)
    out = await svc.claim(USER, "base", TX)
    assert out.http_status == 202
    assert out.data["reason"] == "not_found"


async def test_pending_check_comes_after_validation(world):
    """A wrong transfer fails at once instead of making the agent wait."""
    _set_receipt(world, _receipt([_log(to=OTHER_WALLET)]), head=BLOCK)
    err = await _error(svc.claim(USER, "base", TX))
    assert err.code == "wrong_recipient"


# ==================== Duplicates ====================


async def test_duplicate_claim_same_user_is_idempotent(world):
    first = await svc.claim(USER, "base", TX)
    again = await svc.claim(USER, "base", TX)
    assert first.data["status"] == "credited"
    assert again.http_status == 200
    assert again.data["status"] == "already_credited"
    assert again.data["newly_credited_usd"] == "0.000000"
    assert world["ledger"].calls == 1
    assert world["rpc"]["client"].calls == 1  # the repeat needs no RPC call


async def test_duplicate_claim_other_user_is_refused(world):
    world["wallets"][OTHER_USER].add(WALLET)  # even if the wallet moved accounts later
    await svc.claim(USER, "base", TX)
    err = await _error(svc.claim(OTHER_USER, "base", TX))
    assert (err.status_code, err.code) == (409, "tx_already_claimed")
    assert world["ledger"].total(OTHER_USER) == 0
    assert world["ledger"].calls == 1


async def test_concurrent_duplicate_same_user_credits_once(world):
    claims = [svc.claim(USER, "base", TX) for _ in range(5)]
    results = await asyncio.gather(*claims, return_exceptions=True)
    assert world["ledger"].calls == 1
    assert world["ledger"].total() == 5.0
    assert len(world["db"].rows) == 1
    statuses = sorted(r.data["status"] for r in results)
    assert statuses.count("credited") == 1
    assert set(statuses) <= {"credited", "already_credited", "processing"}


async def test_concurrent_claims_by_two_accounts_credit_one(world):
    world["wallets"][OTHER_USER].add(WALLET)
    results = await asyncio.gather(
        svc.claim(USER, "base", TX), svc.claim(OTHER_USER, "base", TX), return_exceptions=True
    )
    assert world["ledger"].calls == 1
    winners = [r for r in results if isinstance(r, svc.ClaimOutcome)]
    losers = [r for r in results if isinstance(r, svc.ClaimError)]
    assert len(winners) == 1 and len(losers) == 1
    assert losers[0].code == "tx_already_claimed"


async def test_credit_failure_is_recorded_and_retry_finishes_once(world):
    world["ledger"].fail = True
    err = await _error(svc.claim(USER, "base", TX))
    assert (err.status_code, err.code) == (502, "credit_failed")
    assert world["db"].rows[0]["status"] == "credit_failed"
    world["ledger"].fail = False
    out = await svc.claim(USER, "base", TX)
    assert out.http_status == 200 and out.data["status"] == "credited"
    assert out.data["newly_credited_usd"] == "5.000000"
    assert world["ledger"].total() == 5.0
    again = await svc.claim(USER, "base", TX)
    assert again.data["status"] == "already_credited"
    assert world["ledger"].total() == 5.0


def _stored_row(**overrides) -> dict[str, Any]:
    row = {
        "id": 99,
        "user_id": USER,
        "chain": "base",
        "tx_hash": TX,
        "log_index": 0,
        "status": "pending_credit",
        "amount_usd": "5.000000",
        "block_number": BLOCK,
        "confirmations": 30,
        "token_symbol": "USDC",
        "token_address": BASE_USDC.lower(),
        "from_address": WALLET,
        "amount_raw": "5000000",
    }
    row.update(overrides)
    return row


async def test_recent_unfinished_claim_reports_processing(world):
    world["db"].rows.append(
        _stored_row(
            credit_request_id=svc.request_id_for("base", TX, [0]),
            created_at=datetime.now(UTC).isoformat(),
        )
    )
    out = await svc.claim(USER, "base", TX)
    assert out.http_status == 202 and out.data["status"] == "processing"
    assert world["ledger"].calls == 0


async def test_stale_unfinished_claim_already_in_ledger_is_not_credited_again(world):
    request_id = svc.request_id_for("base", TX, [0])
    world["ledger"].grants[request_id] = {"user_id": USER, "credits": 5.0}
    world["db"].rows.append(
        _stored_row(
            credit_request_id=request_id,
            created_at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        )
    )
    out = await svc.claim(USER, "base", TX)
    assert out.data["status"] == "credited"
    assert out.data["newly_credited_usd"] == "0.000000"
    assert world["ledger"].calls == 0
    assert world["db"].rows[0]["status"] == "credited"


# ==================== Input / config errors ====================


async def test_disabled_flag(world, env):
    env.setenv("CRYPTO_TOPUP_ENABLED", "false")
    err = await _error(svc.claim(USER, "base", TX))
    assert (err.status_code, err.code) == (404, "crypto_topup_disabled")
    assert world["rpc"]["client"].calls == 0


@pytest.mark.parametrize("chain", ["solana", "base-sepolia", "", None, 5, "BASE "])
async def test_unknown_or_disabled_chain(world, chain):
    if chain == "BASE ":  # case/space-insensitive: accepted
        assert (await svc.claim(USER, chain, TX)).http_status == 200
        return
    err = await _error(svc.claim(USER, chain, TX))
    assert (err.status_code, err.code) == (400, "unsupported_chain")


async def test_chain_disabled_by_flag(world, env):
    env.setenv("CRYPTO_TOPUP_ETHEREUM_ENABLED", "false")
    err = await _error(svc.claim(USER, "ethereum", TX))
    assert err.code == "unsupported_chain"


@pytest.mark.parametrize(
    "tx_hash",
    ["", "0x1234", "ab" * 32, "0x" + "zz" * 32, "0x" + "ab" * 33, " " + TX, None, 123],
)
async def test_malformed_hash(world, tx_hash):
    err = await _error(svc.claim(USER, "base", tx_hash))
    assert (err.status_code, err.code) == (400, "invalid_tx_hash")
    assert world["rpc"]["client"].calls == 0


async def test_rpc_failure_is_503_without_details(world):
    world["rpc"]["client"] = FakeRpc(_receipt(), error=True)
    err = await _error(svc.claim(USER, "base", TX))
    assert (err.status_code, err.code) == (503, "chain_unavailable")
    assert "rpc.example" not in repr(err.detail())


async def test_rpc_on_wrong_chain_never_credits(world):
    _set_receipt(world, _receipt(), chain_id=84532)
    err = await _error(svc.claim(USER, "base", TX))
    assert err.code == "chain_unavailable"
    assert world["ledger"].calls == 0


async def test_db_read_failure_is_503(world):
    world["db"].fail_reads = True
    err = await _error(svc.claim(USER, "base", TX))
    assert (err.status_code, err.code) == (503, "temporarily_unavailable")


def test_error_detail_shape():
    detail = svc.ClaimError(400, "invalid_tx_hash", "bad", retry_after=3).detail()
    assert detail == {
        "error": {
            "type": "invalid_request_error",
            "code": "invalid_tx_hash",
            "message": "bad",
            "retry_after_seconds": 3,
        }
    }


# ==================== JSON-RPC client ====================


async def test_rpc_client_parses_results():
    def handler(request: httpx.Request) -> httpx.Response:
        method = json.loads(request.content)["method"]
        results = {
            "eth_chainId": "0x2105",
            "eth_blockNumber": hex(BLOCK + 40),
            "eth_getTransactionReceipt": _receipt(),
        }
        result = results[method]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    client = svc.EvmRpcClient("https://rpc.example/key", transport=httpx.MockTransport(handler))
    fetched = await client.fetch(TX)
    assert fetched.chain_id == 8453 and fetched.head_block == BLOCK + 40
    assert fetched.receipt["status"] == "0x1"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="upstream https://rpc.example/key exploded"),
        httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"message": "nope"}}),
        httpx.Response(200, text="not json"),
    ],
)
async def test_rpc_client_errors_never_carry_the_url(response):
    client = svc.EvmRpcClient(
        "https://rpc.example/fake-token", transport=httpx.MockTransport(lambda r: response)
    )
    with pytest.raises(svc.RpcError) as exc:
        await client.fetch(TX)
    assert "fake-token" not in str(exc.value) and "rpc.example" not in str(exc.value)
    assert exc.value.__cause__ is None


# ==================== payments row ====================


async def test_credited_claim_writes_one_completed_crypto_payment(world):
    _set_receipt(world, _receipt([_log(amount=1_234_567)]))
    await svc.claim(USER, "base", TX)
    await svc.claim(USER, "base", TX)  # repeat claim: no second row
    payments = world["payments"].rows
    assert len(payments) == 1
    row = next(iter(payments.values()))
    assert row["user_id"] == USER
    assert row["amount_usd"] == Decimal("1.234567")
    meta = row["metadata"]
    assert meta["provider"] == "crypto"
    assert meta["chain"] == "base"
    assert meta["tx_hash"] == TX
    assert meta["log_indexes"] == [0]
    assert row["credit_request_id"] == svc.request_id_for("base", TX, [0])


async def test_payment_row_failure_does_not_fail_the_credit(world):
    world["payments"].fail = True
    out = await svc.claim(USER, "base", TX)
    assert out.http_status == 200 and out.data["status"] == "credited"
    assert world["ledger"].total() == 5.0
    assert world["payments"].rows == {}


async def test_missing_payment_row_is_healed_when_credit_already_in_ledger(world):
    request_id = svc.request_id_for("base", TX, [0])
    world["ledger"].grants[request_id] = {"user_id": USER, "credits": 5.0}
    world["db"].rows.append(
        _stored_row(
            credit_request_id=request_id,
            created_at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        )
    )
    await svc.claim(USER, "base", TX)
    assert list(world["payments"].rows) == [request_id]
    assert world["ledger"].calls == 0
