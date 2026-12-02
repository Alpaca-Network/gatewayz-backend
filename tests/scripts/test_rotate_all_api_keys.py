"""Tests for scripts/security/rotate_all_api_keys.py.

No network: an in-memory stand-in for the Supabase client holds the rows, and
the application's real hashing, encryption and lookup helpers run against it.
Every key here is generated at runtime.
"""

from __future__ import annotations

import copy
import json
import logging
import secrets
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet

from scripts.security import rotate_all_api_keys as rot
from src.db import api_key_lookup
from src.db import users as users_mod
from src.db.api_key_lookup import find_key_row, key_hash_for, plaintext_from_row
from src.utils import crypto
from src.utils.crypto import decrypt_api_key

SALT = "unit-test-salt-" + "s" * 20
TABLE = "api_keys_new"
PREFIXES = {
    "live": "gw_live_",
    "test": "gw_test_",
    "staging": "gw_staging_",
    "development": "gw_dev_",
}


def _fake_key(prefix: str = "gw_live_") -> str:
    return prefix + secrets.token_urlsafe(32)


# --- in-memory Supabase client ----------------------------------------------


class _Query:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.op = "select"
        self.columns = "*"
        self.payload = None
        self.filters = []
        self.filter_spec = []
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

    def eq(self, column, value):
        self.filter_spec.append(("eq", column, value))
        self.filters.append(lambda row: row.get(column) == value)
        return self

    def gt(self, column, value):
        self.filters.append(lambda row: row.get(column) > value)
        return self

    def in_(self, column, values):
        allowed = set(values)
        self.filters.append(lambda row: row.get(column) in allowed)
        return self

    def is_(self, column, value):
        assert value == "null"
        self.filter_spec.append(("is", column, None))
        self.filters.append(lambda row: row.get(column) is None)
        return self

    def order(self, column, desc=False):
        self.order_by, self.descending = column, desc
        return self

    def limit(self, count):
        self.max_rows = count
        return self

    def execute(self):
        return SimpleNamespace(data=self.db.run(self))


class _Db:
    """Rows per table, with hooks to simulate races and failures."""

    def __init__(self):
        self.tables = {TABLE: [], rot.AUDIT_TABLE: []}
        self.queries: list[_Query] = []
        self.before_update = None  # callable(row), runs just before the UPDATE filters
        self.after_update = None  # callable(row), runs after a successful UPDATE
        self.fail_update_ids: set[int] = set()

    def table(self, name):
        return _Query(self, name)

    def rows(self):
        return self.tables[TABLE]

    def row(self, key_id):
        return next(r for r in self.rows() if r["id"] == key_id)

    def run(self, query):
        self.queries.append(query)
        rows = self.tables.setdefault(query.table, [])
        if query.op == "insert":
            payload = query.payload if isinstance(query.payload, list) else [query.payload]
            rows.extend(copy.deepcopy(payload))
            return copy.deepcopy(payload)
        if query.op == "update":
            touched = []
            for row in rows:
                if query.table == TABLE and self.before_update:
                    self.before_update(row)
                if not all(f(row) for f in query.filters):
                    continue
                if row["id"] in self.fail_update_ids:
                    raise RuntimeError("simulated database error")
                row.update(query.payload)
                if query.table == TABLE and self.after_update:
                    self.after_update(row)
                touched.append(copy.deepcopy(row))
            return touched
        matched = [r for r in rows if all(f(r) for f in query.filters)]
        if query.order_by:
            matched.sort(key=lambda r: r[query.order_by], reverse=query.descending)
        if query.max_rows is not None:
            matched = matched[: query.max_rows]
        if query.columns.strip() == "*":
            return copy.deepcopy(matched)
        wanted = [c.strip() for c in query.columns.split(",")]
        return [{c: copy.deepcopy(r.get(c)) for c in wanted} for r in matched]

    def updates(self):
        return [q for q in self.queries if q.op == "update" and q.table == TABLE]


@pytest.fixture(autouse=True)
def _crypto_env(monkeypatch):
    """A runtime salt and keyring, so the real helpers work without secrets."""
    monkeypatch.setenv("KEY_HASH_SALT", SALT)
    monkeypatch.setattr(crypto, "_KEYRING", {1: Fernet(Fernet.generate_key())})
    monkeypatch.setattr(crypto, "_CURRENT_VERSION", 1)


