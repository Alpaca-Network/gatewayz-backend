"""In-place key rotation against the real migrated schema (CI-only).

scripts/security/rotate_all_api_keys.py writes through the Supabase client; a
small adapter here turns the handful of query-builder calls it makes into SQL,
so its guarded UPDATE and its read-back checks run against the real
api_keys_new table: unique key_hash, the updated_at trigger and the CHECK that
keeps the plaintext column NULL.

Each test runs in a transaction that is rolled back (the ``db`` fixture).
Every key is generated at runtime.
"""

from __future__ import annotations

import secrets
from types import SimpleNamespace

import pytest

from scripts.security import rotate_all_api_keys as rot
from src.db.api_key_lookup import (
    find_key_row,
    key_hash_for,
    new_key_storage_fields,
    plaintext_from_row,
)
from src.utils import crypto
from tests.sql.test_job_usage_v2_sql import _insert_user

SALT = "sql-test-salt-" + "s" * 20
ROTATED_COLUMNS = {"key_hash", "encrypted_key", "last4", "updated_at"}


def _sql():
    return pytest.importorskip("psycopg.sql")


class _PgQuery:
    """The subset of the PostgREST query builder the rotation script uses."""

    def __init__(self, conn, table):
        self.conn = conn
        self.table = table
        self.op = "select"
        self.columns = "*"
        self.payload = None
        self.where = []
        self.params = []
        self.order_by = None
        self.descending = False
        self.max_rows = None

    def select(self, columns="*", **_k):
        self.columns = columns
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def _where(self, column, template, *params):
        sql = _sql()
        self.where.append(sql.SQL(template).format(sql.Identifier(column)))
        self.params.extend(params)
        return self

    def eq(self, column, value):
        return self._where(column, "{} = %s", value)

    def gt(self, column, value):
        return self._where(column, "{} > %s", value)

    def in_(self, column, values):
        return self._where(column, "{} = ANY(%s)", list(values))

    def is_(self, column, value):
        assert value == "null"
        return self._where(column, "{} IS NULL")

    def order(self, column, desc=False):
        self.order_by, self.descending = column, desc
        return self

    def limit(self, count):
        self.max_rows = count
        return self

    def _adapt(self, value):
        from psycopg.types.json import Jsonb

        return Jsonb(value) if isinstance(value, dict) else value

    def execute(self):
        sql = _sql()
        table = sql.SQL("public.{}").format(sql.Identifier(self.table))
        where = sql.SQL("")
        if self.where:
            where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(self.where)
        params = list(self.params)

        if self.op == "update":
            names = list(self.payload)
            assignments = sql.SQL(", ").join(
                sql.SQL("{} = %s").format(sql.Identifier(name)) for name in names
            )
            statement = (
                sql.SQL("UPDATE ")
                + table
                + sql.SQL(" SET ")
                + assignments
                + where
                + sql.SQL(" RETURNING *")
            )
            params = [self._adapt(self.payload[name]) for name in names] + params
            return self._fetch(statement, params)

        if self.op == "insert":
            rows = self.payload if isinstance(self.payload, list) else [self.payload]
            data = []
            for row in rows:
                names = list(row)
                statement = (
                    sql.SQL("INSERT INTO ")
                    + table
                    + sql.SQL(" (")
                    + sql.SQL(", ").join(sql.Identifier(name) for name in names)
                    + sql.SQL(") VALUES (")
                    + sql.SQL(", ").join(sql.Placeholder() for _ in names)
                    + sql.SQL(") RETURNING *")
                )
                data += self._fetch(statement, [self._adapt(row[name]) for name in names]).data
            return SimpleNamespace(data=data)

        if self.columns.strip() == "*":
            columns = sql.SQL("*")
        else:
            columns = sql.SQL(", ").join(
                sql.Identifier(name.strip()) for name in self.columns.split(",")
            )
        statement = sql.SQL("SELECT ") + columns + sql.SQL(" FROM ") + table + where
        if self.order_by:
            statement += sql.SQL(" ORDER BY {}").format(sql.Identifier(self.order_by))
            if self.descending:
                statement += sql.SQL(" DESC")
        if self.max_rows is not None:
            statement += sql.SQL(" LIMIT %s")
            params.append(self.max_rows)
        return self._fetch(statement, params)

    def _fetch(self, statement, params):
        with self.conn.cursor() as cur:
            cur.execute(statement, params)
            names = [column.name for column in cur.description]
            return SimpleNamespace(data=[dict(zip(names, row, strict=True)) for row in cur])


class _PgClient:
    def __init__(self, conn):
        self.conn = conn

    def table(self, name):
        return _PgQuery(self.conn, name)


