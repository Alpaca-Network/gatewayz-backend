"""
Error Handler Utilities

Utilities for converting exceptions to detailed error responses.
Integrates with FastAPI's exception handling system.

Usage:
    from src.utils.error_handlers import detailed_http_exception_handler

    # In main.py
    app.add_exception_handler(HTTPException, detailed_http_exception_handler)
"""

import http
import logging
import re
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from src.schemas.errors import ErrorResponse
from src.utils.errors import PROVIDER_CAPACITY_DETAIL_RE, DetailedErrorFactory

# Placeholder used when an HTTPException carried no detail of its own.
_NO_DETAIL = "An error occurred"

# The WORD ip, not the letters. "privileges", "recipient" and "description" all
# contain the substring and none of them is an IP restriction.
_IP_RESTRICTION_RE = re.compile(r"\bip\b|\bip[- ]?address\b|ip allowlist|ip restrict", re.I)


def _stated_reason(detail: str, status_code: int) -> str | None:
    """The cause a route actually named, or None if it named none.

    Starlette fills a detail-less HTTPException with the status phrase, so
    "Service Unavailable" means the route said nothing -- not that it
    diagnosed something.
    """
    stated = (detail or "").strip()
    if not stated or stated == _NO_DETAIL:
        return None
    try:
        if stated.casefold() == http.HTTPStatus(status_code).phrase.casefold():
            return None
    except ValueError:  # not a standard status code
        pass
    return stated


logger = logging.getLogger(__name__)


async def detailed_http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """
    Convert HTTPException to detailed error response.

    This handler checks if the exception already contains a detailed error
    (in the expected format), and if not, maps it to a detailed error.

    Args:
        request: FastAPI Request object
        exc: HTTPException to convert

    Returns:
        JSONResponse with detailed error

    Usage:
        app.add_exception_handler(HTTPException, detailed_http_exception_handler)
    """
    # Extract request_id from request state if available
    request_id = getattr(request.state, "request_id", None)

    # Check if detail is already a detailed error response
    if isinstance(exc.detail, dict):
        if "error" in exc.detail:
            # Already a detailed error - return as-is
            return JSONResponse(
                status_code=exc.status_code,
                content=exc.detail,
                headers=exc.headers or {},
            )

    # Convert simple HTTPException to detailed format
    error_response = _map_http_exception_to_detailed_error(
        exc, request_id=request_id, request=request
    )

    return JSONResponse(
        status_code=exc.status_code,
        content=error_response.dict(exclude_none=True),
        headers=exc.headers or {},
    )


