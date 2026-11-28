"""Monitoring and maintenance controls are admin-only.

POST /availability/monitoring/start|stop, the availability maintenance
endpoints and /health/monitoring/* change or report on service operations, so
an ordinary API key gets 403 and an admin gets through.
"""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.routes import availability, health
from src.security.deps import get_current_user

ADMIN_ROUTES = [
    ("POST", "/availability/monitoring/start"),
    ("POST", "/availability/monitoring/stop"),
    ("POST", "/availability/maintenance/m1?gateway=g1&until=2030-01-01T00:00:00Z"),
    ("DELETE", "/availability/maintenance/m1?gateway=g1"),
    ("GET", "/health/monitoring/status"),
    ("POST", "/health/monitoring/start"),
    ("POST", "/health/monitoring/stop"),
]


def _client(user: dict) -> TestClient:
    app = FastAPI()
    app.include_router(availability.router)
    app.include_router(health.router)
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


@pytest.fixture
def mocked_services():
    svc = availability.availability_service
    with (
        patch.object(svc, "start_monitoring", AsyncMock()),
        patch.object(svc, "stop_monitoring", AsyncMock()),
        patch.object(svc, "set_maintenance_mode"),
        patch.object(svc, "clear_maintenance_mode"),
        patch("src.security.deps.require_admin_credential"),
    ):
        yield svc


@pytest.mark.parametrize("method,path", ADMIN_ROUTES)
def test_non_admin_key_gets_403(mocked_services, method, path):
    client = _client({"id": 7, "is_admin": False, "role": "user"})
    resp = client.request(method, path, headers={"Authorization": "Bearer gw_live_user"})
    assert resp.status_code == 403


@pytest.mark.parametrize("method,path", ADMIN_ROUTES)
def test_admin_gets_through(mocked_services, method, path):
    client = _client({"id": 1, "is_admin": True, "role": "admin"})
    resp = client.request(method, path, headers={"Authorization": "Bearer gw_live_admin"})
    assert resp.status_code == 200, resp.text


def test_start_monitoring_not_called_for_non_admin(mocked_services):
    client = _client({"id": 7, "is_admin": False, "role": "user"})
    client.post("/availability/monitoring/start", headers={"Authorization": "Bearer x"})
    mocked_services.start_monitoring.assert_not_called()
