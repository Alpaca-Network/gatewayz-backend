"""Key abuse guard migration 20261202120000 against the real migrated schema (CI-only)."""

from __future__ import annotations

import json
import secrets

import pytest

ACTIVITY_SIG = "public.abuse_guard_key_activity(bigint, bigint, bigint, timestamptz)"
PLACE_SIG = (
    "public.abuse_guard_place_block(bigint, bigint, text, jsonb, integer, integer, integer,"
    " timestamptz)"
)


def _key_id() -> int:
    """A key id no other row uses (the tables under test carry no FK to keys)."""
    return 9_000_000_000 + secrets.randbelow(1_000_000_000)


@pytest.fixture
def cur(db):
    with db.cursor() as cursor:
        # Request rows here reference keys, users and models that do not exist.
        cursor.execute("SET LOCAL session_replication_role = replica")
        yield cursor


def _requests(cur, key_id, count, *, status="completed", age="5 minutes", tokens=0, model_id=None):
    cur.execute(
        """
        INSERT INTO public.chat_completion_requests
            (api_key_id, user_id, model_id, status, input_tokens, output_tokens, created_at)
        SELECT %s::bigint, 4242, %s::integer, %s::text, %s::bigint, 0, now() - %s::interval
        FROM generate_series(1, %s::integer)
        """,
        (key_id, model_id, status, tokens, age, count),
    )


def _activity(cur, key_id, failed=600, tokens=5_000_000, requests=3000):
    cur.execute(
        "SELECT * FROM public.abuse_guard_key_activity(%s::bigint, %s::bigint, %s::bigint)"
        " WHERE api_key_id = %s::bigint",
        (failed, tokens, requests, key_id),
    )
    cols = [d.name for d in cur.description]
    row = cur.fetchone()
    return dict(zip(cols, row, strict=True)) if row else None


def _place(cur, key_id, *, minutes=60, observed="now()", rule="flood"):
    cur.execute(
        "SELECT public.abuse_guard_place_block(%s::bigint, 4242::bigint, %s::text, %s::jsonb,"
        f" %s::integer, 1440, 1440, {observed})",
        (key_id, rule, json.dumps({"failed_60m": 700}), minutes),
    )
    return cur.fetchone()[0]


def test_flood_key_is_returned_with_its_numbers(cur):
    key_id = _key_id()
    _requests(cur, key_id, 600, status="failed", age="30 minutes", tokens=50)
    _requests(cur, key_id, 40, status="completed", age="5 minutes", tokens=100)
    row = _activity(cur, key_id)
    assert row["requests_60m"] == 640 and row["failed_60m"] == 600
    assert row["requests_15m"] == 40 and row["failed_15m"] == 0
    # Tokens count served requests only: a refused request used none.
    assert row["tokens_60m"] == 4000 and row["tokens_15m"] == 4000
    assert row["user_id"] == 4242
    assert row["first_request_at"] < row["last_request_at"]
    assert row["observed_at"] is not None


def test_key_below_every_threshold_is_not_returned(cur):
    key_id = _key_id()
    _requests(cur, key_id, 599, status="failed", age="30 minutes")
    assert _activity(cur, key_id) is None


def test_token_and_request_bursts_use_the_15_minute_window(cur):
    key_id = _key_id()
    _requests(cur, key_id, 5, age="5 minutes", tokens=1_000_000)
    assert _activity(cur, key_id)["tokens_15m"] == 5_000_000
    older = _key_id()
    _requests(cur, older, 5, age="20 minutes", tokens=1_000_000)
    assert _activity(cur, older) is None
    busy = _key_id()
    _requests(cur, busy, 3000, age="2 minutes")
    assert _activity(cur, busy)["requests_15m"] == 3000


def test_rows_older_than_an_hour_and_anonymous_rows_are_ignored(cur):
    key_id = _key_id()
    _requests(cur, key_id, 700, status="failed", age="2 hours")
    assert _activity(cur, key_id) is None
    cur.execute("SELECT count(*) FROM public.abuse_guard_key_activity(0, 0, 0)")
    before = cur.fetchone()[0]
    _requests(cur, None, 50, status="failed")
    cur.execute(
        "SELECT count(*), count(*) FILTER (WHERE api_key_id IS NULL)"
        " FROM public.abuse_guard_key_activity(0, 0, 0)"
    )
    after, null_keys = cur.fetchone()
    assert after == before and null_keys == 0


def test_top_models_are_the_three_most_used(cur):
    key_id = _key_id()
    for model_id, count in ((910001, 300), (910002, 200), (910003, 150), (910004, 10)):
        _requests(cur, key_id, count, status="failed", model_id=model_id)
    row = _activity(cur, key_id)
    assert row["distinct_models_60m"] == 4
    assert [m["requests"] for m in row["top_models"]] == [300, 200, 150]
    assert row["top_models"][0]["model"] == "910001"  # no models row: the id is shown


def test_requests_before_a_block_do_not_trip_again(cur):
    key_id = _key_id()
    _requests(cur, key_id, 700, status="failed", age="10 minutes")
    assert _activity(cur, key_id)["failed_60m"] == 700
    block = _place(cur, key_id)
    assert block["placed"] is True and block["escalated"] is False
    # The same traffic is now behind the block: nothing left to report.
    assert _activity(cur, key_id, failed=1) is None


