"""Public API reference pages (/docs, /redoc) with pinned, integrity-checked assets.

FastAPI's default pages load ``swagger-ui-dist@5`` and ``redoc@2`` from jsDelivr:
floating major versions with no Subresource Integrity, on the api origin where
users paste API keys into Swagger's "Authorize" box. These pages pin exact
versions and add ``integrity`` + ``crossorigin`` so the browser refuses any
file that doesn't match the hash.

To upgrade: pick a release at least two weeks old, take the sha256 of each
file from ``https://data.jsdelivr.com/v1/packages/npm/<pkg>@<version>?structure=flat``
(the ``hash`` field is the base64 sha256), and update the constants below.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from starlette.requests import Request
from starlette.responses import HTMLResponse

SWAGGER_UI_VERSION = "5.34.1"
SWAGGER_JS_URL = (
    f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}/swagger-ui-bundle.js"
)
SWAGGER_JS_SRI = "sha256-Nu601WQLnANrHQ+FRJmvHM7rvbJgt5CgOhi+XoSI+/U="
SWAGGER_CSS_URL = (
    f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}/swagger-ui.css"
)
SWAGGER_CSS_SRI = "sha256-w8/oJIxLC4lnNgD7gpkk6vusbeS8SysG9fUkNIMHTQo="

REDOC_VERSION = "2.5.4"
REDOC_JS_URL = f"https://cdn.jsdelivr.net/npm/redoc@{REDOC_VERSION}/bundles/redoc.standalone.js"
REDOC_JS_SRI = "sha256-3K92YSvEo/vMkjqJZt7i9hRqXzLlzhtvAt1gy7+JUAs="

DOCS_PATH = "/docs"
OAUTH2_REDIRECT_PATH = "/docs/oauth2-redirect"
REDOC_PATH = "/redoc"


def _add_integrity(html: str, url: str, sri: str) -> str:
    """Add integrity/crossorigin to the tag that references ``url`` (exactly once)."""
    attr = f'"{url}"'
    if html.count(attr) != 1:
        raise RuntimeError(f"expected exactly one reference to {url} in the docs page")
    return html.replace(attr, f'{attr} integrity="{sri}" crossorigin="anonymous"')


def _html(response: HTMLResponse, *assets: tuple[str, str]) -> HTMLResponse:
    html = bytes(response.body).decode("utf-8")
    for url, sri in assets:
        html = _add_integrity(html, url, sri)
    return HTMLResponse(html)


def build_swagger_ui_html(app: FastAPI, openapi_url: str) -> HTMLResponse:
    page = get_swagger_ui_html(
        openapi_url=openapi_url,
        title=f"{app.title} - Swagger UI",
        swagger_js_url=SWAGGER_JS_URL,
        swagger_css_url=SWAGGER_CSS_URL,
        oauth2_redirect_url=OAUTH2_REDIRECT_PATH,
    )
    return _html(page, (SWAGGER_JS_URL, SWAGGER_JS_SRI), (SWAGGER_CSS_URL, SWAGGER_CSS_SRI))


def build_redoc_html(app: FastAPI, openapi_url: str) -> HTMLResponse:
    page = get_redoc_html(
        openapi_url=openapi_url,
        title=f"{app.title} - ReDoc",
        redoc_js_url=REDOC_JS_URL,
        with_google_fonts=False,
    )
    return _html(page, (REDOC_JS_URL, REDOC_JS_SRI))


def install_api_docs(app: FastAPI) -> None:
    """Serve /docs, /docs/oauth2-redirect and /redoc. Create the app with
    ``docs_url=None, redoc_url=None`` so FastAPI doesn't register its own."""

    def _openapi_url(request: Request) -> str:
        root_path = request.scope.get("root_path", "").rstrip("/")
        return root_path + (app.openapi_url or "/openapi.json")

    @app.get(DOCS_PATH, include_in_schema=False)
    async def swagger_ui_html(request: Request) -> HTMLResponse:
        return build_swagger_ui_html(app, _openapi_url(request))

    @app.get(OAUTH2_REDIRECT_PATH, include_in_schema=False)
    async def swagger_ui_redirect() -> HTMLResponse:
        return get_swagger_ui_oauth2_redirect_html()

    @app.get(REDOC_PATH, include_in_schema=False)
    async def redoc_html(request: Request) -> HTMLResponse:
        return build_redoc_html(app, _openapi_url(request))