@pytest.fixture(autouse=True)
def _crypto_env(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("KEY_HASH_SALT", SALT)
    monkeypatch.setattr(crypto, "_KEYRING", {1: Fernet(Fernet.generate_key())})
    monkeypatch.setattr(crypto, "_CURRENT_VERSION", 1)
    monkeypatch.setattr(rot, "redis_is_available", lambda: False)


def _errors():
    return pytest.importorskip("psycopg").errors


def _insert_key(cur, user_id, *, prefix="gw_test_", env="test", active=True):
    key = prefix + secrets.token_urlsafe(32)
    fields = new_key_storage_fields(key)
    cur.execute(
        """
        INSERT INTO public.api_keys_new
            (user_id, api_key, key_hash, encrypted_key, key_version, last4, key_name,
             environment_tag, is_active, is_primary, max_requests)
        VALUES (%s, NULL, %s, %s, %s, %s, %s, %s, %s, true, 123)
        RETURNING id
        """,
        (
            user_id,
            fields["key_hash"],
            fields["encrypted_key"],
            fields["key_version"],
            fields["last4"],
            "sqltest-" + secrets.token_hex(4),
            env,
            active,
        ),
    )
    return cur.fetchone()[0], key


def _full_row(client, key_id):
    return client.table("api_keys_new").select("*").eq("id", key_id).execute().data[0]


def _selected_row(client, key_id):
    query = client.table("api_keys_new").select(rot.SELECT_COLUMNS).eq("id", key_id)
    return query.execute().data[0]


def test_guarded_update_rotates_the_row_in_place(db):
    client = _PgClient(db)
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        key_id, old_key = _insert_key(cur, user_id, active=False)
    before = _full_row(client, key_id)
    assert find_key_row(client, old_key)["id"] == key_id

    item = rot.rotate_row(client, _selected_row(client, key_id), rot.Summary())

    assert item is not None and item.key_id == key_id and item.old_key == old_key
    assert rot.verify_batch(client, [item], 5) == 1
    after = _full_row(client, key_id)
    new_key = plaintext_from_row(after)
    assert new_key == item.new_key and new_key != old_key
    assert new_key.startswith("gw_test_")
    assert after["api_key"] is None
    assert after["key_hash"] == key_hash_for(new_key)
    assert after["last4"] == new_key[-4:]
    assert find_key_row(client, old_key) is None
    assert find_key_row(client, new_key)["id"] == key_id
    changed = {name for name in after if after[name] != before[name]}
    assert {"key_hash", "encrypted_key"} <= changed <= ROTATED_COLUMNS
    assert after["is_active"] is False and after["is_primary"] is True
    assert after["max_requests"] == 123 and after["user_id"] == user_id


def test_stale_hash_updates_nothing(db):
    client = _PgClient(db)
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        key_id, old_key = _insert_key(cur, user_id)
    before = _full_row(client, key_id)
    stale = _selected_row(client, key_id)
    stale["key_hash"] = "sqltest-" + secrets.token_hex(16)

    assert rot.rotate_row(client, stale, rot.Summary()) is None

    assert _full_row(client, key_id) == before
    assert find_key_row(client, old_key)["id"] == key_id


def test_plaintext_cannot_be_written_by_an_update(db):
    client = _PgClient(db)
    errors = _errors()
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        key_id, _old_key = _insert_key(cur, user_id)
    query = client.table("api_keys_new").update({"api_key": "gw_test_" + "x" * 20})
    with pytest.raises(errors.CheckViolation), db.transaction():
        query.eq("id", key_id).execute()
    assert _full_row(client, key_id)["api_key"] is None


def test_full_run_for_selected_keys(db):
    client = _PgClient(db)
    with db.cursor() as cur:
        user_id = _insert_user(cur)
        first_id, first_key = _insert_key(cur, user_id, prefix="gw_live_", env="live")
        second_id, second_key = _insert_key(cur, user_id)
        kept_id, kept_key = _insert_key(cur, user_id)
    lines: list[str] = []
    invalidated: list = []
    opts = rot.Options(
        key_ids=(first_id, second_id, kept_id),
        exclude_key_ids=frozenset({kept_id}),
        execute=True,
        batch_size=1,
        verify_sample=1,
    )

    summary = rot.run(client, opts, out=lines.append, invalidate=invalidated.extend)

    assert summary.aborted is None
    assert (summary.selected, summary.rotated, summary.excluded) == (2, 2, 1)
    assert (summary.failed, summary.skipped_changed, summary.verified) == (0, 0, 2)
    assert find_key_row(client, first_key) is None
    assert find_key_row(client, second_key) is None
    assert find_key_row(client, kept_key)["id"] == kept_id
    assert plaintext_from_row(_full_row(client, first_id)).startswith("gw_live_")
    assert plaintext_from_row(_full_row(client, second_id)).startswith("gw_test_")
    assert [item.key_id for item in invalidated] == [first_id, second_id]
    audit = (
        client.table("api_key_audit_logs")
        .select("api_key_id, action")
        .in_("api_key_id", [first_id, second_id, kept_id])
        .order("api_key_id")
        .execute()
        .data
    )
    assert audit == [
        {"api_key_id": first_id, "action": "rotate"},
        {"api_key_id": second_id, "action": "rotate"},
    ]
    output = "\n".join(lines)
    for secret in (first_key, second_key, kept_key):
        assert secret not in output