def test_block_row_has_the_reason_and_expiry(cur):
    key_id = _key_id()
    block = _place(cur, key_id, minutes=60)
    cur.execute(
        "SELECT rule, reason, user_id, lifted_at,"
        " round(extract(epoch FROM expires_at - blocked_at)) FROM public.api_key_blocks"
        " WHERE id = %s",
        (block["block_id"],),
    )
    rule, reason, user_id, lifted_at, seconds = cur.fetchone()
    assert rule == "flood" and user_id == 4242 and lifted_at is None
    assert seconds == 3600
    assert reason["failed_60m"] == 700 and reason["escalated"] is False


def test_second_replica_with_the_same_evidence_does_not_escalate(cur):
    key_id = _key_id()
    first = _place(cur, key_id, observed="now() - interval '10 seconds'")
    again = _place(cur, key_id, observed="now() - interval '10 seconds'")
    assert first["placed"] is True
    assert again["placed"] is False and again["block_id"] == first["block_id"]
    assert again["escalated"] is False and again["active"] is True
    cur.execute("SELECT count(*) FROM public.api_key_blocks WHERE api_key_id = %s", (key_id,))
    assert cur.fetchone()[0] == 1


def test_tripping_again_escalates_to_24_hours(cur):
    key_id = _key_id()
    first = _place(cur, key_id)
    # New evidence observed after the first block was placed.
    second = _place(cur, key_id, observed="clock_timestamp()")
    assert second["placed"] is True and second["escalated"] is True
    cur.execute(
        "SELECT round(extract(epoch FROM expires_at - blocked_at)), reason"
        " FROM public.api_key_blocks WHERE id = %s",
        (second["block_id"],),
    )
    seconds, reason = cur.fetchone()
    assert seconds == 24 * 3600
    assert reason["escalated"] is True and reason["previous_block_id"] == first["block_id"]


def test_expired_block_within_24_hours_escalates_and_older_does_not(cur):
    recent, old = _key_id(), _key_id()
    for key_id, age in ((recent, "3 hours"), (old, "30 hours")):
        cur.execute(
            "INSERT INTO public.api_key_blocks (api_key_id, rule, blocked_at, expires_at)"
            " VALUES (%s, 'flood', now() - %s::interval,"
            " now() - %s::interval + interval '1 hour')",
            (key_id, age, age),
        )
    assert _place(cur, recent)["escalated"] is True
    assert _place(cur, old)["escalated"] is False


def test_manual_block_is_always_placed_and_never_escalated(cur):
    key_id = _key_id()
    _place(cur, key_id)
    manual = _place(cur, key_id, minutes=15, observed="NULL", rule="manual")
    assert manual["placed"] is True and manual["escalated"] is False
    cur.execute(
        "SELECT round(extract(epoch FROM expires_at - blocked_at)) FROM public.api_key_blocks"
        " WHERE id = %s",
        (manual["block_id"],),
    )
    assert cur.fetchone()[0] == 15 * 60


def test_requests_after_a_lift_count_from_the_lift(cur):
    key_id = _key_id()
    _requests(cur, key_id, 700, status="failed", age="20 minutes")
    cur.execute(
        "INSERT INTO public.api_key_blocks"
        " (api_key_id, rule, blocked_at, expires_at, lifted_at, lifted_by)"
        " VALUES (%s, 'flood', now() - interval '15 minutes', now() + interval '45 minutes',"
        " now() - interval '10 minutes', 'admin:test')",
        (key_id,),
    )
    _requests(cur, key_id, 30, status="failed", age="5 minutes")
    assert _activity(cur, key_id, failed=1)["failed_60m"] == 30


def test_block_constraints(cur):
    key_id = _key_id()
    psycopg = pytest.importorskip("psycopg")
    for statement in (
        "INSERT INTO public.api_key_blocks (api_key_id, rule, blocked_at, expires_at)"
        " VALUES (%s, 'flood', now(), now() - interval '1 minute')",
        "INSERT INTO public.api_key_blocks (api_key_id, rule, expires_at)"
        " VALUES (%s, 'Not A Rule', now() + interval '1 hour')",
    ):
        cur.execute("SAVEPOINT s")
        with pytest.raises(psycopg.errors.CheckViolation):
            cur.execute(statement, (key_id,))
        cur.execute("ROLLBACK TO SAVEPOINT s")


def test_service_role_only(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT c.relrowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = 'public' AND c.relname = 'api_key_blocks'"
        )
        assert cur.fetchone()[0] is True
        cur.execute("SELECT count(*) FROM pg_policies WHERE tablename = 'api_key_blocks'")
        assert cur.fetchone()[0] == 0  # RLS on, no policy: only roles that bypass RLS
        for role in ("anon", "authenticated"):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                cur.execute(
                    "SELECT has_table_privilege(%s, 'public.api_key_blocks', %s)",
                    (role, privilege),
                )
                assert cur.fetchone()[0] is False, (role, privilege)
            for fn in (ACTIVITY_SIG, PLACE_SIG):
                cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn))
                assert cur.fetchone()[0] is False, (role, fn)
        cur.execute("SELECT has_table_privilege('service_role', 'public.api_key_blocks', 'SELECT')")
        assert cur.fetchone()[0] is True
        for fn in (ACTIVITY_SIG, PLACE_SIG):
            cur.execute("SELECT has_function_privilege('service_role', %s, 'EXECUTE')", (fn,))
            assert cur.fetchone()[0] is True


def test_functions_pin_search_path_and_run_as_definer(db):
    with db.cursor() as cur:
        cur.execute("""
            SELECT p.proname, p.prosecdef, p.proconfig FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
              AND p.proname IN ('abuse_guard_key_activity', 'abuse_guard_place_block')
            """)
        rows = cur.fetchall()
    assert len(rows) == 2
    for _name, security_definer, config in rows:
        assert security_definer is True
        assert any(c.startswith("search_path=") for c in config or [])
