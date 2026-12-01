"""Spend guard migration 20261201120000 against the real migrated schema (CI-only)."""

from __future__ import annotations

import json
import secrets
import uuid

from tests.sql.test_job_usage_v2_sql import _insert_user


def _insert_generic(cur, table: str, overrides: dict) -> int:
    """A row with every NOT NULL, no-default column filled, plus ``overrides``."""
    cur.execute(
        """
        SELECT column_name, data_type FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
          AND is_nullable = 'NO' AND column_default IS NULL
          AND is_identity = 'NO' AND is_generated = 'NEVER'
        """,
        (table,),
    )
    values = {}
    for name, dtype in cur.fetchall():
        if name in overrides:
            continue
        if "int" in dtype or dtype in ("numeric", "double precision", "real"):
            values[name] = 0
        elif dtype == "boolean":
            values[name] = False
        elif "timestamp" in dtype or dtype == "date":
            values[name] = "2026-01-01"
        elif dtype in ("jsonb", "json"):
            values[name] = "{}"
        elif dtype == "uuid":
            values[name] = str(uuid.uuid4())
        else:
            values[name] = f"sqltest-{secrets.token_hex(4)}"
    values.update(overrides)
    cols = ", ".join(f'"{c}"' for c in values)
    marks = ", ".join(["%s"] * len(values))
    cur.execute(
        f"INSERT INTO public.{table} ({cols}) VALUES ({marks}) RETURNING id",
        list(values.values()),
    )
    return cur.fetchone()[0]


def _ledger(
    cur,
    user_id,
    amount,
    ttype="api_usage",
    age="1 hour",
    request_id=None,
    meta=None,
    description="test",
):
    cur.execute(
        """
        INSERT INTO public.credit_transactions
            (user_id, amount, transaction_type, description, metadata,
             balance_before, balance_after, created_at, request_id)
        VALUES (%s, %s, %s, %s, %s::jsonb, 100, 100, now() - %s::interval, %s)
        """,
        (user_id, amount, ttype, description, json.dumps(meta or {}), age, request_id),
    )


def _request(cur, user_id, model_id, cost, request_id, age="1 hour", status="completed"):
    cur.execute(
        """
        INSERT INTO public.chat_completion_requests
            (request_id, model_id, user_id, status, input_tokens, output_tokens,
             cost_usd, created_at)
        VALUES (%s, %s, %s, %s, 10, 10, %s, now() - %s::interval)
        """,
        (request_id, model_id, user_id, status, cost, age),
    )


def _provider_and_model(cur):
    slug = f"sqltest-{secrets.token_hex(4)}"
    provider_id = _insert_generic(cur, "providers", {"slug": slug, "name": slug})
    model_id = _insert_generic(cur, "models", {"provider_id": provider_id})
    return slug, model_id


def _usage(cur, user_id):
    cur.execute(
        "SELECT * FROM public.spend_guard_account_usage(now() - interval '24 hours', now())"
        " WHERE user_id = %s",
        (user_id,),
    )
    cols = [d.name for d in cur.description]
    row = cur.fetchone()
    return dict(zip(cols, row, strict=True)) if row else None


CLAIM = "SELECT public.spend_guard_claim_alert(%s::text, %s::text, %s::integer, %s::numeric)"


def test_claim_alert_dedupes_within_cooldown(db):
    with db.cursor() as cur:
        args = ("unbacked_usage", f"user:{secrets.token_hex(4)}", 3600, 12.5)
        cur.execute(CLAIM, args)
        assert cur.fetchone()[0] is True
        cur.execute(CLAIM, args)
        assert cur.fetchone()[0] is False
        cur.execute(
            "UPDATE public.spend_guard_alerts SET last_sent_at = now() - interval '2 hours'"
            " WHERE kind = %s AND subject = %s",
            args[:2],
        )
        cur.execute(CLAIM, args)
        assert cur.fetchone()[0] is True
        cur.execute(
            "SELECT sent_count FROM public.spend_guard_alerts WHERE kind = %s AND subject = %s",
            args[:2],
        )
        assert cur.fetchone()[0] == 2


