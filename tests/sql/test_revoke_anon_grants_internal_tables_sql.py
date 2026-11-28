"""Migration 20261128120000 against the real migrated schema (CI-only):
anon / authenticated hold no privileges on the internal tables, only
service_role does, and admin_users has no self-referencing policy left."""

from __future__ import annotations

import pytest

TABLES = (
    "admin_users",
    "contact_submissions",
    "coupons",
    "referrals",
    "chat_sessions",
    "chat_messages",
    "rate_limit_events",
)
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


def _existing(cur) -> list[str]:
    present = []
    for t in TABLES:
        cur.execute("SELECT to_regclass(%s)", (f"public.{t}",))
        if cur.fetchone()[0] is not None:
            present.append(t)
    return present


def test_the_core_tables_exist_in_this_chain(db):
    # contact_submissions / rate_limit_events come from another project's
    # migrations; the rest must exist here or the test below proves nothing.
    with db.cursor() as cur:
        present = set(_existing(cur))
    assert {"admin_users", "coupons", "referrals", "chat_sessions", "chat_messages"} <= present


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_client_roles_have_no_table_privileges(db, role):
    with db.cursor() as cur:
        for t in _existing(cur):
            for priv in PRIVILEGES:
                cur.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"public.{t}", priv))
                assert cur.fetchone()[0] is False, f"{role} still has {priv} on {t}"


def test_service_role_keeps_full_access(db):
    with db.cursor() as cur:
        for t in _existing(cur):
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                cur.execute(
                    "SELECT has_table_privilege('service_role', %s, %s)", (f"public.{t}", priv)
                )
                assert cur.fetchone()[0] is True, f"service_role lost {priv} on {t}"


def test_rls_is_enabled(db):
    with db.cursor() as cur:
        for t in _existing(cur):
            cur.execute(
                "SELECT relrowsecurity FROM pg_class WHERE oid = %s::regclass", (f"public.{t}",)
            )
            assert cur.fetchone()[0] is True, t


def test_only_service_role_policies_remain(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT tablename, policyname, roles::text FROM pg_policies"
            " WHERE schemaname = 'public' AND tablename = ANY(%s)"
            " AND roles <> ARRAY['service_role']::name[]",
            (list(TABLES),),
        )
        assert cur.fetchall() == []


def test_admin_users_has_no_recursive_policy(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT policyname FROM pg_policies WHERE schemaname = 'public'"
            " AND tablename = 'admin_users'"
            " AND (coalesce(qual, '') LIKE '%admin_users%'"
            "      OR coalesce(with_check, '') LIKE '%admin_users%')"
        )
        assert cur.fetchall() == []


def test_authenticated_select_on_admin_users_is_denied_not_recursive(db):
    """The old policies raised 42P17 (infinite recursion); now it's a plain 42501."""
    psycopg = pytest.importorskip("psycopg")
    with db.cursor() as cur:
        cur.execute("SAVEPOINT s")
        cur.execute("SET LOCAL ROLE authenticated")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute("SELECT 1 FROM public.admin_users LIMIT 1")
        cur.execute("ROLLBACK TO SAVEPOINT s")
