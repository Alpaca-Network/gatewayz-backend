"""No plaintext API keys in the database, against the real migrated schema (CI-only).

Migrations:
- 20261201173000: get_user_usage_metrics_by_user_id(bigint) replaces the
  plaintext-keyed get_user_usage_metrics(text).
- 20261201173100: refuses to run if a key would be lost, NULLs the plaintext
  columns, drops search_user_by_api_key, and adds CHECK constraints that keep
  plaintext out for good.

Each test runs in a transaction that is rolled back (the ``db`` fixture), and
the precondition tests re-run the migration file itself inside a savepoint.
"""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest

from tests.sql.test_job_usage_v2_sql import _insert_user

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "20261201173100_null_plaintext_api_keys.sql"
)
METRICS_FN = "public.get_user_usage_metrics_by_user_id(bigint)"
FAKE_KEY = "gw_live_sqltest_" + "x" * 30

GUARDS = {
    "api_keys_new": "api_keys_new_api_key_must_be_null",
    "users": "users_api_key_must_be_null",
    "rate_limit_usage": "rate_limit_usage_api_key_no_plaintext",
    "rate_limit_alerts": "rate_limit_alerts_api_key_no_plaintext",
}


def _errors():
    return pytest.importorskip("psycopg").errors


def _insert_key(cur, user_id, *, key_hash="auto", encrypted_key="ciphertext", api_key=None):
    if key_hash == "auto":
        key_hash = "sqltest-" + secrets.token_hex(16)
    cur.execute(
        """
        INSERT INTO public.api_keys_new
            (user_id, api_key, key_hash, encrypted_key, last4, key_name)
        VALUES (%s, %s, %s, %s, 'abcd', %s)
        RETURNING id
        """,
        (user_id, api_key, key_hash, encrypted_key, "sqltest-" + secrets.token_hex(4)),
    )
    return cur.fetchone()[0]


def _run_migration(cur):
    # No parameters: psycopg sends the file as one multi-statement query.
    cur.execute(MIGRATION.read_text())


def _make_existing_keys_pass(cur):
    """supabase/seed.sql keys have a placeholder hash but no ciphertext; give
    them one (rolled back) so only the row a test plants trips a precondition."""
    cur.execute(
        "UPDATE public.api_keys_new SET encrypted_key = 'seed-ciphertext' "
        "WHERE encrypted_key IS NULL"
    )
    cur.execute(
        "UPDATE public.api_keys_new SET key_hash = 'seed-' || id::text WHERE key_hash IS NULL"
    )


def _drop_guard(cur, table):
    cur.execute(f"ALTER TABLE public.{table} DROP CONSTRAINT {GUARDS[table]}")


# --- guards -----------------------------------------------------------------


def test_guards_exist_and_are_validated(db):
    with db.cursor() as cur:
        for table, name in GUARDS.items():
            cur.execute(
                "SELECT convalidated FROM pg_constraint "
                "WHERE conname = %s AND conrelid = %s::regclass",
                (name, f"public.{table}"),
            )
            assert cur.fetchone() == (True,), name


def test_no_plaintext_left_after_migration(db):
    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM public.api_keys_new WHERE api_key IS NOT NULL")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM public.users WHERE api_key IS NOT NULL")
        assert cur.fetchone()[0] == 0
        cur.execute(
            "SELECT count(*) FROM public.rate_limit_usage "
            "WHERE api_key IS NOT NULL AND api_key NOT LIKE 'hash:%'"
        )
        assert cur.fetchone()[0] == 0
        cur.execute("""
            SELECT is_nullable FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'api_keys_new'
              AND column_name = 'api_key'
            """)
        assert cur.fetchone() == ("YES",)


def test_plaintext_key_insert_is_rejected(db):
    errors = _errors()
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        with pytest.raises(errors.CheckViolation), db.transaction():
            _insert_key(cur, user_id, api_key=FAKE_KEY)
        # The way the app writes keys (hash + ciphertext, api_key NULL) works.
        assert _insert_key(cur, user_id) > 0


