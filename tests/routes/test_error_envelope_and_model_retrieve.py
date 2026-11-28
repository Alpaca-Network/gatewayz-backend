"""One error envelope for 422 / unknown routes, and GET /v1/models/{id} retrieve.

Agents and the OpenAI SDK read `error.type` / `error.code`; FastAPI's default
`{"detail": ...}` bodies had neither. GET /v1/models/{id} used to return the
whole catalog for unknown bare ids and "Model 'unknown' not found" for slash
ids that are in the catalog.
"""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

CATALOG = {
    "object": "list",
    "data": [
        {
            "id": "openai/gpt-4.1",
            "object": "model",
            "owned_by": "openai",
            "provider_slug": "openai",
        },
        {"id": "grok-4", "object": "model", "owned_by": "xai", "provider_slug": "xai"},
        {
            "id": "groq/openai/gpt-oss-20b",
            "object": "model",
            "owned_by": "groq",
            "provider_slug": "groq",
        },
    ],
}


@pytest.fixture(scope="module")
def client():
    from src.main import app

    return TestClient(app)


def _assert_envelope(body, code):
    assert set(body) == {"error"}, body
    err = body["error"]
    assert err["code"] == code
    assert isinstance(err["type"], str) and err["type"]
    assert isinstance(err["message"], str) and err["message"]


# ---------------------------------------------------------------------------
# 422 / 404 / 405 envelope
# ---------------------------------------------------------------------------


def test_malformed_json_is_enveloped(client):
    r = client.post(
        "/v1/chat/completions",
        content=b'{"model": "x", "messages": [',
        headers={"Content-Type": "application/json", "Authorization": "Bearer gw_live_x"},
    )
    assert r.status_code == 422
    _assert_envelope(r.json(), "invalid_json")
    assert r.json()["error"]["type"] == "invalid_request_error"


def test_validation_error_names_the_param_without_echoing_input(client):
    secret = "sk-" + "should-not-be-echoed"
    r = client.post("/v1/chat/completions", json={"model": secret, "messages": "not-a-list"})
    assert r.status_code == 422
    body = r.json()
    _assert_envelope(body, "invalid_request")
    assert body["error"]["param"]
    assert secret not in r.text
    for e in body["error"]["errors"]:
        assert set(e) == {"loc", "msg", "type"}


def test_unknown_route_is_enveloped_404(client):
    r = client.get("/v1/definitely-not-a-route")
    assert r.status_code == 404
    _assert_envelope(r.json(), "not_found")
    assert "/v1/definitely-not-a-route" in r.json()["error"]["message"]


def test_wrong_method_is_enveloped_405(client):
    r = client.delete("/health/quick")
    assert r.status_code == 405
    _assert_envelope(r.json(), "method_not_allowed")
    assert "allow" in {k.lower() for k in r.headers}


def test_route_raised_http_exception_keeps_detailed_handler(client):
    # Non-admin call to an admin route still goes through the detailed handler.
    r = client.get("/admin/cache/status")
    assert r.status_code in (401, 403)
    assert "error" in r.json()
    assert "detail" not in r.json()


# ---------------------------------------------------------------------------
# GET /v1/models/{id}
# ---------------------------------------------------------------------------


@pytest.fixture
def catalog():
    from src.services.model_resolution import ModelResolution

    with (
        patch("src.routes.catalog.get_models", AsyncMock(return_value=CATALOG)),
        patch(
            "src.services.model_resolution.resolve_catalog_model_id",
            lambda m: ModelResolution(None, "unresolved"),
        ),
    ):
        yield