@pytest.fixture
def generated(monkeypatch):
    """Every key the script generates, recorded for leak assertions."""
    keys: list[str] = []
    real = rot.generate_secure_api_key

    def recording(environment_tag="live", key_length=32):
        key = real(environment_tag, key_length)
        keys.append(key)
        return key

    monkeypatch.setattr(rot, "generate_secure_api_key", recording)
    return keys


def _add_key(db, key_id, *, user_id=1, prefix="gw_live_", env="live", active=True, **extra):
    key = _fake_key(prefix)
    row = {
        "id": key_id,
        "user_id": user_id,
        "key_name": f"key-{key_id}",
        "environment_tag": env,
        "is_active": active,
        "is_primary": False,
        "scope_permissions": {"inference": ["*"]},
        "max_requests": 100,
        "spend_limit_usd": 5,
        **api_key_lookup.new_key_storage_fields(key),
        **extra,
    }
    db.rows().append(row)
    return key


def _seed(db, count=5, **kwargs):
    return {key_id: _add_key(db, key_id, **kwargs) for key_id in range(1, count + 1)}


class _Run:
    def __init__(self, code, lines, invalidated):
        self.code = code
        self.lines = lines
        self.text = "\n".join(lines)
        self.invalidated = invalidated


def _run(db, *argv):
    lines: list[str] = []
    invalidated: list = []
    code = rot.main(
        list(argv),
        client=db,
        out=lines.append,
        invalidate=lambda items: invalidated.extend(items),
    )
    return _Run(code, lines, invalidated)


def _snapshot(db):
    return copy.deepcopy(db.rows())


def _secret_material(db, *key_lists):
    """Keys, hashes and ciphertexts that must never appear in any output."""
    material = set()
    for keys in key_lists:
        material.update(keys)
    for row in db.rows():
        material.update(v for v in (row.get("encrypted_key"), row.get("key_hash")) if v)
    return material


def _assert_no_leak(material, *texts):
    assert material
    for text in texts:
        for secret in material:
            assert secret not in text
            # The random part alone must not leak either.
            assert secret[-24:] not in text


# --- dry run ----------------------------------------------------------------


class TestDryRun:
    def test_is_the_default_and_changes_nothing(self, generated, caplog, capsys):
        db = _Db()
        old_keys = _seed(db, 4)
        _add_key(db, 5, active=False, prefix="gw_test_", env="test")
        before = _snapshot(db)
        caplog.set_level(logging.DEBUG)

        result = _run(db, "--all")

        assert result.code == rot.EXIT_OK
        assert db.rows() == before
        assert db.updates() == []
        assert db.tables[rot.AUDIT_TABLE] == []
        assert result.invalidated == []
        assert "selected:          5" in result.text
        assert "active:          4" in result.text
        assert "inactive:        1" in result.text
        assert "type gw_live_: 4" in result.text
        assert "type gw_test_: 1" in result.text
        assert "dry run: nothing was changed" in result.text
        captured = capsys.readouterr()
        material = _secret_material(db, old_keys.values(), generated)
        _assert_no_leak(material, result.text, caplog.text, captured.out, captured.err)

    def test_explicit_dry_run_flag(self):
        db = _Db()
        _seed(db, 2)
        before = _snapshot(db)
        assert _run(db, "--all", "--dry-run").code == rot.EXIT_OK
        assert db.rows() == before

    def test_dry_run_and_execute_are_mutually_exclusive(self):
        with pytest.raises(SystemExit):
            _run(_Db(), "--all", "--dry-run", "--execute")


# --- refusals ---------------------------------------------------------------