def test_plaintext_update_is_rejected(db):
    errors = _errors()
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        key_id = _insert_key(cur, user_id)
        with pytest.raises(errors.CheckViolation), db.transaction():
            cur.execute(
                "UPDATE public.api_keys_new SET api_key = %s WHERE id = %s", (FAKE_KEY, key_id)
            )
        with pytest.raises(errors.CheckViolation), db.transaction():
            cur.execute("UPDATE public.users SET api_key = %s WHERE id = %s", (FAKE_KEY, user_id))
        # Writing NULL stays allowed (older app builds do it).
        cur.execute("UPDATE public.users SET api_key = NULL WHERE id = %s", (user_id,))


def test_rate_limit_tables_accept_only_hash_placeholders(db):
    errors = _errors()
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        insert_usage = (
            "INSERT INTO public.rate_limit_usage (user_id, api_key, window_type, window_start) "
            "VALUES (%s, %s, 'minute', now())"
        )
        with pytest.raises(errors.CheckViolation), db.transaction():
            cur.execute(insert_usage, (user_id, FAKE_KEY))
        cur.execute(insert_usage, (user_id, "hash:0123456789ab"))

        insert_alert = (
            "INSERT INTO public.rate_limit_alerts (api_key, alert_type) VALUES (%s, 'sqltest')"
        )
        with pytest.raises(errors.CheckViolation), db.transaction():
            cur.execute(insert_alert, (FAKE_KEY,))
        cur.execute(insert_alert, ("hash:0123456789ab",))
        cur.execute(insert_alert, ("redacted",))


def test_plaintext_lookup_functions_are_gone(db):
    with db.cursor() as cur:
        cur.execute("""
            SELECT p.proname FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
              AND p.proname IN ('search_user_by_api_key', 'get_user_usage_metrics')
            """)
        assert cur.fetchall() == []


# --- preconditions (re-running the migration file) ----------------------------


def test_refuses_when_a_key_lacks_its_hash(db):
    errors = _errors()
    with db.cursor() as cur:
        _make_existing_keys_pass(cur)
        user_id = _insert_user(cur)
        _insert_key(cur, user_id, key_hash=None)
        with pytest.raises(errors.RaiseException, match="lack key_hash/encrypted_key"):
            with db.transaction():
                _run_migration(cur)


def test_refuses_when_a_key_lacks_its_ciphertext(db):
    errors = _errors()
    with db.cursor() as cur:
        _make_existing_keys_pass(cur)
        user_id = _insert_user(cur)
        _insert_key(cur, user_id, encrypted_key=None)
        with pytest.raises(errors.RaiseException, match="lack key_hash/encrypted_key"):
            with db.transaction():
                _run_migration(cur)


def test_refuses_when_a_legacy_user_key_was_never_migrated(db):
    errors = _errors()
    with db.cursor() as cur:
        _make_existing_keys_pass(cur)
        _drop_guard(cur, "users")
        user_id = _insert_user(cur)
        cur.execute("UPDATE public.users SET api_key = %s WHERE id = %s", (FAKE_KEY, user_id))
        with pytest.raises(errors.RaiseException, match="have no api_keys_new row"):
            with db.transaction():
                _run_migration(cur)


