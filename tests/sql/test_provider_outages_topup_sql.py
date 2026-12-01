"""Migration 20261201140000 against the real migrated schema (CI-only).

- clear_provider_budget_events marks a provider's rows cleared and re-arms its alert;
- record_provider_budget_event starts a new incident after a clear;
- claim_provider_topup_request enforces 1/provider/window and N/day per user.
"""

from __future__ import annotations

import secrets

from tests.sql.test_job_usage_v2_sql import _insert_user

RECORD = "SELECT public.record_provider_budget_event(%s, %s, %s, %s, %s)"
CLAIM = "SELECT * FROM public.claim_provider_topup_request(%s, %s, %s, %s, %s, %s)"


def _row(cur, provider, reason):
    cur.execute(
        "SELECT occurrences, cleared_at, first_seen_at FROM public.provider_budget_events"
        " WHERE provider = %s AND reason = %s",
        (provider, reason),
    )
    return cur.fetchone()


def test_clear_marks_rows_and_rearms_the_alert(db):
    provider = f"sqltest-{secrets.token_hex(4)}"
    with db.cursor() as cur:
        cur.execute(RECORD, (provider, "credit_balance_low", "m", 3, 24))
        cur.execute(RECORD, (provider, "payment_required", "m", 1, 24))
        cur.execute(
            "SELECT public.spend_guard_claim_alert('provider_out_of_credit', %s, 3600, null)",
            (provider,),
        )
        assert cur.fetchone()[0] is True

        cur.execute("SELECT public.clear_provider_budget_events(%s)", (provider,))
        assert cur.fetchone()[0] == 2
        assert _row(cur, provider, "credit_balance_low")[1] is not None

        # Clearing again touches nothing.
        cur.execute("SELECT public.clear_provider_budget_events(%s)", (provider,))
        assert cur.fetchone()[0] == 0

        # The alert dedupe row is gone, so the next outage alerts at once.
        cur.execute(
            "SELECT public.spend_guard_claim_alert('provider_out_of_credit', %s, 3600, null)",
            (provider,),
        )
        assert cur.fetchone()[0] is True


def test_a_failure_after_clear_starts_a_new_incident(db):
    provider = f"sqltest-{secrets.token_hex(4)}"
    with db.cursor() as cur:
        cur.execute(RECORD, (provider, "credit_balance_low", "m", 5, 24))
        cur.execute(RECORD, (provider, "credit_balance_low", "m", 2, 24))
        assert _row(cur, provider, "credit_balance_low")[0] == 7

        cur.execute("SELECT public.clear_provider_budget_events(%s)", (provider,))
        cur.execute(RECORD, (provider, "credit_balance_low", "m", 1, 24))
        occurrences, cleared_at, _first = _row(cur, provider, "credit_balance_low")
        assert occurrences == 1
        assert cleared_at is None


def test_topup_claim_limits(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        cur.execute(CLAIM, (user_id, "anthropic", "claude", True, 3600, 3))
        status, request_id = cur.fetchone()
        assert status == "ok" and request_id is not None

        cur.execute(CLAIM, (user_id, "anthropic", "claude", True, 3600, 3))
        assert cur.fetchone() == ("provider_limit", None)

        cur.execute(CLAIM, (user_id, "openai", None, False, 3600, 3))
        assert cur.fetchone()[0] == "ok"
        cur.execute(CLAIM, (user_id, "xai", None, False, 3600, 3))
        assert cur.fetchone()[0] == "ok"
        cur.execute(CLAIM, (user_id, "groq", None, False, 3600, 3))
        assert cur.fetchone() == ("daily_limit", None)

        # The per-provider window is a window: an old ping no longer blocks.
        cur.execute(
            "UPDATE public.provider_topup_requests SET created_at = now() - interval '2 hours'"
            " WHERE user_id = %s AND provider = 'anthropic'",
            (user_id,),
        )
        cur.execute(CLAIM, (user_id, "anthropic", None, False, 3600, 10))
        assert cur.fetchone()[0] == "ok"

        # Another user is not limited by this one.
        other = _insert_user(cur)
        cur.execute(CLAIM, (other, "anthropic", None, False, 3600, 3))
        assert cur.fetchone()[0] == "ok"


def test_tables_and_functions_are_service_role_only(db):
    with db.cursor() as cur:
        for role in ("anon", "authenticated"):
            cur.execute(
                "SELECT has_table_privilege(%s, 'public.provider_topup_requests', 'SELECT')",
                (role,),
            )
            assert cur.fetchone()[0] is False
            for fn in (
                "public.claim_provider_topup_request(bigint, text, text, boolean, integer, integer)",
                "public.clear_provider_budget_events(text)",
                "public.record_provider_budget_event(text, text, text, bigint, integer)",
            ):
                cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn))
                assert cur.fetchone()[0] is False, (role, fn)
        cur.execute(
            "SELECT relrowsecurity FROM pg_class"
            " WHERE oid = 'public.provider_topup_requests'::regclass"
        )
        assert cur.fetchone()[0] is True
