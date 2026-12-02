"""The retired top-level "admin" entry is removed from api_keys_new.scope_permissions,
against the real migrated schema (CI-only).

Migration 20261202131500: object rows lose "admin" and keep everything else;
array rows and rows carrying the "admin_api" scope are untouched; the column
DEFAULT has no "admin" entry; re-running is a no-op.

Each test runs in a transaction that is rolled back (the ``db`` fixture) and
re-runs the migration file itself on rows it plants.
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path

from tests.sql.test_job_usage_v2_sql import _insert_user

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "20261202131500_remove_retired_admin_scope.sql"
)

OLD_DEFAULT = {"read": ["*"], "write": ["*"], "admin": ["*"]}
UNSET = object()


def _insert_key(cur, user_id, scopes=UNSET):
    """A key row the way the app stores one (hash + ciphertext, no plaintext).
    ``scopes`` left out means the column is not named in the INSERT at all."""
    columns = ["user_id", "key_hash", "encrypted_key", "last4", "key_name"]
    values = [
        user_id,
        "sqltest-" + secrets.token_hex(16),
        "ciphertext",
        "abcd",
        "sqltest-" + secrets.token_hex(4),
    ]
    placeholders = ["%s"] * len(values)
    if scopes is not UNSET:
        columns.append("scope_permissions")
        values.append(None if scopes is None else json.dumps(scopes))
        placeholders.append("%s::jsonb")
    cur.execute(
        f"INSERT INTO public.api_keys_new ({', '.join(columns)}) "
        f"VALUES ({', '.join(placeholders)}) RETURNING id",
        values,
    )
    return cur.fetchone()[0]


def _scopes(cur, key_id):
    cur.execute("SELECT scope_permissions FROM public.api_keys_new WHERE id = %s", (key_id,))
    return cur.fetchone()[0]


def _run_migration(cur):
    # No parameters: psycopg sends the file as one multi-statement query.
    cur.execute(MIGRATION.read_text())


def _rows_with_admin_entry(cur):
    cur.execute("""
        SELECT count(*) FROM public.api_keys_new
        WHERE jsonb_typeof(scope_permissions::jsonb) = 'object'
          AND jsonb_exists(scope_permissions::jsonb, 'admin')
          AND NOT jsonb_exists(scope_permissions::jsonb, 'admin_api')
        """)
    return cur.fetchone()[0]


def _column_default(cur):
    cur.execute("""
        SELECT pg_get_expr(d.adbin, d.adrelid)
        FROM pg_attribute a
        JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = 'public.api_keys_new'::regclass
          AND a.attname = 'scope_permissions'
        """)
    row = cur.fetchone()
    return row[0] if row else None


def test_column_is_json_typed(db):
    with db.cursor() as cur:
        cur.execute("""
            SELECT data_type FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'api_keys_new'
              AND column_name = 'scope_permissions'
            """)
        assert cur.fetchone()[0] in ("json", "jsonb")


def test_no_row_has_the_entry_after_the_chain(db):
    with db.cursor() as cur:
        assert _rows_with_admin_entry(cur) == 0


def test_object_rows_lose_admin_and_keep_the_rest(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        old = _insert_key(cur, user_id, OLD_DEFAULT)
        mixed = _insert_key(
            cur,
            user_id,
            {"chat": ["*"], "admin": ["*"], "analytics": ["usage"], "key_management": ["*"]},
        )
        only_admin = _insert_key(cur, user_id, {"admin": ["*"]})
        without = _insert_key(cur, user_id, {"read": ["*"], "write": ["chat"]})
        inference = _insert_key(cur, user_id, {"inference": ["*"]})
        empty = _insert_key(cur, user_id, {})

        _run_migration(cur)

        assert _scopes(cur, old) == {"read": ["*"], "write": ["*"]}
        assert _scopes(cur, mixed) == {
            "chat": ["*"],
            "analytics": ["usage"],
            "key_management": ["*"],
        }
        assert _scopes(cur, only_admin) == {}
        assert _scopes(cur, without) == {"read": ["*"], "write": ["chat"]}
        assert _scopes(cur, inference) == {"inference": ["*"]}
        assert _scopes(cur, empty) == {}
        assert _rows_with_admin_entry(cur) == 0


def test_only_scope_permissions_changes_on_a_cleaned_row(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        key_id = _insert_key(cur, user_id, OLD_DEFAULT)
        watched = "user_id, key_hash, encrypted_key, last4, key_name, is_active, is_primary"
        cur.execute(f"SELECT {watched} FROM public.api_keys_new WHERE id = %s", (key_id,))
        before = cur.fetchone()

        _run_migration(cur)

        cur.execute(f"SELECT {watched} FROM public.api_keys_new WHERE id = %s", (key_id,))
        assert cur.fetchone() == before


def test_array_scalar_and_null_rows_are_unchanged(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        array = _insert_key(cur, user_id, ["chat", "models", "images"])
        array_with_word = _insert_key(cur, user_id, ["admin", "chat"])
        scalar = _insert_key(cur, user_id, "admin")
        null = _insert_key(cur, user_id, None)

        _run_migration(cur)

        assert _scopes(cur, array) == ["chat", "models", "images"]
        assert _scopes(cur, array_with_word) == ["admin", "chat"]
        assert _scopes(cur, scalar) == "admin"
        assert _scopes(cur, null) is None


def test_admin_api_scoped_rows_are_unchanged(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        scoped = {"inference": ["*"], "admin_api": ["*"]}
        scoped_with_old_entry = {"read": ["*"], "admin": ["*"], "admin_api": ["*"]}
        a = _insert_key(cur, user_id, scoped)
        b = _insert_key(cur, user_id, scoped_with_old_entry)

        _run_migration(cur)

        assert _scopes(cur, a) == scoped
        assert _scopes(cur, b) == scoped_with_old_entry


def test_rerun_is_a_noop(db):
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        key_id = _insert_key(cur, user_id, OLD_DEFAULT)
        other = _insert_key(cur, user_id, {"inference": ["*"]})
        _run_migration(cur)

        select = (
            "SELECT id, scope_permissions::text, updated_at, ctid::text "
            "FROM public.api_keys_new ORDER BY id"
        )
        cur.execute(select)
        after_first = cur.fetchall()
        default_after_first = _column_default(cur)

        _run_migration(cur)

        cur.execute(select)
        # Same physical row versions (ctid): the second run wrote nothing.
        assert cur.fetchall() == after_first
        assert _column_default(cur) == default_after_first
        assert _scopes(cur, key_id) == {"read": ["*"], "write": ["*"]}
        assert _scopes(cur, other) == {"inference": ["*"]}


def test_new_rows_without_an_explicit_value_do_not_get_admin(db):
    with db.cursor() as cur:
        default = _column_default(cur)
        assert default is None or '"admin"' not in default
        user_id = _insert_user(cur)
        scopes = _scopes(cur, _insert_key(cur, user_id))
        assert scopes is None or "admin" not in scopes


def test_a_default_with_admin_is_rewritten_without_it(db):
    with db.cursor() as cur:
        cur.execute(
            "ALTER TABLE public.api_keys_new ALTER COLUMN scope_permissions "
            """SET DEFAULT '{"read": ["*"], "write": ["*"], "admin": ["*"]}'::jsonb"""
        )
        user_id = _insert_user(cur)
        assert _scopes(cur, _insert_key(cur, user_id)) == OLD_DEFAULT

        _run_migration(cur)

        assert _scopes(cur, _insert_key(cur, user_id)) == {"read": ["*"], "write": ["*"]}
        assert '"admin"' not in _column_default(cur)