class TestRefusals:
    @pytest.mark.parametrize("argv", [["--execute"], [], ["--execute", "--exclude-user-id", "1"]])
    def test_no_selection_is_refused(self, argv):
        db = _Db()
        _seed(db, 3)
        before = _snapshot(db)

        result = _run(db, *argv)

        assert result.code == rot.EXIT_REFUSED
        assert "refused" in result.text
        assert db.rows() == before
        assert db.queries == []

    def test_all_with_selectors_is_refused(self):
        db = _Db()
        _seed(db, 2)
        assert _run(db, "--all", "--user-id", "1", "--execute").code == rot.EXIT_REFUSED
        assert db.updates() == []

    @pytest.mark.parametrize(
        "argv",
        [
            ["--batch-size", "0"],
            ["--batch-size", "5000"],
            ["--limit", "0"],
            ["--verify-sample", "-1"],
        ],
    )
    def test_bad_numbers_are_refused(self, argv):
        db = _Db()
        _seed(db, 2)
        assert _run(db, "--all", "--execute", *argv).code == rot.EXIT_REFUSED
        assert db.updates() == []

    def test_wrong_salt_is_refused_before_any_write(self, monkeypatch):
        db = _Db()
        _seed(db, 3)
        before = _snapshot(db)
        monkeypatch.setenv("KEY_HASH_SALT", "another-salt-" + "z" * 20)

        result = _run(db, "--all", "--execute")

        assert result.code == rot.EXIT_REFUSED
        assert "KEY_HASH_SALT" in result.text
        assert db.rows() == before

    def test_wrong_keyring_is_refused_before_any_write(self, monkeypatch):
        db = _Db()
        _seed(db, 3)
        before = _snapshot(db)
        monkeypatch.setattr(crypto, "_KEYRING", {1: Fernet(Fernet.generate_key())})

        result = _run(db, "--all", "--execute")

        assert result.code == rot.EXIT_REFUSED
        assert "keyring" in result.text
        assert db.rows() == before

    def test_missing_encryption_is_refused(self, monkeypatch):
        db = _Db()
        _seed(db, 2)
        monkeypatch.setattr(crypto, "_KEYRING", {})
        assert _run(db, "--all", "--execute").code == rot.EXIT_REFUSED
        assert db.updates() == []


# --- execute ----------------------------------------------------------------


