"""GET /v1/gateways/status returned 500 in prod: the handler imported error-state
helpers from a module that does not define them, outside its try block."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.main import app


@pytest.fixture
def client():
    app.dependency_overrides = {}
    yield TestClient(app)
    app.dependency_overrides = {}


def test_gateways_status_returns_summary(client):
    registry = {"openai": {"name": "OpenAI", "priority": "fast"}, "groq": {"name": "Groq"}}

    def fake_models(gateway_id):
        return [{"id": "m1"}, {"id": "m2"}] if gateway_id == "openai" else []

    with (
        patch("src.routes.catalog.get_gateway_registry", return_value=registry),
        patch("src.routes.catalog.get_cached_models", side_effect=fake_models),
    ):
        response = client.get("/v1/gateways/status")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["summary"] == {
        "total_gateways": 2,
        "total_models": 2,
        "gateways_with_errors": 0,
        "gateways_with_zero_models": 1,
    }
    assert [g["id"] for g in body["data"]] == ["groq", "openai"]


def test_gateways_status_does_not_echo_exception_text(client):
    registry = {"openai": {"name": "OpenAI"}}
    with (
        patch("src.routes.catalog.get_gateway_registry", return_value=registry),
        patch(
            "src.routes.catalog.get_cached_models",
            side_effect=RuntimeError("redis://user:secret@host failed"),
        ),
    ):
        response = client.get("/v1/gateways/status")

    assert response.status_code == 200, response.text
    assert "secret" not in response.text
    assert response.json()["data"][0]["error_message"] == "Model cache lookup failed"