def _map_http_exception_to_detailed_error(
    exc: HTTPException,
    request_id: str | None = None,
    request: Request | None = None,
) -> ErrorResponse:
    """
    Map HTTPException to detailed error response.

    Analyzes the status code and detail message to determine the
    appropriate detailed error type.

    Args:
        exc: HTTPException to map
        request_id: Optional request ID
        request: Optional FastAPI Request object

    Returns:
        ErrorResponse with detailed error information
    """
    status_code = exc.status_code
    detail = str(exc.detail) if exc.detail else _NO_DETAIL

    # Extract endpoint info from request if available
    endpoint = None
    if request:
        endpoint = f"{request.method} {request.url.path}"

    # Map based on status code and detail content
    if status_code == 400:
        # Bad request - check detail for specific error type
        detail_lower = detail.lower()

        if "missing" in detail_lower and "required" in detail_lower:
            # Try to extract field name
            field_name = _extract_field_name(detail)
            return DetailedErrorFactory.missing_required_field(
                field_name=field_name or "unknown",
                endpoint=endpoint,
                request_id=request_id,
            )
        elif "empty" in detail_lower and "messages" in detail_lower:
            return DetailedErrorFactory.empty_messages_array(request_id=request_id)
        else:
            # Generic bad request - use invalid_parameter
            return DetailedErrorFactory.invalid_parameter(
                parameter_name="request",
                parameter_value=detail,
                request_id=request_id,
            )

    elif status_code == 401:
        # Unauthorized - invalid API key
        return DetailedErrorFactory.invalid_api_key(
            reason=detail if detail != "Invalid API key or unauthorized access" else None,
            request_id=request_id,
        )

    elif status_code == 402:
        # Our provider account is out of credit (map_provider_error's 402 arm).
        # Not the caller's balance: answer with the provider-budget envelope and
        # its notify_admins hint instead of "insufficient credits".
        capacity = PROVIDER_CAPACITY_DETAIL_RE.match(detail)
        if capacity:
            return DetailedErrorFactory.provider_out_of_credit(
                provider=capacity.group("provider"),
                model=capacity.group("model"),
                request_id=request_id,
            )
        # Payment required - insufficient credits
        # SECURITY: Do not extract or expose credit amounts in the response.
        # The factory now produces sanitized messages without dollar amounts.
        return DetailedErrorFactory.insufficient_credits(
            current_credits=0.0,
            required_credits=0.0,
            request_id=request_id,
        )

    elif status_code == 403:
        # Forbidden - check detail for specific error type
        detail_lower = detail.lower()

        if "trial" in detail_lower and "expired" in detail_lower:
            return DetailedErrorFactory.trial_expired(request_id=request_id)
        elif "plan" in detail_lower and "limit" in detail_lower:
            return DetailedErrorFactory.plan_limit_reached(reason=detail, request_id=request_id)
        elif _IP_RESTRICTION_RE.search(detail_lower):
            # Was `"ip" in detail_lower` -- a bare substring scan, so any
            # forbidden message containing those two letters anywhere
            # ("recipient", "description", "multiple") was reported to the
            # caller as an IP restriction. Require the word, not the letters.
            ip = _extract_ip_address(detail)
            return DetailedErrorFactory.ip_restricted(
                ip_address=ip or "unknown", request_id=request_id
            )
        else:
            # A 403 we cannot classify is about WHO the caller is, not what
            # they have paid for.
            #
            # This arm used to return plan_limit_reached, so "Administrator
            # privileges required" reached the caller as "You have reached your
            # plan's usage limit. Please upgrade your plan or wait for the limit
            # to reset." No plan grants admin and no waiting confers it -- that
            # advice sends somebody to buy an upgrade to fix a permissions
            # problem. Measured against production 2026-09-30.
            return DetailedErrorFactory.insufficient_permissions(
                reason=detail, request_id=request_id
            )

    elif status_code == 404:
        # Not found - check if it's a model error
        detail_lower = detail.lower()

        if "model" in detail_lower:
            # Extract model ID from detail
            model_id = _extract_model_id(detail)
            return DetailedErrorFactory.model_not_found(
                model_id=model_id or "unknown", request_id=request_id
            )
        else:
            # Generic not found
            return DetailedErrorFactory.model_not_found(model_id="resource", request_id=request_id)

    elif status_code == 429:
        # Rate limit exceeded
        # Try to extract retry_after from detail or headers
        retry_after = None
        if exc.headers and "Retry-After" in exc.headers:
            try:
                retry_after = int(exc.headers["Retry-After"])
            except ValueError:
                pass

        if "plan limit" in detail.lower():
            return DetailedErrorFactory.plan_limit_reached(reason=detail, request_id=request_id)

        # Name the limit that was hit. Every 429 used to say "request_rate",
        # whatever the cause (an upstream provider's limit, a per-minute token
        # limit, a concurrency cap), so callers could not tell what to change.
        error = DetailedErrorFactory.rate_limit_exceeded(
            limit_type=_classify_rate_limit(detail),
            retry_after=retry_after,
            request_id=request_id,
        )
        if detail and detail != _NO_DETAIL:
            error.error.detail = detail[:300]
        return error

    elif status_code in [502, 503, 504]:
        # Provider or service errors
        detail_lower = detail.lower()

        if "provider" in detail_lower or "upstream" in detail_lower:
            # Provider error
            provider, model = _extract_provider_and_model(detail)
            return DetailedErrorFactory.provider_error(
                provider=provider or "unknown",
                model=model or "unknown",
                provider_message=detail,
                status_code=status_code,
                request_id=request_id,
            )
        elif status_code == 503:
            # Keep the reason the route gave. These details are written by us,
            # not copied from an upstream body (that case is the `provider` /
            # `upstream` branch above, which is already sanitized), so passing
            # one through leaks nothing -- while discarding it turned
            # "USAGE_SIGNING_KEY is not set" into "high load, try again
            # shortly" and hid a one-variable fix behind a claim about traffic.
            # A bare 503 keeps the generic message rather than starting to
            # claim a config problem it knows nothing about. Two shapes count
            # as "named nothing": our sentinel above, and Starlette's default,
            # which fills `detail` with the status phrase ("Service
            # Unavailable") whenever a route raises HTTPException(503) alone.
            return DetailedErrorFactory.service_unavailable(
                request_id=request_id,
                reason=_stated_reason(detail, status_code),
            )
        else:
            # Generic provider error
            return DetailedErrorFactory.provider_error(
                provider="unknown",
                model="unknown",
                provider_message=detail,
                status_code=status_code,
                request_id=request_id,
            )

    elif status_code >= 500:
        # Internal server error
        return DetailedErrorFactory.internal_error(
            operation="request_processing",
            request_id=request_id,
        )

    else:
        # Fallback for unknown status codes
        return DetailedErrorFactory.internal_error(
            operation="request_processing",
            request_id=request_id,
        )


