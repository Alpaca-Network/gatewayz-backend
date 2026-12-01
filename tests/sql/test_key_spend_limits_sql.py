"""Per-key dollar caps, against the real migrated schema (CI-only).

Migration 20261130000000: api_keys_new.spend_limit_usd / spend_limit_period
and get_api_key_spend_total, which sums the api_usage ledger rows that
deduct_credits stamps with metadata.api_key_id.
"""

from __future__ import annotations

import json

from tests.sql.test_job_usage_v2_sql import _insert_user

FN = "public.get_api_key_spend_total(bigint, timestamp with time zone)"


def _charge(cur, user_id, amount, key_id=None, ttype="api_usage", age="0 seconds"):
    meta = {"model": "m"}
    if key_id is not None:
        meta["api_key_id"] = key_id
    cur.execute(
        """
        INSERT INTO public.credit_transactions
            (user_id, amount, transaction_type, description, metadata,
             balance_before, balance_after, created_at)
        VALUES (%s, %s, %s, 'test', %s::jsonb, 100, 100, now() - %s::interval)
        """,
        (user_id, amount, ttype, json.dumps(meta), age),
    )


def _spend(cur, key_id, since_sql="NULL"):
    cur.execute(f"SELECT public.get_api_key_spend_total(%s, {since_sql})", (key_id,))
    return float(cur.fetchone()[0])


def test_columns_and_constraints_exist(db):
    with db.cursor() as cur:
        cur.execute("""
            SELECT column_name, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'api_keys_new'
              AND column_name IN ('spend_limit_usd', 'spend_limit_period')
            ORDER BY column_name
            """)
        rows = cur.fetchall()
        assert [r[0] for r in rows] == ["spend_limit_period", "spend_limit_usd"]
        assert rows[0][1] == "NO" and "monthly" in rows[0][2]
        assert rows[1][1] == "YES"
        cur.execute("""
            SELECT conname, convalidated FROM pg_constraint
            WHERE conrelid = 'public.api_keys_new'::regclass
              AND conname LIKE 'api_keys_new_spend_limit_%'
            ORDER BY conname
            """)
        assert cur.fetchall() == [
            ("api_keys_new_spend_limit_period_valid", True),
            ("api_keys_new_spend_limit_usd_positive", True),
        ]


def test_sums_only_this_keys_usage(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        key_id = 900_000_001
        _charge(cur, user_id, -1.5, key_id)
        _charge(cur, user_id, -0.25, key_id)
        _charge(cur, user_id, -7.0, 900_000_002)  # another key
        _charge(cur, user_id, -3.0)  # no key stamped
        _charge(cur, user_id, 2.0, key_id, ttype="refund")  # not netted off
        _charge(cur, user_id, 5.0, key_id, ttype="purchase")
        _charge(cur, user_id, -4.0, key_id, age="40 days")  # outside the window
        assert _spend(cur, key_id) == 5.75
        assert _spend(cur, key_id, "now() - interval '1 day'") == 1.75
        assert _spend(cur, 900_000_003) == 0.0


def test_only_service_role_can_execute(db):
    with db.cursor() as cur:
        for role, allowed in (("service_role", True), ("anon", False), ("authenticated", False)):
            cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, FN))
            assert cur.fetchone()[0] is allowed, role


def test_spend_index_exists(db):
    with db.cursor() as cur:
        cur.execute("""
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'credit_transactions'
              AND indexname = 'idx_credit_transactions_api_key_spend'
            """)
        assert cur.fetchone() is not None
