"""/docs and /redoc load exact, integrity-checked asset versions."""

import re

import pytest
from fastapi.testclient import TestClient

from src.utils import api_docs


@pytest.fixture(scope="module")
def client():
    from src.main import create_app

    return TestClient(create_app())


def _external_tags(html: str) -> list[str]:
    return re.findall(r"<(?:script|link)[^>]+(?:src|href)=\"https://[^\"]+\"[^>]*>", html)


def test_swagger_ui_assets_are_pinned_with_sri(client):
    response = client.get("/docs")
    assert response.status_code == 200
    html = response.text
    assert "swagger-ui-dist@5/" not in html
    assert f'"{api_docs.SWAGGER_JS_URL}" integrity="{api_docs.SWAGGER_JS_SRI}"' in html
    assert f'"{api_docs.SWAGGER_CSS_URL}" integrity="{api_docs.SWAGGER_CSS_SRI}"' in html
    for tag in _external_tags(html):
        if "favicon" in tag or "shortcut icon" in tag:
            continue
        assert 'integrity="sha' in tag and 'crossorigin="anonymous"' in tag, tag


def test_swagger_ui_still_loads_the_public_schema(client):
    html = client.get("/docs").text
    assert "url: '/openapi.json'" in html
    assert client.get("/openapi.json").status_code == 200


def test_oauth2_redirect_page_is_served(client):
    assert client.get("/docs/oauth2-redirect").status_code == 200


def test_redoc_assets_are_pinned_with_sri(client):
    response = client.get("/redoc")
    assert response.status_code == 200
    html = response.text
    assert "redoc@2/" not in html
    assert f'"{api_docs.REDOC_JS_URL}" integrity="{api_docs.REDOC_JS_SRI}"' in html
    assert "fonts.googleapis.com" not in html


def test_docs_pages_cannot_be_framed(client):
    response = client.get("/docs")
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"


def test_api_responses_carry_security_headers(client):
    response = client.get("/health/quick")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "includeSubDomains" in response.headers["strict-transport-security"]


@pytest.mark.parametrize("version", [api_docs.SWAGGER_UI_VERSION, api_docs.REDOC_VERSION])
def test_versions_are_exact(version):
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