def _extract_field_name(detail: str) -> str | None:
    """Extract field name from error detail message."""
    # Common patterns: "Missing required field: 'field_name'"
    import re

    patterns = [
        r"field[:\s]+['\"]([^'\"]+)['\"]",
        r"['\"]([^'\"]+)['\"].*required",
        r"missing[:\s]+['\"]([^'\"]+)['\"]",
    ]

    for pattern in patterns:
        match = re.search(pattern, detail, re.IGNORECASE)
        if match:
            return match.group(1)

    return None


def _extract_credit_amounts(detail: str) -> tuple[float | None, float | None]:
    """Extract current and required credit amounts from detail message."""
    import re

    # Pattern: "Required: $2.00, Current: $0.50"
    pattern = r"Required:\s*\$?([\d.]+).*Current:\s*\$?([\d.]+)"
    match = re.search(pattern, detail, re.IGNORECASE)

    if match:
        try:
            required = float(match.group(1))
            current = float(match.group(2))
            return current, required
        except ValueError:
            pass

    # Alternative pattern: "Insufficient credits. Current: $0.50, Required: $2.00"
    pattern2 = r"Current:\s*\$?([\d.]+).*Required:\s*\$?([\d.]+)"
    match2 = re.search(pattern2, detail, re.IGNORECASE)

    if match2:
        try:
            current = float(match2.group(1))
            required = float(match2.group(2))
            return current, required
        except ValueError:
            pass

    return None, None


# (substring in the lowercased detail, limit type), checked in order.
_RATE_LIMIT_KINDS = (
    ("upstream", "provider_rate_limit"),
    ("provider", "provider_rate_limit"),
    ("congestion", "provider_rate_limit"),
    ("concurren", "concurrent_requests"),
    ("minute token", "tokens_per_minute"),
    ("tokens per minute", "tokens_per_minute"),
    ("minute request", "requests_per_minute"),
    ("requests per minute", "requests_per_minute"),
    ("trial", "trial_limit"),
    ("anonymous", "anonymous_limit"),
    ("daily", "daily_limit"),
    ("monthly", "monthly_limit"),
)


def _classify_rate_limit(detail: str) -> str:
    """The kind of limit a 429's detail describes; "request_rate" if unknown."""
    lowered = (detail or "").lower()
    for needle, kind in _RATE_LIMIT_KINDS:
        if needle in lowered:
            return kind
    return "request_rate"


def _extract_model_id(detail: str) -> str | None:
    """Extract model ID from error detail message."""
    import re

    # Common patterns: "Model 'gpt-4' not found", "Model: gpt-4"
    patterns = [
        r"[Mm]odel[:\s]+['\"]([^'\"]+)['\"]",
        r"['\"]([^'\"]+)['\"].*not found",
    ]

    for pattern in patterns:
        match = re.search(pattern, detail)
        if match:
            return match.group(1)

    return None


def _extract_ip_address(detail: str) -> str | None:
    """Extract IP address from error detail message."""
    import re

    # Pattern for IPv4: xxx.xxx.xxx.xxx
    pattern = r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b"
    match = re.search(pattern, detail)

    if match:
        return match.group(1)

    return None


def _extract_provider_and_model(detail: str) -> tuple[str | None, str | None]:
    """Extract provider and model from error detail message."""
    import re

    provider = None
    model = None

    # Pattern for provider: "Provider 'openrouter' failed"
    provider_pattern = r"[Pp]rovider[:\s]+['\"]([^'\"]+)['\"]"
    provider_match = re.search(provider_pattern, detail)
    if provider_match:
        provider = provider_match.group(1)

    # Pattern for model
    model_pattern = r"[Mm]odel[:\s]+['\"]([^'\"]+)['\"]"
    model_match = re.search(model_pattern, detail)
    if model_match:
        model = model_match.group(1)

    return provider, model


def create_error_response_dict(
    error_response: ErrorResponse,
    include_request_id_header: bool = True,
) -> tuple[dict[str, Any], dict[str, str] | None]:
    """
    Convert ErrorResponse to dict and optional headers.

    Args:
        error_response: ErrorResponse to convert
        include_request_id_header: Whether to include X-Request-ID header

    Returns:
        Tuple of (response_dict, headers)
    """
    response_dict = error_response.dict(exclude_none=True)

    headers = None
    if include_request_id_header:
        headers = {"X-Request-ID": error_response.error.request_id}

        # Add Retry-After header if present in context
        if error_response.error.context and error_response.error.context.retry_after:
            headers["Retry-After"] = str(error_response.error.context.retry_after)

    return response_dict, headers