class TestExecute:
    def test_rotates_and_only_the_new_key_resolves(self, generated):
        db = _Db()
        old_keys = _seed(db, 5)
        before = {row["id"]: row for row in _snapshot(db)}

        result = _run(db, "--all", "--execute", "--batch-size", "2", "--verify-sample", "2")

        assert result.code == rot.EXIT_OK
        assert "rotated:           5" in result.text
        assert len(generated) == 5 + 1  # one probe key for the environment check
        for key_id, old_key in old_keys.items():
            row = db.row(key_id)
            # The old key no longer resolves through the real lookup helper...
            assert find_key_row(db, old_key) is None
            # ...and the new one, recovered through the real reveal path, does.
            new_key = plaintext_from_row(row)
            assert new_key and new_key != old_key
            assert new_key in generated
            assert find_key_row(db, new_key)["id"] == key_id
            assert row["key_hash"] == key_hash_for(new_key)
            assert decrypt_api_key(row["encrypted_key"], row["key_version"]) == new_key
            assert row["last4"] == new_key[-4:]
            assert row["api_key"] is None
            # Nothing else on the row changed.
            changed = {k for k in row if row[k] != before[key_id].get(k)}
            assert {"key_hash", "encrypted_key", "updated_at"} <= changed
            assert changed <= {"key_hash", "encrypted_key", "updated_at", "last4"}

    def test_every_update_is_guarded_by_id_and_old_hash(self):
        db = _Db()
        _seed(db, 3)
        old_hashes = {row["id"]: row["key_hash"] for row in db.rows()}

        _run(db, "--all", "--execute")

        updates = db.updates()
        assert len(updates) == 3
        for key_id, query in zip((1, 2, 3), updates, strict=True):
            # WHERE id = :id AND key_hash = :old_hash, nothing else.
            assert query.filter_spec == [
                ("eq", "id", key_id),
                ("eq", "key_hash", old_hashes[key_id]),
            ]
            assert set(query.payload) == {
                "api_key",
                "key_hash",
                "encrypted_key",
                "key_version",
                "last4",
                "updated_at",
            }
            assert query.payload["api_key"] is None

    def test_progress_line_per_batch_with_counts_only(self):
        db = _Db()
        _seed(db, 5)
        result = _run(db, "--all", "--execute", "--batch-size", "2")
        batches = [line for line in result.lines if line.startswith("batch ")]
        assert len(batches) == 3
        assert batches[-1].startswith("batch 3: selected=5 rotated=5 ")
        assert "last_id=5" in batches[-1]

    @pytest.mark.parametrize("env, prefix", sorted(PREFIXES.items()))
    def test_prefix_is_preserved(self, env, prefix):
        db = _Db()
        _add_key(db, 1, prefix=prefix, env=env)
        assert _run(db, "--all", "--execute").code == rot.EXIT_OK
        new_key = plaintext_from_row(db.row(1))
        assert new_key.startswith(prefix)
        assert len(new_key) == len(prefix) + 43

    def test_prefix_comes_from_the_old_key_not_the_tag(self):
        db = _Db()
        _add_key(db, 1, prefix="gw_test_", env="live")
        _run(db, "--all", "--execute")
        assert plaintext_from_row(db.row(1)).startswith("gw_test_")

    def test_session_prefix_is_preserved(self):
        db = _Db()
        _add_key(db, 1, prefix=rot.TEMP_SESSION_PREFIX)
        result = _run(db, "--all", "--execute")
        new_key = plaintext_from_row(db.row(1))
        assert new_key.startswith(rot.TEMP_SESSION_PREFIX)
        assert len(new_key) == len(rot.TEMP_SESSION_PREFIX) + 43
        assert f"type {rot.TEMP_SESSION_PREFIX}: 1" in result.text

    @pytest.mark.parametrize(
        "env, expected",
        [("test", "gw_test_"), ("staging", "gw_staging_"), (None, "gw_live_"), ("odd", "gw_live_")],
    )
    def test_undecryptable_row_uses_environment_tag(self, env, expected):
        db = _Db()
        _add_key(db, 1)
        _add_key(db, 2, env=env)
        db.row(2)["encrypted_key"] = "not-a-fernet-token"

        result = _run(db, "--all", "--execute")

        assert result.code == rot.EXIT_OK
        assert "undecryptable:     1" in result.text
        new_key = plaintext_from_row(db.row(2))
        assert new_key.startswith(expected)
        assert find_key_row(db, new_key)["id"] == 2

    def test_unprefixed_legacy_key_becomes_a_key_of_its_tag(self):
        db = _Db()
        _add_key(db, 1, prefix="legacy", env="test")
        _run(db, "--all", "--execute")
        assert plaintext_from_row(db.row(1)).startswith("gw_test_")

    def test_row_without_hash_is_guarded_with_is_null(self):
        db = _Db()
        _add_key(db, 1)
        _add_key(db, 2)
        db.row(2)["key_hash"] = None
        result = _run(db, "--all", "--execute")
        assert result.code == rot.EXIT_OK
        assert db.updates()[1].filter_spec == [("eq", "id", 2), ("is", "key_hash", None)]
        assert db.row(2)["key_hash"] == key_hash_for(plaintext_from_row(db.row(2)))

    def test_one_stale_hash_does_not_block_the_run(self):
        db = _Db()
        _seed(db, 3)
        db.row(2)["key_hash"] = "f" * 64  # a row no lookup matches any more
        result = _run(db, "--all", "--execute")
        assert result.code == rot.EXIT_OK
        assert "rotated:           3" in result.text

    def test_inactive_keys_are_rotated_by_default(self):
        db = _Db()
        _add_key(db, 1)
        old_inactive = _add_key(db, 2, active=False)
        for argv in (["--all", "--execute"], ["--all", "--execute", "--include-inactive"]):
            _run(db, *argv)
        assert find_key_row(db, old_inactive) is None
        assert db.row(2)["is_active"] is False

    def test_only_active_leaves_inactive_keys(self):
        db = _Db()
        _add_key(db, 1)
        old_inactive = _add_key(db, 2, active=False)
        result = _run(db, "--all", "--execute", "--only-active")
        assert "selected:          1" in result.text
        assert find_key_row(db, old_inactive)["id"] == 2


# --- selection --------------------------------------------------------------


