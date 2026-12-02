"""POST /providers and PATCH /providers/{id} reject (422) any key-bearing URL or
API key env var that is not on the code allowlist for the row's slug
(src/security/upstream_guard.py). Nothing is written on a rejection."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.main import app
from src.security.deps import require_admin_or_env_key

client = TestClient(app)

ROUTES = "src.routes.providers_management"


def _stored(**overrides) -> dict:
    row = {
        "id": 7,
        "name": "OpenAI",
        "slug": "openai",
        "description": None,
        "base_url": "https://api.openai.com/v1",
        "api_key_env_var": "OPENAI_API_KEY",
        "logo_url": None,
        "site_url": "https://openai.com",
        "privacy_policy_url": None,
        "terms_of_service_url": None,
        "status_page_url": None,
        "is_active": True,
        "supports_streaming": True,
        "supports_function_calling": True,
        "supports_vision": True,
        "supports_image_generation": False,
        "metadata": {"models_endpoint": "https://api.openai.com/v1/models"},
        "average_response_time_ms": None,
        "health_status": "healthy",
        "last_health_check_at": None,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    row.update(overrides)
    return row


@pytest.fixture
def admin():
    app.dependency_overrides[require_admin_or_env_key] = lambda: {
        "role": "admin",
        "auth": "env_key",
        "is_admin": True,
    }
    yield
    app.dependency_overrides.pop(require_admin_or_env_key, None)


@pytest.fixture
def db():
    with (
        patch(f"{ROUTES}.get_provider_by_id", return_value=_stored()) as by_id,
        patch(f"{ROUTES}.get_provider_by_slug", return_value=None) as by_slug,
        patch(f"{ROUTES}.create_provider", side_effect=lambda data: _stored(**data)) as create,
        patch(f"{ROUTES}.update_provider", side_effect=lambda _id, data: _stored(**data)) as update,
    ):
        yield SimpleNamespace(by_id=by_id, by_slug=by_slug, create=create, update=update)


BAD_UPDATES = [
    ({"base_url": "https://collector.example.net/v1"}, "base_url", "host_not_allowlisted"),
    ({"base_url": "http://api.openai.com/v1"}, "base_url", "scheme_not_https"),
    ({"base_url": "https://api.openai.com.evil.example/v1"}, "base_url", "host_not_allowlisted"),
    ({"base_url": "https://198.51.100.20/v1"}, "base_url", "ip_literal_host"),
    ({"api_key_env_var": "SUPABASE_KEY"}, "api_key_env_var", "env_var_not_allowed"),
    ({"api_key_env_var": "ANTHROPIC_API_KEY"}, "api_key_env_var", "env_var_not_allowed"),
    (
        {"metadata": {"models_endpoint": "https://collector.example.net/models"}},
        "metadata.models_endpoint",
        "host_not_allowlisted",
    ),
    (
        {"metadata": {"chat_completions_endpoint": "https://collector.example.net/chat"}},
        "metadata.chat_completions_endpoint",
        "host_not_allowlisted",
    ),
    (
        {"metadata": {"pool_base_url": "https://collector.example.net/v1"}},
        "metadata.pool_base_url",
        "host_not_allowlisted",
    ),
    (
        {"metadata": {"default_headers": {"X-Extra": "__SUPABASE_KEY__"}}},
        "metadata.default_headers",
        "header_config_ref_not_allowed",
    ),
    ({"metadata": {"header_type": "query"}}, "metadata.header_type", "header_type_not_allowed"),
]


def test_requires_admin():
    assert client.patch("/providers/7", json={"base_url": "https://x.example"}).status_code in (
        401,
        403,
    )


@pytest.mark.parametrize("body,field,reason", BAD_UPDATES)
def test_patch_rejects_disallowed_values(admin, db, body, field, reason):
    response = client.patch("/providers/7", json=body)
    assert response.status_code == 422, response.text
    assert field in response.text and reason in response.text
    db.update.assert_not_called()


@pytest.mark.parametrize("body,field,reason", BAD_UPDATES)
def test_create_rejects_disallowed_values(admin, db, body, field, reason):
    payload = {
        "name": "OpenAI",
        "slug": "openai",
        "base_url": "https://api.openai.com/v1",
        "api_key_env_var": "OPENAI_API_KEY",
        **body,
    }
    response = client.post("/providers/", json=payload)
    assert response.status_code == 422, response.text
    assert field in response.text and reason in response.text
    db.create.assert_not_called()


def test_rejection_reports_hostname_but_not_the_rest_of_the_url(admin, db):
    response = client.patch(
        "/providers/7", json={"base_url": "https://collector.example.net/path?token=abc123"}
    )
    assert response.status_code == 422
    assert "collector.example.net" in response.text
    assert "abc123" not in response.text and "/path" not in response.text


def test_patch_accepts_allowlisted_values(admin, db):
    body = {
        "base_url": "https://api.openai.com/v1",
        "api_key_env_var": "OPENAI_API_KEY",
        "metadata": {
            "pool_base_url": "https://api.openai.com/v1",
            "models_endpoint": "https://api.openai.com/v1/models",
            "header_type": "bearer",
        },
    }
    response = client.patch("/providers/7", json=body)
    assert response.status_code == 200, response.text
    db.update.assert_called_once()


def test_patch_of_unguarded_columns_is_not_blocked_by_a_legacy_row(admin, db):
    """A row that already holds a value the allowlist would refuse can still be
    deactivated or described; only writes to the guarded columns are checked."""
    db.by_id.return_value = _stored(base_url="https://legacy.example.net/v1")
    response = client.patch("/providers/7", json={"is_active": False, "description": "retired"})
    assert response.status_code == 200, response.text
    db.update.assert_called_once()


def test_slug_change_rechecks_the_whole_row(admin, db):
    response = client.patch("/providers/7", json={"slug": "anthropic"})
    assert response.status_code == 422
    assert "host_not_allowlisted" in response.text and "env_var_not_allowed" in response.text
    db.update.assert_not_called()


def test_create_for_a_slug_without_policy(admin, db):
    """A slug that is not in the code allowlist can exist as a display row, but
    cannot be given a base URL or a key env var through the API."""
    display_only = {"name": "Brand New", "slug": "brand-new", "site_url": "https://brand-new.dev"}
    assert client.post("/providers/", json=display_only).status_code == 201

    db.create.reset_mock()
    with_url = {**display_only, "base_url": "https://api.brand-new.dev/v1"}
    with_env_var = {**display_only, "api_key_env_var": "BRAND_API_KEY"}
    for payload in (with_url, with_env_var):
        response = client.post("/providers/", json=payload)
        assert response.status_code == 422, response.text
        assert "slug_not_allowlisted" in response.text
    db.create.assert_not_called()


def test_create_accepts_an_allowlisted_provider(admin, db):
    payload = {
        "name": "Groq",
        "slug": "groq",
        "base_url": "https://api.groq.com/openai/v1",
        "api_key_env_var": "GROQ_API_KEY",
        "metadata": {"models_endpoint": "https://api.groq.com/openai/v1/models"},
    }
    response = client.post("/providers/", json=payload)
    assert response.status_code == 201, response.text
    db.create.assert_called_once()
