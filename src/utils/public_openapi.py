"""Public OpenAPI schema: API-user routes only.

/docs, /redoc and /openapi.json stay public so API users can read the
reference. Admin and internal operations routes are left out of that schema.
They still exist and keep their own auth checks; this only controls what the
published reference lists.

A route is left out when any of these hold:
- it depends (directly or through sub-dependencies) on an admin dependency;
- one of its tags contains "admin";
- its path is under an internal prefix (see INTERNAL_PATH_PREFIXES).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute

ADMIN_DEPENDENCY_NAMES = frozenset(
    {
        "require_admin",
        "require_admin_or_env_key",
        "require_superadmin",
        "get_admin_key",
        "require_admin_credential",
    }
)

# Internal operations surfaces. Matched against the path with any /v1 prefix removed.
INTERNAL_PATH_PREFIXES = (
    "/admin",
    "/api/admin",
    "/api/monitoring",
    "/api/provider-credits",
    "/internal",
    "/circuit-breakers",
    "/velocity-mode-status",
)

# Exact internal paths (not prefixes): the Sentry tunnel lives at POST /monitoring.
INTERNAL_EXACT_PATHS = frozenset({"/monitoring"})


def _dependency_names(dependant: Dependant) -> Iterable[str]:
    for sub in dependant.dependencies:
        call = sub.call
        name = getattr(call, "__name__", None)
        if name:
            yield name
        yield from _dependency_names(sub)


def _strip_v1(path: str) -> str:
    if path == "/v1":
        return "/"
    if path.startswith("/v1/"):
        return path[3:]
    return path


def is_public_route(route: BaseRoute) -> bool:
    """Whether a route belongs in the public API reference."""
    if not isinstance(route, APIRoute):
        # Non-API routes (static files, docs pages) are not part of the schema anyway.
        return True
    if not route.include_in_schema:
        return False

    for tag in route.tags or []:
        if "admin" in str(tag).lower():
            return False

    path = _strip_v1(route.path)
    if path in INTERNAL_EXACT_PATHS:
        return False
    for prefix in INTERNAL_PATH_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return False

    if ADMIN_DEPENDENCY_NAMES.intersection(_dependency_names(route.dependant)):
        return False

    return True


def install_public_openapi(app: FastAPI) -> Callable[[], dict[str, Any]]:
    """Replace app.openapi with a generator that lists public routes only."""

    def public_openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        app.openapi_schema = get_openapi(
            title=app.title,
            version=app.version,
            openapi_version=app.openapi_version,
            summary=app.summary,
            description=app.description,
            terms_of_service=app.terms_of_service,
            contact=app.contact,
            license_info=app.license_info,
            routes=[r for r in app.routes if is_public_route(r)],
            webhooks=app.webhooks.routes,
            tags=app.openapi_tags,
            servers=app.servers,
            separate_input_output_schemas=app.separate_input_output_schemas,
        )
        return app.openapi_schema

    app.openapi = public_openapi  # type: ignore[method-assign]
    return public_openapi