class TestSelection:
    def test_exclusions_are_honoured(self):
        db = _Db()
        old = {}
        for key_id, user_id in ((1, 10), (2, 10), (3, 20), (4, 30), (5, 30)):
            old[key_id] = _add_key(db, key_id, user_id=user_id)

        result = _run(
            db,
            "--all",
            "--execute",
            "--exclude-user-id",
            "10",
            "--exclude-key-id",
            "4",
        )

        assert result.code == rot.EXIT_OK
        assert "excluded:          3" in result.text
        assert "rotated:           2" in result.text
        for key_id in (1, 2, 4):
            assert find_key_row(db, old[key_id])["id"] == key_id
        for key_id in (3, 5):
            assert find_key_row(db, old[key_id]) is None
        assert {item.key_id for item in result.invalidated} == {3, 5}

    def test_limit_is_honoured(self):
        db = _Db()
        old = _seed(db, 6)
        result = _run(db, "--all", "--execute", "--limit", "3", "--batch-size", "2")
        assert "rotated:           3" in result.text
        assert "last id processed: 3" in result.text
        assert [k for k, v in old.items() if find_key_row(db, v) is None] == [1, 2, 3]

    def test_limit_counts_selected_rows_not_excluded_ones(self):
        db = _Db()
        old = _seed(db, 5)
        _run(db, "--all", "--execute", "--limit", "2", "--exclude-key-id", "1")
        assert [k for k, v in old.items() if find_key_row(db, v) is None] == [2, 3]

    def test_user_and_key_selectors(self):
        db = _Db()
        old = {}
        for key_id, user_id in ((1, 10), (2, 20), (3, 30), (4, 30)):
            old[key_id] = _add_key(db, key_id, user_id=user_id)

        _run(db, "--user-id", "10", "--user-id", "20", "--execute")
        assert [k for k, v in old.items() if find_key_row(db, v) is None] == [1, 2]

        _run(db, "--key-id", "4", "--execute")
        assert [k for k, v in old.items() if find_key_row(db, v) is None] == [1, 2, 4]

    def test_resume_after_id(self):
        db = _Db()
        old = _seed(db, 5)
        result = _run(db, "--all", "--execute", "--resume-after-id", "3")
        assert "rotated:           2" in result.text
        assert [k for k, v in old.items() if find_key_row(db, v) is None] == [4, 5]

    def test_pages_by_keyset_in_id_order(self):
        db = _Db()
        _seed(db, 5)
        _run(db, "--all", "--batch-size", "2")
        pages = [
            q
            for q in db.queries
            if q.op == "select" and q.table == TABLE and q.order_by == "id" and q.max_rows == 2
        ]
        assert len(pages) == 4  # 2 + 2 + 1 + the empty page that ends the run


# --- races, failures, verification ------------------------------------------


class TestFailureModes:
    def test_concurrent_change_is_skipped_not_retried(self):
        db = _Db()
        _seed(db, 3)
        other_key = _fake_key()

        def race(row):
            if row["id"] == 2 and row["last4"] != other_key[-4:]:
                row.update(api_key_lookup.new_key_storage_fields(other_key))

        db.before_update = race

        result = _run(db, "--all", "--execute")

        assert result.code == rot.EXIT_OK
        assert "skipped_changed:   1" in result.text
        assert "skipped ids:       [2]" in result.text
        assert "rotated:           2" in result.text
        # The concurrent writer's key is intact, and there was exactly one attempt.
        assert find_key_row(db, other_key)["id"] == 2
        assert len(db.updates()) == 3
        assert {item.key_id for item in result.invalidated} == {1, 3}

    def test_row_failure_is_counted_and_the_run_continues(self, caplog):
        db = _Db()
        old = _seed(db, 4)
        db.fail_update_ids = {2}

        result = _run(db, "--all", "--execute")

        assert result.code == rot.EXIT_FAILURES
        assert "failed:            1" in result.text
        assert "failed ids:        [2]" in result.text
        assert "rotated:           3" in result.text
        assert find_key_row(db, old[2])["id"] == 2
        assert find_key_row(db, old[4]) is None
        assert "key id 2 failed: RuntimeError" in caplog.text

    def test_generation_failure_is_counted_too(self, monkeypatch):
        db = _Db()
        _seed(db, 2)
        real = rot.new_key_storage_fields
        calls = {"n": 0}

        def flaky(key):
            calls["n"] += 1
            if calls["n"] == 2:  # 1 = environment probe, 2 = first row
                raise ValueError("boom")
            return real(key)

        monkeypatch.setattr(rot, "new_key_storage_fields", flaky)
        result = _run(db, "--all", "--execute")
        assert result.code == rot.EXIT_FAILURES
        assert "failed ids:        [1]" in result.text
        assert "rotated:           1" in result.text

    @pytest.mark.parametrize(
        "corruption, message",
        [
            ({"key_hash": "0" * 64}, "key_hash"),
            ({"encrypted_key": "garbage"}, "encrypted_key"),
            ({"last4": "zzzz"}, "last4"),
            ({"api_key": "plaintext"}, "plaintext column"),
        ],
    )
    def test_verification_mismatch_aborts(self, corruption, message, generated, caplog):
        db = _Db()
        old = _seed(db, 6)

        def corrupt(row):
            if row["id"] == 2:
                row.update(corruption)

        db.after_update = corrupt

        result = _run(db, "--all", "--execute", "--batch-size", "2", "--verify-sample", "2")

        assert result.code == rot.EXIT_ABORTED
        assert "ABORTED: verification failed: key id 2" in result.text
        assert message in result.text
        # Later batches were never touched.
        for key_id in (3, 4, 5, 6):
            assert find_key_row(db, old[key_id])["id"] == key_id
        # Rows already rotated in the aborted batch still get their caches dropped.
        assert {item.key_id for item in result.invalidated} == {1, 2}
        _assert_no_leak(set(generated) | set(old.values()), result.text, caplog.text)

    def test_missing_row_on_reread_aborts(self):
        db = _Db()
        _seed(db, 2)
        db.after_update = lambda row: db.rows().remove(row) if row["id"] == 1 else None
        result = _run(db, "--all", "--execute")
        assert result.code == rot.EXIT_ABORTED
        assert "row not found" in result.text

    def test_interrupt_stops_cleanly_and_reports_where(self):
        db = _Db()
        old = _seed(db, 4)

        def interrupt(row):
            if row["id"] == 3:
                raise KeyboardInterrupt

        db.after_update = interrupt

        result = _run(db, "--all", "--execute", "--batch-size", "2")

        assert result.code == rot.EXIT_ABORTED
        assert "ABORTED: interrupted" in result.text
        assert "last id processed: 2" in result.text
        assert find_key_row(db, old[4])["id"] == 4
        assert {item.key_id for item in result.invalidated} == {1, 2}

    def test_verify_sample_zero_skips_verification(self):
        db = _Db()
        _seed(db, 2)
        db.after_update = lambda row: row.update({"last4": "zzzz"})
        result = _run(db, "--all", "--execute", "--verify-sample", "0")
        assert result.code == rot.EXIT_OK
        assert "verified:          0" in result.text

    def test_sample_size_is_respected(self):
        db = _Db()
        _seed(db, 6)
        result = _run(db, "--all", "--execute", "--batch-size", "3", "--verify-sample", "2")
        assert "verified:          4" in result.text


