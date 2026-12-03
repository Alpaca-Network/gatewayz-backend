"""Sign-up guard migration 20261202150000 against the real migrated schema (CI-only)."""

from __future__ import annotations

import json
import secrets

import pytest

SUMMARY_SIG = "public.signup_guard_summary(timestamptz, integer)"
RETRO_SIG = "public.signup_guard_retro(text[], text[], text[], integer, integer)"
TABLES = ("signup_decisions", "signup_blocked_domains")


def _user_id() -> int:
    """A user id no other row uses (signup_decisions carries no FK to users)."""
    return 9_000_000_000 + secrets.randbelow(1_000_000_000)


@pytest.fixture
def cur(db):
    with db.cursor() as cursor:
        yield cursor


def _decision(cur, *, decision="gated", reason="no_verified_identity", ip_hash=None, domain=None):
    user_id = _user_id()
    cur.execute(
        "INSERT INTO public.signup_decisions (user_id, decision, reason, ip_hash, email_domain,"
        " details) VALUES (%s, %s, %s, %s, %s, %s::jsonb) RETURNING id",
        (user_id, decision, reason, ip_hash, domain, json.dumps({"reasons": [reason]})),
    )
    return user_id


def _summary(cur, since="now() - interval '1 hour'", top=10):
    cur.execute(f"SELECT public.signup_guard_summary({since}, %s::integer)", (top,))
    return cur.fetchone()[0]


def _insert_user(cur, email, *, created="2026-03-01 10:00+00", purchased=0) -> int:
    """A users row with every NOT NULL, no-default column filled generically."""
    cur.execute("""
        SELECT column_name, data_type FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'users'
          AND is_nullable = 'NO' AND column_default IS NULL
        """)
    cols, vals = [], []
    for name, dtype in cur.fetchall():
        if name in ("email", "created_at", "purchased_credits"):
            continue
        cols.append(f'"{name}"')
        if "int" in dtype or dtype in ("numeric", "double precision", "real"):
            vals.append(0)
        elif dtype == "boolean":
            vals.append(False)
        elif "timestamp" in dtype or dtype == "date":
            vals.append("2026-01-01")
        elif dtype == "jsonb" or dtype == "json":
            vals.append("{}")
        elif dtype == "uuid":
            vals.append("00000000-0000-0000-0000-000000000001")
        else:
            vals.append(f"sqltest-{secrets.token_hex(6)}")
    cols += ['"email"', '"created_at"', '"purchased_credits"']
    vals += [email, created, purchased]
    cur.execute(
        f"INSERT INTO public.users ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(vals))})"
        " RETURNING id",
        vals,
    )
    return cur.fetchone()[0]


def _retro(cur, *, blocked=(), major=(), placeholder=("privy.user",), cap=20, top=500):
    cur.execute(
        "SELECT public.signup_guard_retro(%s::text[], %s::text[], %s::text[], %s::integer,"
        " %s::integer)",
        (list(blocked), list(major), list(placeholder), cap, top),
    )
    return cur.fetchone()[0]


def _domain_row(report, domain):
    return next((d for d in report["top_domains"] if d["domain"] == domain), None)


def test_one_decision_per_account(cur):
    user_id = _decision(cur)
    with pytest.raises(Exception, match="signup_decisions_user_id_key"):
        cur.execute(
            "INSERT INTO public.signup_decisions (user_id, decision, reason)"
            " VALUES (%s, 'eligible', 'eligible')",
            (user_id,),
        )


@pytest.mark.parametrize(
    ("decision", "reason"),
    [("blocked", "ip_velocity"), ("gated", "Not A Code"), ("gated", "")],
)
def test_decision_and_reason_are_constrained(cur, decision, reason):
    with pytest.raises(Exception, match="check constraint"):
        cur.execute(
            "INSERT INTO public.signup_decisions (user_id, decision, reason) VALUES (%s, %s, %s)",
            (_user_id(), decision, reason),
        )


@pytest.mark.parametrize("domain", ["Upper.Test", "has space.test", ".leading.test", ""])
def test_blocked_domain_must_be_a_lowercase_domain(cur, domain):
    with pytest.raises(Exception, match="check constraint"):
        cur.execute("INSERT INTO public.signup_blocked_domains (domain) VALUES (%s)", (domain,))


def test_blocked_domain_row_defaults(cur):
    domain = f"sqltest-{secrets.token_hex(4)}.test"
    cur.execute(
        "INSERT INTO public.signup_blocked_domains (domain, reason) VALUES (%s, 'wave')"
        " RETURNING created_at, created_by",
        (domain,),
    )
    created_at, created_by = cur.fetchone()
    assert created_at is not None and created_by is None
    with pytest.raises(Exception, match="signup_blocked_domains_pkey"):
        cur.execute("INSERT INTO public.signup_blocked_domains (domain) VALUES (%s)", (domain,))


def test_summary_counts_by_reason_domain_and_address_hash(cur):
    before = _summary(cur)
    domain = f"sqltest-{secrets.token_hex(4)}.test"
    ip_hash = secrets.token_hex(16)
    for _ in range(3):
        _decision(cur, ip_hash=ip_hash, domain=domain)
    _decision(cur, reason="ip_velocity", ip_hash=ip_hash, domain=domain)
    _decision(cur, decision="eligible", reason="eligible", ip_hash=ip_hash, domain=domain)
    # Outside the window: not counted.
    cur.execute(
        "INSERT INTO public.signup_decisions (user_id, decision, reason, email_domain, created_at)"
        " VALUES (%s, 'gated', 'ip_velocity', %s, now() - interval '2 hours')",
        (_user_id(), domain),
    )
    after = _summary(cur, top=100)
    assert after["total"] - before["total"] == 5
    assert after["gated"] - before["gated"] == 4
    reasons = after["by_reason"]
    earlier = before["by_reason"]
    assert reasons["no_verified_identity"] - earlier.get("no_verified_identity", 0) == 3
    assert reasons["ip_velocity"] - earlier.get("ip_velocity", 0) == 1
    assert "eligible" not in reasons
    row = next(d for d in after["top_domains"] if d["domain"] == domain)
    assert row == {"domain": domain, "signups": 5, "gated": 4}
    hashed = next(d for d in after["top_ip_hashes"] if d["ip_hash"] == ip_hash)
    assert hashed == {"ip_hash": ip_hash, "signups": 5, "gated": 4}