def raise_detailed_error(error_response: ErrorResponse) -> None:
    """
    Raise an HTTPException with detailed error response.

    Args:
        error_response: ErrorResponse to raise

    Raises:
        HTTPException with detailed error

    Usage:
        error = DetailedErrorFactory.model_not_found("gpt-5")
        raise_detailed_error(error)
    """
    response_dict, headers = create_error_response_dict(error_response)

    raise HTTPException(
        status_code=error_response.error.status,
        detail=response_dict,
        headers=headers,
    )


# ============================================================================
# Request validation (422) and framework-level errors (unknown route 404, 405)
#
# FastAPI's defaults answer these with {"detail": ...}, a different shape from
# every other error the API returns. These handlers use the same envelope as
# the rest of the API and as OpenAI: {"error": {"message", "type", "code", ...}}
# with lowercase string codes, so one error parser works everywhere. Status
# codes are unchanged (422 stays 422, 404 stays 404).
# ============================================================================

API_REFERENCE_URL = "https://docs.gatewayz.ai/endpoints"
ERRORS_REFERENCE_URL = "https://docs.gatewayz.ai/errors"

# Body/query/path prefixes FastAPI puts at the front of a validation `loc`.
_LOC_SOURCES = frozenset({"body", "query", "path", "header", "cookie"})


def _error_envelope(
    *,
    status_code: int,
    message: str,
    code: str,
    error_type: str = "invalid_request_error",
    param: str | None = None,
    request_id: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    error: dict[str, Any] = {
        "message": message,
        "type": error_type,
        "code": code,
        "param": param,
        "status": status_code,
    }
    if request_id:
        error["request_id"] = request_id
    error.update({k: v for k, v in extra.items() if v is not None})
    return {"error": error}


def _validation_param(loc: tuple | list) -> str | None:
    parts = [str(p) for p in loc if not (isinstance(p, str) and p in _LOC_SOURCES)]
    return ".".join(parts) or None


def _public_validation_errors(errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """loc/msg/type only: never echo `input` or `ctx`, which can carry the
    caller's own values (prompts, keys) back into logs and proxies."""
    public = []
    for err in errors[:20]:
        public.append(
            {
                "loc": [p for p in err.get("loc", ()) if isinstance(p, str | int)],
                "msg": str(err.get("msg", ""))[:300],
                "type": str(err.get("type", "")),
            }
        )
    return public


async def request_validation_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """422 for a body/query/path that fails validation, in the API's error envelope."""
    raw_errors = list(getattr(exc, "errors", lambda: [])())
    errors = _public_validation_errors(raw_errors)
    invalid_json = any(e["type"] == "json_invalid" for e in errors)
    first = errors[0] if errors else {}
    param = None if invalid_json else _validation_param(first.get("loc", ()))

    if invalid_json:
        message = "The request body is not valid JSON."
        code = "invalid_json"
    elif first:
        where = f"'{param}'" if param else "request"
        message = f"Invalid {where}: {first.get('msg', 'invalid value')}"
        if len(errors) > 1:
            message += f" (and {len(errors) - 1} more)"
        code = "invalid_request"
    else:
        message = "The request is invalid."
        code = "invalid_request"

    return JSONResponse(
        status_code=422,
        content=_error_envelope(
            status_code=422,
            message=message,
            code=code,
            param=param,
            request_id=getattr(request.state, "request_id", None),
            errors=errors or None,
            docs_url=ERRORS_REFERENCE_URL,
        ),
    )


async def framework_http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Starlette-level HTTP errors (no route matched, wrong method, ...).

    Route code raises fastapi.HTTPException, which detailed_http_exception_handler
    handles; this one only sees errors raised by the framework itself.
    """
    status_code = int(getattr(exc, "status_code", 500))
    headers = dict(getattr(exc, "headers", None) or {})
    request_id = getattr(request.state, "request_id", None)
    path = request.url.path[:200]
    endpoint = f"{request.method} {path}"

    if status_code == 404:
        message = f"Unknown endpoint: {endpoint}. See {API_REFERENCE_URL} for the API reference."
        code = "not_found"
    elif status_code == 405:
        message = f"Method {request.method} is not allowed on {path}."
        code = "method_not_allowed"
    else:
        try:
            phrase = http.HTTPStatus(status_code).phrase
        except ValueError:
            phrase = "Error"
        detail = getattr(exc, "detail", None)
        message = detail if isinstance(detail, str) and detail else phrase
        code = re.sub(r"[^a-z0-9]+", "_", phrase.lower()).strip("_") or "error"

    return JSONResponse(
        status_code=status_code,
        content=_error_envelope(
            status_code=status_code,
            message=message,
            code=code,
            error_type="invalid_request_error" if status_code < 500 else "api_error",
            request_id=request_id,
        ),
        headers=headers or None,
    )