def test_provider_recorded_cost_groups_by_served_provider(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        slug, model_id = _provider_and_model(cur)
        _request(cur, user_id, model_id, 1.25, str(uuid.uuid4()))
        _request(cur, user_id, model_id, 2.5, str(uuid.uuid4()))
        _request(cur, user_id, model_id, 9.0, str(uuid.uuid4()), age="3 days")
        cur.execute(
            "SELECT recorded_usd, requests FROM public.spend_guard_provider_recorded_cost("
            "now() - interval '24 hours', now()) WHERE provider_slug = %s",
            (slug,),
        )
        recorded, requests = cur.fetchone()
        assert float(recorded) == 3.75 and requests == 2


def test_account_usage_unbacked_inputs(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        _, model_id = _provider_and_model(cur)
        charged_ref = str(uuid.uuid4())
        _request(cur, user_id, model_id, 4.0, charged_ref)
        _ledger(cur, user_id, -4.0, request_id=charged_ref)
        _request(cur, user_id, model_id, 3.0, str(uuid.uuid4()))  # served, never charged
        _ledger(
            cur,
            user_id,
            -1.0,
            meta={"balance_drained": True, "unbilled_usd": "0.75"},
        )
        _ledger(cur, user_id, -6.0, age="10 days")  # usage before the window
        # Allowance grants carry no Stripe invoice id: not paid money (20261201130000).
        _ledger(cur, user_id, 20.0, ttype="subscription_renewal", age="20 days")
        _ledger(cur, user_id, 50.0, ttype="admin_credit", age="20 days")  # not paid money
        _insert_generic(
            cur,
            "payments",
            {
                "user_id": user_id,
                "amount_usd": 10,
                "amount_cents": 1000,
                "status": "completed",
            },
        )
        _insert_generic(
            cur,
            "payments",
            {"user_id": user_id, "amount_usd": 99, "amount_cents": 9900, "status": "failed"},
        )
        row = _usage(cur, user_id)
        assert float(row["charged_usd"]) == 5.0
        assert float(row["uncharged_served_usd"]) == 3.0
        assert row["uncharged_served_count"] == 1
        assert float(row["shortfall_usd"]) == 0.75
        assert row["shortfall_count"] == 1
        assert float(row["usage_before_usd"]) == 6.0
        assert float(row["paid_usd"]) == 10.0


def test_allowance_grants_and_test_rows_are_not_paid_money(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        _ledger(cur, user_id, -40.0)  # usage in the window
        # Monthly allowance resets as the renewal path writes them: no invoice id.
        for _ in range(3):
            _ledger(
                cur,
                user_id,
                15.0,
                ttype="subscription_renewal",
                age="30 days",
                meta={"tier": "pro", "new_allowance": 15.0},
                description="Monthly allowance reset - PRO tier ($15.0)",
            )
        _ledger(
            cur,
            user_id,
            15.0,
            ttype="subscription_upgrade",
            age="30 days",
            meta={"from_tier": "basic", "to_tier": "pro", "subscription_id": "sub_fake"},
        )
        # Ledger rows written by automated tests.
        for ttype in ("purchase", "bonus", "trial", "admin_credit", "refund", "transfer"):
            _ledger(cur, user_id, 100.0, ttype=ttype, age="40 days", description="Test purchase")
        _insert_generic(
            cur,
            "payments",
            {
                "user_id": user_id,
                "amount_usd": 500,
                "amount_cents": 50000,
                "status": "completed",
                "metadata": json.dumps({"description": "Test purchase"}),
            },
        )
        row = _usage(cur, user_id)
        assert float(row["paid_usd"]) == 0.0
        assert float(row["charged_usd"]) == 40.0


def test_account_without_usage_is_not_returned(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        _ledger(cur, user_id, -3.0, age="3 days")
        assert _usage(cur, user_id) is None


def test_service_role_only(db):
    functions = (
        "public.spend_guard_claim_alert(text, text, integer, numeric)",
        "public.spend_guard_provider_recorded_cost(timestamp with time zone, "
        "timestamp with time zone)",
        "public.spend_guard_account_usage(timestamp with time zone, timestamp with time zone)",
        "public.spend_guard_engage_provider_stop(text, text, numeric, jsonb)",
        "public.spend_guard_clear_provider_stop(text, text, integer)",
    )
    with db.cursor() as cur:
        for fn in functions:
            for role, allowed in (
                ("service_role", True),
                ("anon", False),
                ("authenticated", False),
            ):
                cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn))
                assert cur.fetchone()[0] is allowed, (fn, role)
        for table in ("spend_guard_alerts", "spend_guard_state", "spend_guard_provider_stops"):
            cur.execute(
                "SELECT relrowsecurity FROM pg_class WHERE oid = %s::regclass",
                (f"public.{table}",),
            )
            assert cur.fetchone()[0] is True
            for role in ("anon", "authenticated"):
                cur.execute(
                    "SELECT has_table_privilege(%s, %s, 'SELECT')", (role, f"public.{table}")
                )
                assert cur.fetchone()[0] is False, (table, role)


ENGAGE = (
    "SELECT public.spend_guard_engage_provider_stop("
    "%s::text, 'provider_gap'::text, 12.5::numeric, '{}'::jsonb)"
)
CLEAR_STOP = (
    "SELECT public.spend_guard_clear_provider_stop(%s::text, 'admin:test'::text, %s::integer)"
)


def test_provider_stop_engages_once_and_clears_with_rearm_hold(db):
    provider = f"sqltest-{secrets.token_hex(4)}"
    with db.cursor() as cur:
        cur.execute(ENGAGE, (provider,))
        assert cur.fetchone()[0] == "engaged"
        cur.execute(ENGAGE, (provider,))
        assert cur.fetchone()[0] == "already_active"

        cur.execute(CLEAR_STOP, (provider, 3600))
        assert cur.fetchone()[0] is True
        cur.execute(CLEAR_STOP, (provider, 3600))
        assert cur.fetchone()[0] is False  # nothing active to clear
        cur.execute(ENGAGE, (provider,))
        assert cur.fetchone()[0] == "rearm_hold"

        cur.execute(
            "UPDATE public.spend_guard_provider_stops SET rearm_at = now() - interval '1 second'"
            " WHERE provider = %s",
            (provider,),
        )
        cur.execute(ENGAGE, (provider,))
        assert cur.fetchone()[0] == "engaged"
        cur.execute(
            "SELECT active, engage_count, cleared_at FROM public.spend_guard_provider_stops"
            " WHERE provider = %s",
            (provider,),
        )
        assert cur.fetchone() == (True, 2, None)