def test_rerun_nulls_plaintext_and_restores_guards(db):
    with db.cursor() as cur:
        _make_existing_keys_pass(cur)
        for table in GUARDS:
            _drop_guard(cur, table)
        user_id = _insert_user(cur)
        key_id = _insert_key(cur, user_id, api_key=FAKE_KEY)
        cur.execute("UPDATE public.users SET api_key = %s WHERE id = %s", (FAKE_KEY, user_id))
        cur.execute(
            "INSERT INTO public.rate_limit_usage (user_id, api_key, window_type, window_start) "
            "VALUES (%s, %s, 'minute', now()), (%s, 'hash:0123456789ab', 'hour', now())",
            (user_id, FAKE_KEY, user_id),
        )
        cur.execute(
            "INSERT INTO public.rate_limit_alerts (api_key, alert_type) "
            "VALUES (%s, 'sqltest') RETURNING id",
            (FAKE_KEY,),
        )
        alert_id = cur.fetchone()[0]

        _run_migration(cur)

        cur.execute("SELECT api_key, key_hash FROM public.api_keys_new WHERE id = %s", (key_id,))
        api_key, key_hash = cur.fetchone()
        assert api_key is None and key_hash  # still usable by hash
        cur.execute("SELECT api_key FROM public.users WHERE id = %s", (user_id,))
        assert cur.fetchone() == (None,)
        cur.execute(
            "SELECT api_key FROM public.rate_limit_usage WHERE user_id = %s ORDER BY window_type",
            (user_id,),
        )
        assert cur.fetchall() == [("hash:0123456789ab",), (None,)]
        cur.execute("SELECT api_key FROM public.rate_limit_alerts WHERE id = %s", (alert_id,))
        assert cur.fetchone() == ("redacted",)
        for table, name in GUARDS.items():
            cur.execute(
                "SELECT 1 FROM pg_constraint WHERE conname = %s AND conrelid = %s::regclass",
                (name, f"public.{table}"),
            )
            assert cur.fetchone() is not None, name


# --- usage metrics by user id -----------------------------------------------

METRIC_COLUMNS = [
    "total_requests",
    "total_tokens",
    "total_cost",
    "requests_today",
    "tokens_today",
    "cost_today",
    "requests_this_month",
    "tokens_this_month",
    "cost_this_month",
    "average_tokens_per_request",
    "most_used_model",
    "last_request_time",
]


def _usage(cur, user_id, model, tokens, cost, age="0 seconds"):
    cur.execute(
        """
        INSERT INTO public.usage_records (user_id, model, tokens_used, cost, "timestamp")
        VALUES (%s, %s, %s, %s, now() - %s::interval)
        """,
        (user_id, model, tokens, cost, age),
    )


def _metrics(cur, user_id):
    cur.execute("SELECT * FROM public.get_user_usage_metrics_by_user_id(%s)", (user_id,))
    rows = cur.fetchall()
    assert len(rows) == 1
    names = [d.name for d in cur.description]
    return dict(zip(names, rows[0], strict=True))


def test_usage_metrics_shape_and_values(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        other_id = _insert_user(cur)
        _usage(cur, user_id, "model-a", 100, 0.5)
        _usage(cur, user_id, "model-a", 300, 1.5)
        _usage(cur, user_id, "model-b", 200, 1.0, age="40 days")
        _usage(cur, other_id, "model-c", 9999, 99.0)

        m = _metrics(cur, user_id)

    assert list(m) == METRIC_COLUMNS
    assert m["total_requests"] == 3
    assert m["total_tokens"] == 600
    assert float(m["total_cost"]) == 3.0
    assert m["requests_today"] == 2
    assert m["tokens_today"] == 400
    assert float(m["cost_today"]) == 2.0
    assert m["requests_this_month"] == 2
    assert m["tokens_this_month"] == 400
    assert float(m["cost_this_month"]) == 2.0
    assert float(m["average_tokens_per_request"]) == 200.0
    assert m["most_used_model"] == "model-a"
    assert m["last_request_time"] is not None


def test_usage_metrics_for_a_user_without_usage(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        m = _metrics(cur, user_id)
    assert list(m) == METRIC_COLUMNS
    assert m["total_requests"] == 0 and m["requests_today"] == 0
    assert float(m["total_cost"]) == 0.0
    assert float(m["average_tokens_per_request"]) == 0.0
    assert m["most_used_model"] is None
    assert m["last_request_time"] is None


def test_usage_metrics_only_service_role_can_execute(db):
    with db.cursor() as cur:
        for role, allowed in (("service_role", True), ("anon", False), ("authenticated", False)):
            cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, METRICS_FN))
            assert cur.fetchone()[0] is allowed, role
