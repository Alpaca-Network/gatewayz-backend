"""The public API reference lists API-user routes only.

/docs and /openapi.json stay reachable without auth so API users can read the
reference, but admin and internal operations routes are left out of it.
"""

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from src.security.deps import require_admin, require_admin_or_env_key, require_superadmin
from src.utils.public_openapi import install_public_openapi, is_public_route


@pytest.fixture(scope="module")
def full_app():
    from src.main import create_app

    return create_app()


@pytest.fixture(scope="module")
def schema(full_app):
    return TestClient(full_app).get("/openapi.json").json()


def test_docs_and_schema_stay_public(full_app):
    client = TestClient(full_app)
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/docs").status_code == 200


def test_core_api_routes_are_listed(schema):
    paths = schema["paths"]
    for p in ("/v1/chat/completions", "/v1/messages", "/v1/models", "/v1/embeddings"):
        assert p in paths, p


def test_no_admin_or_internal_paths_listed(schema):
    for path, ops in schema["paths"].items():
        bare = path[3:] if path.startswith("/v1/") else path
        assert not bare.startswith(("/admin", "/api/admin", "/api/monitoring")), path
        assert not bare.startswith(("/circuit-breakers", "/api/provider-credits")), path
        assert bare != "/monitoring", path
        for op in ops.values():
            tags = [t.lower() for t in op.get("tags", [])]
            assert not any("admin" in t for t in tags), (path, tags)


def test_admin_dependency_routes_not_listed(schema):
    paths = schema["paths"]
    # Admin-only routes that do not live under /admin.
    for p in ("/credits/add", "/analytics/transactions", "/providers/", "/catalog/models-db/"):
        assert p not in paths, p
    for p in ("/availability/monitoring/start", "/health/monitoring/status"):
        assert p not in paths, p


def test_hidden_routes_still_registered(full_app):
    registered = {getattr(r, "path", None) for r in full_app.routes}
    assert "/credits/add" in registered
    assert "/availability/monitoring/start" in registered


def _route(app: FastAPI, path: str):
    return next(r for r in app.routes if getattr(r, "path", None) == path)


def test_filter_rules_on_a_small_app():
    app = FastAPI()
    v1 = APIRouter(prefix="/v1")

    @v1.get("/thing")
    async def thing():
        return {}

    @v1.get("/admin/x")
    async def admin_x():
        return {}

    app.include_router(v1)

    @app.get("/ops/a", dependencies=[Depends(require_admin)])
    async def ops_a():
        return {}

    @app.get("/ops/b")
    async def ops_b(_u: dict = Depends(require_admin_or_env_key)):
        return {}

    @app.get("/ops/c")
    async def ops_c(_u: dict = Depends(require_superadmin)):
        return {}

    @app.get("/ops/d", tags=["Admin - Something"])
    async def ops_d():
        return {}

    @app.post("/monitoring")
    async def tunnel():
        return {}

    @app.get("/monitoring-like")
    async def monitoring_like():
        return {}

    assert is_public_route(_route(app, "/v1/thing"))
    assert is_public_route(_route(app, "/monitoring-like"))
    for p in ("/v1/admin/x", "/ops/a", "/ops/b", "/ops/c", "/ops/d", "/monitoring"):
        assert not is_public_route(_route(app, p)), p

    install_public_openapi(app)
    listed = set(TestClient(app).get("/openapi.json").json()["paths"])
    assert listed == {"/v1/thing", "/monitoring-like"}
