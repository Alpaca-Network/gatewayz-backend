"""crypto_topups + crypto_topup_record_claim against the real migrated schema
(CI-only; migration 20261128120000).

Proves the double-spend guard (a transfer is recorded once, for one account,
including under concurrent claims), the daily cap, and that anon /
authenticated cannot read the table or call the function.
"""

from __future__ import annotations

import json
import secrets
import threading
import uuid

import psycopg
import pytest

from tests.sql.test_job_usage_v2_sql import _insert_user

WALLET = "0x" + "aa" * 20
TREASURY = "0x" + "11" * 20
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"


def _transfer(log_index=0, usd="5.000000", raw="5000000"):
    return {
        "log_index": log_index,
        "token_symbol": "USDC",
        "token_address": USDC,
        "from_address": WALLET,
        "to_address": TREASURY,
        "amount_raw": raw,
        "decimals": 6,
        "amount_usd": usd,
    }


def _record(cur, user_id, tx_hash, transfers, cap="1000"):
    cur.execute(
        """
        SELECT public.crypto_topup_record_claim(
            p_user_id => %s, p_chain => 'base', p_chain_id => 8453, p_tx_hash => %s,
            p_block_number => 100, p_block_hash => %s, p_confirmations => 30,
            p_credit_request_id => %s, p_transfers => %s::jsonb, p_daily_cap_usd => %s)
        """,
        (user_id, tx_hash, "0x" + "bb" * 32, str(uuid.uuid4()), json.dumps(transfers), cap),
    )
    return cur.fetchone()[0]


def _tx() -> str:
    return "0x" + secrets.token_hex(32)


def test_records_each_transfer_once(db):
    with db.cursor() as cur:
        user = _insert_user(cur)
        tx = _tx()
        first = _record(cur, user, tx, [_transfer(0), _transfer(3)])
        assert first["status"] == "inserted" and len(first["ids"]) == 2
        again = _record(cur, user, tx, [_transfer(0)])
        assert again == {"status": "refused", "reason": "exists"}
        cur.execute("SELECT count(*) FROM crypto_topups WHERE tx_hash = %s", (tx,))
        assert cur.fetchone()[0] == 2


def test_another_account_cannot_claim_the_tx(db):
    with db.cursor() as cur:
        owner, other = _insert_user(cur), _insert_user(cur)
        tx = _tx()
        assert _record(cur, owner, tx, [_transfer(0)])["status"] == "inserted"
        refused = _record(cur, other, tx, [_transfer(1)])
        assert refused == {"status": "refused", "reason": "claimed_by_other"}


def test_unique_constraint_backs_the_function(db):
    with db.cursor() as cur:
        user = _insert_user(cur)
        tx = _tx()
        _record(cur, user, tx, [_transfer(0)])
        cur.execute("SAVEPOINT s")
        with pytest.raises(psycopg.errors.UniqueViolation):
            cur.execute(
                """
                INSERT INTO crypto_topups (user_id, chain, tx_hash, log_index, token_symbol,
                    token_address, from_address, to_address, amount_raw, decimals, amount_usd,
                    block_number, block_hash, confirmations, credit_request_id)
                VALUES (%s, 'base', %s, 0, 'USDC', %s, %s, %s, 1, 6, 1, 1, '0x', 30, %s)
                """,
                (user, tx, USDC, WALLET, TREASURY, str(uuid.uuid4())),
            )
        cur.execute("ROLLBACK TO SAVEPOINT s")


def test_daily_cap(db):
    with db.cursor() as cur:
        user = _insert_user(cur)
        assert _record(cur, user, _tx(), [_transfer(usd="30")], cap="50")["status"] == "inserted"
        refused = _record(cur, user, _tx(), [_transfer(usd="25")], cap="50")
        assert refused["status"] == "refused" and refused["reason"] == "daily_cap"
        assert _record(cur, user, _tx(), [_transfer(usd="20")], cap="50")["status"] == "inserted"


def test_rejects_malformed_rows(db):
    with db.cursor() as cur:
        user = _insert_user(cur)
        assert _record(cur, user, _tx(), [])["reason"] == "invalid"
        cur.execute("SAVEPOINT s")
        with pytest.raises(psycopg.errors.CheckViolation):
            _record(cur, user, "0xNOTAHASH", [_transfer()])
        cur.execute("ROLLBACK TO SAVEPOINT s")


def test_concurrent_claims_record_once(connect):
    setup = connect()
    with setup.cursor() as cur:
        owner, other = _insert_user(cur), _insert_user(cur)
    tx = _tx()
    results: list[dict] = []
    barrier = threading.Barrier(6)

    def worker(user_id):
        conn = connect()
        with conn.cursor() as cur:
            barrier.wait()
            results.append(_record(cur, user_id, tx, [_transfer(0)]))

    threads = [threading.Thread(target=worker, args=(u,)) for u in [owner] * 3 + [other] * 3]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    try:
        assert sum(r["status"] == "inserted" for r in results) == 1
        assert len(results) == 6
        with setup.cursor() as cur:
            cur.execute("SELECT count(*) FROM crypto_topups WHERE tx_hash = %s", (tx,))
            assert cur.fetchone()[0] == 1
    finally:
        with setup.cursor() as cur:
            cur.execute("DELETE FROM crypto_topups WHERE tx_hash = %s", (tx,))
            cur.execute("DELETE FROM users WHERE id IN (%s, %s)", (owner, other))


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_public_roles_cannot_read_or_call(db, role):
    with db.cursor() as cur:
        user = _insert_user(cur)
        _record(cur, user, _tx(), [_transfer()])
        for sql in (
            "SELECT * FROM crypto_topups",
            "SELECT public.crypto_topup_record_claim(1, 'base', 8453, '0x', 1, '0x', 1, "
            "gen_random_uuid(), '[]'::jsonb, 1)",
        ):
            cur.execute("SAVEPOINT s")
            cur.execute(f"SET LOCAL ROLE {role}")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(sql)
            cur.execute("ROLLBACK TO SAVEPOINT s")


# ==================== payments row idempotency (20261129030000) ====================


def _insert_crypto_payment(cur, user_id, request_id, method="crypto"):
    cur.execute(
        """
        INSERT INTO public.payments (user_id, amount_usd, amount_cents, currency,
                                     payment_method, status, metadata)
        VALUES (%s, 5.00, 500, 'usd', %s, 'completed', %s::jsonb)
        """,
        (user_id, method, json.dumps({"credit_request_id": request_id})),
    )


def test_one_crypto_payments_row_per_claim(db):
    with db.cursor() as cur:
        user = _insert_user(cur)
        request_id = str(uuid.uuid4())
        _insert_crypto_payment(cur, user, request_id)
        # Other payment methods are not constrained by the crypto index.
        _insert_crypto_payment(cur, user, request_id, method="stripe")
        _insert_crypto_payment(cur, user, str(uuid.uuid4()))
        with pytest.raises(psycopg.errors.UniqueViolation):
            _insert_crypto_payment(cur, user, request_id)
