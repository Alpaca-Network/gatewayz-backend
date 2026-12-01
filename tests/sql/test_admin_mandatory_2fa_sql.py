"""Admin panel mandatory 2FA + forced password rotation, against the real
migrated schema (CI-only).

Migration 20261201000000: admin_users.must_change_password /
sessions_valid_after and the admin_privy_second_factor table, which must be
invisible to the anon and authenticated roles.
"""

from __future__ import annotations


def test_admin_users_rotation_columns(db):
    with db.cursor() as cur:
        cur.execute("""
            SELECT column_name, data_type, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'admin_users'
              AND column_name IN ('must_change_password', 'sessions_valid_after')
            ORDER BY column_name
            """)
        rows = cur.fetchall()
        assert [r[0] for r in rows] == ["must_change_password", "sessions_valid_after"]
        must, valid_after = rows
        assert must[1] == "boolean" and must[2] == "NO" and "false" in must[3]
        assert valid_after[1].startswith("timestamp") and valid_after[2] == "YES"


def test_privy_second_factor_table_is_locked_down(db):
    with db.cursor() as cur:
        cur.execute("""
            SELECT relrowsecurity FROM pg_class
            WHERE oid = 'public.admin_privy_second_factor'::regclass
            """)
        assert cur.fetchone()[0] is True
        for role in ("anon", "authenticated"):
            cur.execute(
                "SELECT has_table_privilege(%s, 'public.admin_privy_second_factor', 'SELECT')",
                (role,),
            )
            assert cur.fetchone()[0] is False, role