# --- caches -----------------------------------------------------------------


class TestCaches:
    def test_invalidation_called_once_per_rotated_key(self):
        db = _Db()
        old = _seed(db, 4)
        old_hashes = {row["id"]: row["key_hash"] for row in db.rows()}

        result = _run(db, "--all", "--execute", "--batch-size", "2", "--exclude-key-id", "3")

        assert [item.key_id for item in result.invalidated] == [1, 2, 4]
        for item in result.invalidated:
            assert item.old_key == old[item.key_id]
            assert item.old_hash == old_hashes[item.key_id]
            assert item.user_id == 1

    def test_real_helpers_drop_the_old_key_everywhere(self, monkeypatch):
        from src.services.cache import auth_cache, db_cache

        db = _Db()
        old = {1: _add_key(db, 1, user_id=7), 2: _add_key(db, 2, user_id=8)}
        old_hashes = {row["id"]: row["key_hash"] for row in db.rows()}
        for key in old.values():
            users_mod._user_cache[key] = {"user": {"id": 0}, "timestamp": 0.0}
        redis = MagicMock()
        monkeypatch.setattr(auth_cache, "get_redis_client", lambda: redis)
        db_user = MagicMock()
        db_key = MagicMock()
        monkeypatch.setattr(db_cache, "invalidate_user", db_user)
        monkeypatch.setattr(db_cache, "invalidate_api_key", db_key)
        monkeypatch.setattr(rot, "redis_is_available", lambda: True)

        lines: list[str] = []
        code = rot.main(["--all", "--execute"], client=db, out=lines.append)

        assert code == rot.EXIT_OK
        try:
            for key in old.values():
                assert key not in users_mod._user_cache
        finally:
            users_mod.clear_user_cache()
        deleted = {name for call in redis.delete.call_args_list for name in call.args}
        for key_id, key in old.items():
            assert f"{auth_cache.API_KEY_USER_PREFIX}{key}" in deleted
            assert f"{auth_cache.API_KEY_CACHE_PREFIX}{key}" in deleted
            db_user.assert_any_call(key)
            db_key.assert_any_call(old_hashes[key_id])
        assert f"{auth_cache.USER_ID_CACHE_PREFIX}7" in deleted
        assert f"{auth_cache.USER_ID_CACHE_PREFIX}8" in deleted

    def test_redis_unavailable_warns_and_continues(self, monkeypatch, caplog):
        from src.services.cache import auth_cache, db_cache

        db = _Db()
        old = _seed(db, 2)
        monkeypatch.setattr(rot, "redis_is_available", lambda: False)
        monkeypatch.setattr(auth_cache, "get_redis_client", lambda: None)
        monkeypatch.setattr(db_cache, "invalidate_user", lambda key: False)
        monkeypatch.setattr(db_cache, "invalidate_api_key", lambda key_hash: False)
        caplog.set_level(logging.WARNING)

        lines: list[str] = []
        code = rot.main(["--all", "--execute"], client=db, out=lines.append)

        assert code == rot.EXIT_OK
        assert "Redis is unavailable" in caplog.text
        assert all(find_key_row(db, key) is None for key in old.values())

    def test_a_failing_helper_does_not_stop_the_run(self, monkeypatch):
        from src.services.cache import db_cache

        db = _Db()
        old = _seed(db, 2)
        monkeypatch.setattr(rot, "redis_is_available", lambda: True)
        monkeypatch.setattr(db_cache, "invalidate_user", MagicMock(side_effect=OSError("down")))

        code = rot.main(["--all", "--execute"], client=db, out=lambda line: None)

        assert code == rot.EXIT_OK
        assert all(find_key_row(db, key) is None for key in old.values())


