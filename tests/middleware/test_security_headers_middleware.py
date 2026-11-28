"""Security headers on API responses: present everywhere, CORS and streaming intact."""

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.testclient import TestClient

from src.middleware.security_headers_middleware import HSTS_VALUE, SecurityHeadersMiddleware

EXPECTED = {
    "strict-transport-security": HSTS_VALUE,
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "content-security-policy": "frame-ancestors 'none'",
}
ORIGIN = "https://beta.gatewayz.ai"


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    @app.get("/stream")
    async def stream():
        async def gen():
            for i in range(3):
                yield f"data: {i}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/own-csp")
    async def own_csp():
        return PlainTextResponse("x", headers={"Content-Security-Policy": "default-src 'self'"})

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[ORIGIN],
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )
    app.add_middleware(SecurityHeadersMiddleware)
    return app


@pytest.fixture
def client():
    return TestClient(_app())


def _assert_security_headers(response):
    for name, value in EXPECTED.items():
        assert response.headers.get(name) == value, name


def test_headers_on_json_response(client):
    _assert_security_headers(client.get("/ping"))


def test_headers_on_404(client):
    response = client.get("/nope")
    assert response.status_code == 404
    _assert_security_headers(response)


def test_hsts_is_at_least_one_year_with_subdomains():
    max_age = int(HSTS_VALUE.split("max-age=")[1].split(";")[0])
    assert max_age >= 31536000
    assert "includeSubDomains" in HSTS_VALUE


def test_streaming_body_is_unchanged(client):
    with client.stream("GET", "/stream") as response:
        body = "".join(response.iter_text())
        _assert_security_headers(response)
        assert response.headers["content-type"].startswith("text/event-stream")
    assert body == "data: 0\n\ndata: 1\n\ndata: 2\n\n"


def test_cors_simple_request_keeps_cors_headers(client):
    response = client.get("/ping", headers={"Origin": ORIGIN})
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"
    _assert_security_headers(response)


def test_cors_preflight_still_works(client):
    response = client.options(
        "/ping",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ORIGIN
    _assert_security_headers(response)


def test_disallowed_origin_still_rejected(client):
    response = client.options(
        "/ping",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_route_set_header_is_not_overridden(client):
    response = client.get("/own-csp")
    assert response.headers["content-security-policy"] == "default-src 'self'"
    assert len(response.headers.get_list("content-security-policy")) == 1
    assert response.headers["x-frame-options"] == "DENY"