def test_summary_top_is_bounded_and_empty_window_is_zeroes(cur):
    for _ in range(3):
        _decision(cur, domain=f"sqltest-{secrets.token_hex(4)}.test", ip_hash=secrets.token_hex(8))
    limited = _summary(cur, top=2)
    assert len(limited["top_domains"]) == 2 and len(limited["top_ip_hashes"]) == 2
    empty = _summary(cur, since="now() + interval '1 day'")
    assert empty["total"] == 0 and empty["gated"] == 0
    assert empty["by_reason"] == {} and empty["top_domains"] == [] and empty["top_ip_hashes"] == []


def test_retro_counts_each_rule_and_changes_nothing(cur):
    tag = secrets.token_hex(4)
    blocked = f"blocked-{tag}.test"
    busy = f"busy-{tag}.test"
    major = f"major-{tag}.test"
    placeholder = f"placeholder-{tag}.test"
    before = _retro(cur, blocked=[blocked], major=[major], placeholder=[placeholder], cap=2)

    _insert_user(cur, f"a-{tag}@{placeholder}")
    _insert_user(cur, f"b-{tag}@{placeholder}")
    _insert_user(cur, f"a-{tag}@{blocked}")
    _insert_user(cur, f"b-{tag}@mx.{blocked}", purchased=5)  # subdomain, funded
    _insert_user(cur, f"a-{tag}@not{blocked}")  # only ends with the blocked name
    for i in range(5):  # same UTC day: the 3rd, 4th and 5th are past a cap of 2
        _insert_user(cur, f"u{i}-{tag}@{busy}", created=f"2026-03-01 10:0{i}+00")
    _insert_user(cur, f"late-{tag}@{busy}", created="2026-03-02 10:00+00")  # another day
    for i in range(5):  # major providers are exempt from the cap
        _insert_user(cur, f"u{i}-{tag}@{major}", created=f"2026-03-01 11:0{i}+00")

    cur.execute("SELECT count(*), sum(purchased_credits) FROM public.users")
    users_before = cur.fetchone()
    after = _retro(cur, blocked=[blocked], major=[major], placeholder=[placeholder], cap=2)
    cur.execute("SELECT count(*), sum(purchased_credits) FROM public.users")
    assert cur.fetchone() == users_before  # read-only

    def delta(rule, key="accounts"):
        return after["rules"][rule][key] - before["rules"][rule][key]

    assert after["total_accounts"] - before["total_accounts"] == 16
    assert delta("placeholder_email") == 2
    assert delta("blocked_domain") == 2 and delta("blocked_domain", "funded") == 1
    assert delta("domain_velocity") == 3
    assert delta("any_rule") == 7 and delta("any_rule", "funded") == 1

    assert _domain_row(after, busy) == {
        "domain": busy,
        "accounts": 3,
        "funded": 0,
        "placeholder_email": 0,
        "blocked_domain": 0,
        "domain_velocity": 3,
    }
    assert _domain_row(after, f"mx.{blocked}")["blocked_domain"] == 1
    assert _domain_row(after, placeholder)["placeholder_email"] == 2
    assert _domain_row(after, major) is None and _domain_row(after, f"not{blocked}") is None


def test_retro_accepts_empty_lists_and_bounds_the_listing(cur):
    tag = secrets.token_hex(4)
    for i in range(3):
        _insert_user(cur, f"a-{tag}@p{i}-{tag}.test")
    report = _retro(
        cur, placeholder=[f"p{i}-{tag}.test" for i in range(3)], blocked=[], major=[], top=2
    )
    assert len(report["top_domains"]) == 2
    assert report["rules"]["placeholder_email"]["accounts"] >= 3


def test_service_role_only(db):
    with db.cursor() as cur:
        for table in TABLES:
            cur.execute(
                "SELECT c.relrowsecurity FROM pg_class c JOIN pg_namespace n"
                " ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relname = %s",
                (table,),
            )
            assert cur.fetchone()[0] is True
            cur.execute("SELECT count(*) FROM pg_policies WHERE tablename = %s", (table,))
            assert cur.fetchone()[0] == 0  # RLS on, no policy: only roles that bypass RLS
            for role in ("anon", "authenticated"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    cur.execute(
                        "SELECT has_table_privilege(%s, %s, %s)",
                        (role, f"public.{table}", privilege),
                    )
                    assert cur.fetchone()[0] is False, (table, role, privilege)
            cur.execute(
                "SELECT has_table_privilege('service_role', %s, 'SELECT')", (f"public.{table}",)
            )
            assert cur.fetchone()[0] is True
        for fn in (SUMMARY_SIG, RETRO_SIG):
            for role in ("anon", "authenticated"):
                cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn))
                assert cur.fetchone()[0] is False, (role, fn)
            cur.execute("SELECT has_function_privilege('service_role', %s, 'EXECUTE')", (fn,))
            assert cur.fetchone()[0] is True