@pytest.mark.parametrize("model_id", ["openai/gpt-4.1", "grok-4", "groq/openai/gpt-oss-20b"])
def test_retrieve_returns_the_single_model(client, catalog, model_id):
    r = client.get(f"/v1/models/{model_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == model_id
    assert body["object"] == "model"


def test_retrieve_is_case_insensitive(client, catalog):
    r = client.get("/v1/models/OpenAI/GPT-4.1")
    assert r.status_code == 200
    assert r.json()["id"] == "openai/gpt-4.1"


def test_retrieve_follows_catalog_resolution(client):
    from src.services.model_resolution import ModelResolution

    with (
        patch("src.routes.catalog.get_models", AsyncMock(return_value=CATALOG)),
        patch(
            "src.services.model_resolution.resolve_catalog_model_id",
            lambda m: ModelResolution("openai/gpt-4.1", "suffix"),
        ),
    ):
        r = client.get("/v1/models/gpt-4.1")
    assert r.status_code == 200
    assert r.json()["id"] == "openai/gpt-4.1"


def test_unknown_bare_id_is_404_not_the_whole_list(client, catalog):
    with patch(
        "src.routes.catalog.get_developer_models",
        AsyncMock(return_value={"developer": "nonexistent-xyz", "models": [], "total": 0}),
    ):
        r = client.get("/v1/models/nonexistent-xyz")
    assert r.status_code == 404
    _assert_envelope(r.json(), "model_not_found")
    assert "nonexistent-xyz" in r.json()["error"]["message"]


def test_unknown_slash_id_is_404_naming_the_real_id(client, catalog):
    from fastapi import HTTPException

    with patch(
        "src.routes.catalog.get_specific_model",
        AsyncMock(side_effect=HTTPException(status_code=404, detail="Model foo/bar not found")),
    ):
        r = client.get("/v1/models/foo/bar")
    assert r.status_code == 404
    _assert_envelope(r.json(), "model_not_found")
    assert "'foo/bar'" in r.json()["error"]["message"]
    assert "unknown" not in r.json()["error"]["message"]


def test_developer_listing_still_served_for_a_developer_name(client, catalog):
    listing = {"developer": "openai", "models": [CATALOG["data"][0]], "total": 1, "count": 1}
    with patch("src.routes.catalog.get_developer_models", AsyncMock(return_value=listing)):
        r = client.get("/v1/models/openai")
    assert r.status_code == 200
    assert r.json()["developer"] == "openai"


def test_developer_listing_has_its_own_cache_key():
    from src.services.cache.catalog_response_cache import get_catalog_cache_key

    base = {"limit": 100, "offset": 0}
    full_list = get_catalog_cache_key("all", base)
    developer = get_catalog_cache_key("all", {**base, "developer": "anthropic"})
    no_developer = get_catalog_cache_key("all", {**base, "developer": None})
    assert developer != full_list
    # Keys without a developer are unchanged by the fix.
    assert no_developer == full_list


# ---------------------------------------------------------------------------
# Help links point at pages that exist
# ---------------------------------------------------------------------------

DEAD_LINKS = (
    "status.gatewayz.ai",
    "gatewayz.ai/support",
    "gatewayz.ai/billing",
    "gatewayz.ai/dashboard",
    "docs.gatewayz.ai/authentication",
    "docs.gatewayz.ai/errors/",
    "docs.gatewayz.ai/api/",
    "docs.gatewayz.ai/models",
    "docs.gatewayz.ai/troubleshooting",
    "docs.gatewayz.ai/pricing-and-billing",
)


def test_error_help_links_are_live_pages():
    from pathlib import Path

    import src.schemas.errors as schemas_errors
    import src.utils.errors as utils_errors

    for module in (utils_errors, schemas_errors):
        text = Path(module.__file__).read_text()
        for dead in DEAD_LINKS:
            assert dead not in text, f"{dead} in {module.__name__}"
    # docs.gatewayz.ai/api (no trailing path) is dead too.
    assert "docs.gatewayz.ai/api\"" not in Path(utils_errors.__file__).read_text()
    assert "docs.gatewayz.ai/api " not in Path(utils_errors.__file__).read_text()


def test_docs_urls_map_to_existing_doc_pages():
    from src.utils.errors import ERROR_DOCS_URLS

    live = {"https://docs.gatewayz.ai/errors", "https://docs.gatewayz.ai/api-keys"}
    assert set(ERROR_DOCS_URLS.values()) <= live
