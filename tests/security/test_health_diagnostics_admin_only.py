"""Health diagnostics: detailed dashboards are admin-only, public health
endpoints never echo exception classes or upstream provider error text."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.main import app
from src.security.deps import get_current_user

REGULAR_USER = {"id": 2, "role": "user", "is_admin": False}

ADMIN_ONLY_GETS = ["/health/gateways/dashboard", "/health/gateways/dashboard/data"]


@pytest.fixture
def client():
    app.dependency_overrides = {}
    yield TestClient(app)
    app.dependency_overrides = {}


@pytest.mark.parametrize("path", ADMIN_ONLY_GETS)
def test_dashboard_rejects_anonymous_caller(client, path):
    with patch("src.routes.system._run_gateway_check") as run_check:
        response = client.get(path)
    assert response.status_code in (401, 403), response.text
    run_check.assert_not_called()


@pytest.mark.parametrize("path", ADMIN_ONLY_GETS)
def test_dashboard_rejects_non_admin_key(client, path):
    app.dependency_overrides[get_current_user] = lambda: REGULAR_USER
    with patch("src.routes.system._run_gateway_check") as run_check:
        response = client.get(path, headers={"Authorization": "Bearer gw_test_regular"})
    assert response.status_code == 403, response.text
    run_check.assert_not_called()


@pytest.mark.parametrize("path", ADMIN_ONLY_GETS)
def test_dashboard_is_not_in_public_openapi(path):
    assert path not in app.openapi()["paths"]


# ---------------------------------------------------------------------------
# /health/database
# ---------------------------------------------------------------------------


def _run_database_health(db):
    from src.routes import health

    with patch.object(health, "get_db", return_value=db):
        return asyncio.run(health.database_health())


def test_database_health_ok_matches_health_vocabulary():
    body = _run_database_health(MagicMock())
    assert body["status"] == "healthy"
    assert body["database"] == "connected"
    assert set(body) == {"status", "database", "timestamp"}


def test_database_health_probe_is_a_valid_query_chain():
    """The probe used `.table().limit()`, which the client doesn't have (AttributeError)."""
    db = MagicMock()
    _run_database_health(db)
    db.table.assert_called_with("users")
    db.table.return_value.select.assert_called_with("id")
    db.table.return_value.select.return_value.limit.assert_called_with(1)


def test_database_health_failure_is_503_without_internals():
    from src.routes import health

    db = MagicMock()
    db.table.side_effect = AttributeError("'X' object has no attribute 'limit'")
    with patch.object(health, "_is_transient_error", return_value=False):
        response = _run_database_health(db)
    assert response.status_code == 503
    body = response.body.decode()
    assert '"database":"unavailable"' in body
    assert "AttributeError" not in body
    assert "limit" not in body
    assert "error_type" not in body


def test_database_health_timeout_is_503_degraded():
    from src.routes import health

    db = MagicMock()
    db.table.return_value.select.return_value.limit.return_value.execute.side_effect = (
        TimeoutError()
    )
    with patch.object(health, "HEALTH_CHECK_RETRY_DELAY", 0):
        response = _run_database_health(db)
    assert response.status_code == 503
    assert '"database":"timeout"' in response.body.decode()


# ---------------------------------------------------------------------------
# Public gateway health: no upstream error text
# ---------------------------------------------------------------------------


def test_public_gateway_health_scrubs_provider_error_text():
    from src.routes import system

    leaked = "HTTP 401: Incorrect API key provided: sk-p****"
    cache = MagicMock()
    cache.get_gateways_health.return_value = {
        "openai": {"status": "unhealthy", "error": leaked},
        "groq": {"status": "healthy", "error": None},
    }
    with patch("src.services.simple_health_cache.simple_health_cache", cache):
        body = asyncio.run(system.check_all_gateways())

    assert leaked not in repr(body)
    assert body["data"]["openai"]["error"] == "Health check failed"
    assert body["data"]["groq"]["error"] is None
    assert body["summary"]["unhealthy"] == 1


# ---------------------------------------------------------------------------
# Diagnostic GETs left public after #2524 (11-28 audit follow-up)
# ---------------------------------------------------------------------------

ADMIN_ONLY_DIAGNOSTICS = [
    "/health/google-vertex",
    "/health/catalog/unpriced",
    "/health/providers/import-status",
]


@pytest.mark.parametrize("path", ADMIN_ONLY_DIAGNOSTICS)
def test_diagnostics_reject_anonymous_caller(client, path):
    response = client.get(path)
    assert response.status_code in (401, 403), response.text


@pytest.mark.parametrize("path", ADMIN_ONLY_DIAGNOSTICS)
def test_diagnostics_reject_non_admin_key(client, path):
    app.dependency_overrides[get_current_user] = lambda: REGULAR_USER
    response = client.get(path, headers={"Authorization": "Bearer gw_test_regular"})
    assert response.status_code == 403, response.text


@pytest.mark.parametrize("path", ADMIN_ONLY_DIAGNOSTICS)
def test_diagnostics_not_in_public_openapi(path):
    assert path not in app.openapi()["paths"]


def test_diagnostics_still_served_to_admins(client):
    from src.security.deps import require_admin

    app.dependency_overrides[require_admin] = lambda: {"id": 1, "role": "admin"}
    with (
        patch(
            "src.services.providers.google_vertex_client.diagnose_google_vertex_credentials",
            return_value={"health_status": "healthy", "steps": []},
        ),
        patch(
            "src.services.pricing.pricing_lookup.get_unpriced_models",
            return_value=[],
        ),
    ):
        for path in ADMIN_ONLY_DIAGNOSTICS:
            response = client.get(path, headers={"Authorization": "Bearer gw_live_admin"})
            assert response.status_code == 200, (path, response.text)


def test_basic_liveness_stays_public(client):
    response = client.get("/health")
    assert response.status_code not in (401, 403), response.text
