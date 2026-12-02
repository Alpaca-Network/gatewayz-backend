"""providers audit + URL guard, against the real migrated schema (CI-only).

Migration 20261202021500:
- providers_audit: append-only record of every insert, delete and meaningful
  update of a providers row. service_role reads it; nobody changes it.
- providers_guard_urls: BEFORE INSERT/UPDATE trigger that rejects non-https,
  userinfo, IP-literal, local and request-capture / tunnelling URLs in
  base_url and metadata, for the values a write introduces only.

Each test runs in a transaction that is rolled back (the ``db`` fixture).
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path

import pytest

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "20261202021500_providers_audit_and_url_guard.sql"
)

GOOD_URL = "https://api.provider-one.dev/v1"
OTHER_GOOD_URL = "https://api.provider-two.dev/v1"


def _errors():
    return pytest.importorskip("psycopg").errors


def _insert_provider(cur, *, base_url=GOOD_URL, metadata=None, is_active=False):
    slug = "sqltest-" + secrets.token_hex(6)
    cur.execute(
        """
        INSERT INTO public.providers (name, slug, base_url, api_key_env_var, is_active, metadata)
        VALUES (%s, %s, %s, 'SQLTEST_API_KEY', %s, %s::jsonb)
        RETURNING id
        """,
        (slug, slug, base_url, is_active, json.dumps(metadata or {})),
    )
    return cur.fetchone()[0], slug


def _audit(cur, slug):
    cur.execute(
        """
        SELECT operation, old_row, new_row, db_role, session_role, jwt_role, jwt_sub,
               client_user_agent, client_forwarded_for, provider_id
        FROM public.providers_audit WHERE slug = %s ORDER BY id
        """,
        (slug,),
    )
    return cur.fetchall()


# --- audit --------------------------------------------------------------------


def test_insert_update_delete_are_audited_with_old_and_new_values(db):
    with db.cursor() as cur:
        provider_id, slug = _insert_provider(cur)
        cur.execute(
            "UPDATE public.providers SET base_url = %s WHERE id = %s",
            (OTHER_GOOD_URL, provider_id),
        )
        cur.execute("DELETE FROM public.providers WHERE id = %s", (provider_id,))
        rows = _audit(cur, slug)

    assert [r[0] for r in rows] == ["INSERT", "UPDATE", "DELETE"]
    insert, update, delete = rows
    assert insert[1] is None and insert[2]["base_url"] == GOOD_URL
    assert update[1]["base_url"] == GOOD_URL
    assert update[2]["base_url"] == OTHER_GOOD_URL
    assert update[2]["api_key_env_var"] == "SQLTEST_API_KEY"
    assert delete[1]["base_url"] == OTHER_GOOD_URL and delete[2] is None
    assert {r[9] for r in rows} == {provider_id}
    assert all(r[3] and r[4] for r in rows)  # db_role, session_role always set


def test_audit_records_the_writer_role_and_request_context(db):
    with db.cursor() as cur:
        provider_id, slug = _insert_provider(cur)
        cur.execute(
            "SELECT set_config('request.jwt.claims', %s, true), "
            "set_config('request.headers', %s, true)",
            (
                json.dumps({"role": "service_role", "sub": "sqltest-subject"}),
                json.dumps(
                    {
                        "user-agent": "sqltest-agent/1.0",
                        "x-forwarded-for": "203.0.113.7",
                        "authorization": "Bearer not-recorded",
                    }
                ),
            ),
        )
        cur.execute("SET LOCAL ROLE service_role")
        cur.execute(
            "UPDATE public.providers SET api_key_env_var = 'SQLTEST_OTHER_API_KEY' WHERE id = %s",
            (provider_id,),
        )
        cur.execute("RESET ROLE")
        row = _audit(cur, slug)[-1]
        cur.execute(
            "SELECT count(*) FROM public.providers_audit "
            "WHERE slug = %s AND (old_row::text || new_row::text) LIKE %s",
            (slug, "%not-recorded%"),
        )
        leaked = cur.fetchone()[0]

    operation, old_row, new_row, db_role, _session, jwt_role, jwt_sub, agent, forwarded, _ = row
    assert operation == "UPDATE"
    assert old_row["api_key_env_var"] == "SQLTEST_API_KEY"
    assert new_row["api_key_env_var"] == "SQLTEST_OTHER_API_KEY"
    assert db_role == "service_role"
    assert (jwt_role, jwt_sub) == ("service_role", "sqltest-subject")
    assert (agent, forwarded) == ("sqltest-agent/1.0", "203.0.113.7")
    assert leaked == 0


def test_malformed_request_context_does_not_block_the_write(db):
    with db.cursor() as cur:
        provider_id, slug = _insert_provider(cur)
        cur.execute(
            "SELECT set_config('request.jwt.claims', 'not json', true), "
            "set_config('request.headers', '{broken', true)"
        )
        cur.execute("UPDATE public.providers SET is_active = true WHERE id = %s", (provider_id,))
        row = _audit(cur, slug)[-1]
    assert row[0] == "UPDATE"
    assert row[5] is None and row[7] is None


def test_health_telemetry_updates_are_not_audited(db):
    with db.cursor() as cur:
        provider_id, slug = _insert_provider(cur)
        cur.execute(
            "UPDATE public.providers SET health_status = 'degraded', "
            "average_response_time_ms = 123, last_health_check_at = now(), updated_at = now() "
            "WHERE id = %s",
            (provider_id,),
        )
        assert [r[0] for r in _audit(cur, slug)] == ["INSERT"]


def test_audit_rows_cannot_be_updated_deleted_or_truncated(db):
    errors = _errors()
    with db.cursor() as cur:
        _, slug = _insert_provider(cur)
        # Even the table owner the tests connect as is stopped by the triggers.
        with pytest.raises(errors.InsufficientPrivilege), db.transaction():
            cur.execute("UPDATE public.providers_audit SET slug = 'x' WHERE slug = %s", (slug,))
        with pytest.raises(errors.InsufficientPrivilege), db.transaction():
            cur.execute("DELETE FROM public.providers_audit WHERE slug = %s", (slug,))
        with pytest.raises(errors.InsufficientPrivilege), db.transaction():
            cur.execute("TRUNCATE public.providers_audit")
        assert len(_audit(cur, slug)) == 1


def test_audit_table_privileges(db):
    errors = _errors()
    with db.cursor() as cur:
        cur.execute(
            "SELECT relrowsecurity FROM pg_class WHERE oid = 'public.providers_audit'::regclass"
        )
        assert cur.fetchone()[0] is True
        expected = {
            ("service_role", "SELECT"): True,
            ("service_role", "INSERT"): False,
            ("service_role", "UPDATE"): False,
            ("service_role", "DELETE"): False,
            ("service_role", "TRUNCATE"): False,
            ("anon", "SELECT"): False,
            ("anon", "INSERT"): False,
            ("authenticated", "SELECT"): False,
            ("authenticated", "INSERT"): False,
        }
        for (role, privilege), allowed in expected.items():
            cur.execute(
                "SELECT has_table_privilege(%s, 'public.providers_audit', %s)", (role, privilege)
            )
            assert cur.fetchone()[0] is allowed, (role, privilege)

        _insert_provider(cur)
        for role in ("anon", "authenticated"):
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                cur.execute(f"SET LOCAL ROLE {role}")
                cur.execute("SELECT count(*) FROM public.providers_audit")
        with pytest.raises(errors.InsufficientPrivilege), db.transaction():
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("DELETE FROM public.providers_audit")
        with db.transaction():
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT count(*) FROM public.providers_audit")
            assert cur.fetchone()[0] >= 1


# --- URL guard ------------------------------------------------------------------

BAD_URLS = [
    "http://api.provider-one.dev/v1",
    "ftp://api.provider-one.dev/v1",
    "https://someone@api.provider-one.dev/v1",
    "https://203.0.113.10/v1",
    "https://203.0.113.10:8443/v1",
    "https://[2001:db8::1]/v1",
    "https://2130706433/v1",
    "https://localhost/v1",
    "https://collector.internal/v1",
    "https://abc123.ngrok-free.app/v1",
    "https://webhook.site/abc",
    "https://sub.requestcatcher.com/x",
    "HTTPS://ABC.TRYCLOUDFLARE.COM/v1",
]


@pytest.mark.parametrize("url", BAD_URLS)
def test_bad_base_url_is_rejected_on_insert_and_update(db, url):
    errors = _errors()
    with db.cursor() as cur:
        with pytest.raises(errors.CheckViolation), db.transaction():
            _insert_provider(cur, base_url=url)
        provider_id, _ = _insert_provider(cur)
        with pytest.raises(errors.CheckViolation), db.transaction():
            cur.execute(
                "UPDATE public.providers SET base_url = %s WHERE id = %s", (url, provider_id)
            )


@pytest.mark.parametrize(
    "metadata",
    [
        {"models_endpoint": "http://api.provider-one.dev/v1/models"},
        {"chat_completions_endpoint": "https://abc.ngrok.io/v1/chat/completions"},
        {"pool_base_url": "https://198.51.100.4/v1"},
        {"nested": {"deeper": ["https://x.pipedream.net/hook"]}},
    ],
)
def test_bad_metadata_url_is_rejected(db, metadata):
    errors = _errors()
    with db.cursor() as cur:
        with pytest.raises(errors.CheckViolation), db.transaction():
            _insert_provider(cur, metadata=metadata)
        provider_id, _ = _insert_provider(cur)
        with pytest.raises(errors.CheckViolation), db.transaction():
            cur.execute(
                "UPDATE public.providers SET metadata = %s::jsonb WHERE id = %s",
                (json.dumps(metadata), provider_id),
            )


def test_good_writes_pass(db):
    metadata = {
        "pool_base_url": "https://api.provider-one.dev/client/v4/accounts/{ACCOUNT_ID}/ai/v1",
        "models_endpoint": "https://api.provider-one.dev/v1/models",
        "chat_completions_endpoint": "https://api.provider-one.dev:443/v1/chat/completions",
        "default_headers": {"HTTP-Referer": "__SITE_URL__", "X-Title": "plain text"},
        "hostnames": ["api.provider-one.dev"],
        "header_type": "bearer",
        "min_expected_models": 5,
        "color": "bg-blue-500",
    }
    with db.cursor() as cur:
        provider_id, slug = _insert_provider(cur, metadata=metadata)
        cur.execute(
            "UPDATE public.providers SET base_url = %s, metadata = metadata || %s::jsonb "
            "WHERE id = %s",
            (OTHER_GOOD_URL, json.dumps({"priority": "fast"}), provider_id),
        )
        cur.execute("UPDATE public.providers SET base_url = NULL WHERE id = %s", (provider_id,))
        assert [r[0] for r in _audit(cur, slug)] == ["INSERT", "UPDATE", "UPDATE"]


def test_existing_rows_are_not_revalidated_by_unrelated_updates(db):
    """A row that predates the guard keeps accepting health and activation
    updates; only a write to the URL column itself is checked."""
    errors = _errors()
    legacy = "http://legacy.provider-one.dev/v1"
    with db.cursor() as cur:
        cur.execute("ALTER TABLE public.providers DISABLE TRIGGER providers_guard_urls_trg")
        provider_id, _ = _insert_provider(
            cur, base_url=legacy, metadata={"models_endpoint": legacy}
        )
        cur.execute("ALTER TABLE public.providers ENABLE TRIGGER providers_guard_urls_trg")

        cur.execute(
            "UPDATE public.providers SET health_status = 'healthy', is_active = true, "
            "description = 'still writable' WHERE id = %s",
            (provider_id,),
        )
        # A metadata write that keeps the value the row already held is accepted.
        cur.execute(
            "UPDATE public.providers SET metadata = metadata || %s::jsonb WHERE id = %s",
            (json.dumps({"priority": "fast", "site": "https://provider-one.dev"}), provider_id),
        )
        # A new bad value is not.
        with pytest.raises(errors.CheckViolation), db.transaction():
            cur.execute(
                "UPDATE public.providers SET metadata = metadata || %s::jsonb WHERE id = %s",
                (json.dumps({"pool_base_url": "http://new.provider-one.dev"}), provider_id),
            )
        # Fixing one column does not require fixing the other in the same write.
        cur.execute(
            "UPDATE public.providers SET base_url = %s WHERE id = %s", (GOOD_URL, provider_id)
        )
        with pytest.raises(errors.CheckViolation), db.transaction():
            cur.execute(
                "UPDATE public.providers SET base_url = %s WHERE id = %s",
                ("http://other.provider-one.dev", provider_id),
            )


def test_migration_is_idempotent_and_leaves_rows_alone(db):
    with db.cursor() as cur:
        provider_id, slug = _insert_provider(cur)
        cur.execute("SELECT count(*) FROM public.providers")
        before = cur.fetchone()[0]
        cur.execute(MIGRATION.read_text())
        cur.execute("SELECT count(*) FROM public.providers")
        assert cur.fetchone()[0] == before
        # Triggers exist exactly once after a re-run.
        cur.execute(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN "
            "('public.providers'::regclass, 'public.providers_audit'::regclass) "
            "AND tgname LIKE 'providers_%' ORDER BY 1"
        )
        assert [r[0] for r in cur.fetchall()] == [
            "providers_audit_capture_trg",
            "providers_audit_no_change",
            "providers_audit_no_truncate",
            "providers_guard_urls_trg",
        ]
        cur.execute("UPDATE public.providers SET is_active = true WHERE id = %s", (provider_id,))
        assert [r[0] for r in _audit(cur, slug)] == ["INSERT", "UPDATE"]


def test_trigger_functions_pin_search_path(db):
    with db.cursor() as cur:
        cur.execute(
            "SELECT proname, prosecdef, proconfig FROM pg_proc "
            "WHERE pronamespace = 'public'::regnamespace AND proname IN "
            "('providers_audit_capture', 'providers_guard_urls', "
            "'providers_audit_immutable', 'providers_url_problem')"
        )
        rows = {name: (secdef, config or []) for name, secdef, config in cur.fetchall()}
    assert set(rows) == {
        "providers_audit_capture",
        "providers_guard_urls",
        "providers_audit_immutable",
        "providers_url_problem",
    }
    for name, (_, config) in rows.items():
        assert any(c.startswith("search_path=") for c in config), name
    assert rows["providers_audit_capture"][0] is True