# --- report, audit, output hygiene ------------------------------------------


class TestReportAndOutput:
    def test_report_has_ids_and_counts_only(self, tmp_path, generated, caplog, capsys):
        db = _Db()
        old = _seed(db, 5)
        _add_key(db, 6, prefix="gw_test_", env="test", active=False)
        db.fail_update_ids = {4}
        before = _snapshot(db)
        report_path = tmp_path / "report.json"
        caplog.set_level(logging.DEBUG)

        result = _run(
            db, "--all", "--execute", "--exclude-key-id", "5", "--report", str(report_path)
        )

        assert result.code == rot.EXIT_FAILURES
        report_text = report_path.read_text()
        report = json.loads(report_text)
        assert report["mode"] == "execute"
        assert report["selected"] == 5
        assert report["rotated"] == 4
        assert report["failed"] == 1
        assert report["failed_ids"] == [4]
        assert report["skipped_changed"] == 0
        assert report["excluded"] == 1
        assert report["active"] == 4
        assert report["inactive"] == 1
        assert report["last_id_processed"] == 6
        assert report["by_prefix"] == {"gw_live_": 3, "gw_test_": 1}
        assert report["aborted"] is None
        for value in report.values():
            assert not isinstance(value, str) or len(value) < 40

        material = _secret_material(db, old.values(), generated)
        for row in before:
            material.update({row["encrypted_key"], row["key_hash"]})
        captured = capsys.readouterr()
        _assert_no_leak(material, report_text, result.text, caplog.text, captured.out, captured.err)

    def test_dry_run_report(self, tmp_path):
        db = _Db()
        _seed(db, 2)
        report_path = tmp_path / "dry.json"
        _run(db, "--all", "--report", str(report_path))
        report = json.loads(report_path.read_text())
        assert report["mode"] == "dry-run"
        assert report["selected"] == 2
        assert report["rotated"] == 0

    def test_audit_rows_carry_ids_only(self, generated):
        db = _Db()
        old = _seed(db, 3)
        _run(db, "--all", "--execute")
        audit = db.tables[rot.AUDIT_TABLE]
        assert [row["api_key_id"] for row in audit] == [1, 2, 3]
        assert {row["action"] for row in audit} == {"rotate"}
        _assert_no_leak(_secret_material(db, old.values(), generated), json.dumps(audit))

    def test_no_audit_log_flag(self):
        db = _Db()
        _seed(db, 2)
        _run(db, "--all", "--execute", "--no-audit-log")
        assert db.tables[rot.AUDIT_TABLE] == []

    def test_unusual_key_text_is_never_printed(self):
        db = _Db()
        odd = "gw_oddtype_" + secrets.token_urlsafe(24)
        _add_key(db, 1)
        db.row(1).update(api_key_lookup.new_key_storage_fields(odd))
        result = _run(db, "--all")
        assert "type other: 1" in result.text
        assert "oddtype" not in result.text
