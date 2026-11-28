"""
Shared admission gates for inference routes.

Centralizes the abuse-control checks that should be applied uniformly across
/v1/chat/completions, /v1/images/generations, /v1/audio/* and any future
inference endpoints. Each gate is a no-op when its corresponding env flag is
disabled so behavior can be tuned without redeploying.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException

from src.config import Config
from src.services.model_resolution import index_is_empty, resolve_catalog_model_id

logger = logging.getLogger(__name__)


def _model_not_found(model_id: str) -> HTTPException:
    """400 model_not_found: the id is not in the catalog (the caller's mistake)."""
    return HTTPException(
        status_code=400,
        detail={
            "error": {
                "message": (
                    f"Model '{model_id}' does not exist. "
                    f"See GET /v1/models for available model ids."
                ),
                "type": "invalid_request_error",
                "code": "model_not_found",
            }
        },
    )


async def enforce_model_pricing_gate(
    model_id: str,
    request_id: str | None = None,
    api_key_mask: str | None = None,
) -> str:
    """
    Resolve `model_id` to a canonical catalog id and admit it, or raise.

    Returns the canonical id the caller MUST use downstream — routing and
    billing have to agree with what this gate priced, so the caller assigns
    the return value back onto the request.

    Raises:
        400 model_not_found  — no catalog model matches (the caller's mistake).
        400 model_ambiguous  — several match a bare name; we refuse to guess.
        400 model_not_priced — resolved, in catalog, deliberately unpriced.
            An unresolved id (qualified or not) gets model_not_found instead
            whenever the catalog index is populated.
        503 pricing_not_configured — resolved FROM THE CATALOG, high-value,
            pricing MISSING. Ours to fix, and the only branch that should
            page anyone. An id the catalog never knew gets model_not_found
            instead: a typo must not page us or look retryable to an SDK.
    """
    if not Config.REQUIRE_MODEL_PRICING:
        return model_id

    # Lazy import to avoid pulling pricing into modules that never call this.
    import asyncio

    from src.services.pricing import model_has_pricing

    # Callers send vendor-native ids (`claude-sonnet-4-6`) as well as
    # fully-qualified ones. Resolve first so the rest of this gate — and
    # everything downstream — works on one canonical string.
    # Off the event loop: a cold resolution index is built from the catalog
    # cache (2.4 s measured in production on 2026-10-27).
    resolution = await asyncio.to_thread(resolve_catalog_model_id, model_id)
    if resolution.canonical_id is None:
        if resolution.matched_by == "ambiguous":
            listed = ", ".join(f"'{c}'" for c in resolution.candidates)
            logger.info(
                "Rejected ambiguous model (request_id=%s, model=%s, candidates=%s)",
                request_id,
                model_id,
                list(resolution.candidates),
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "error": {
                        "message": (
                            f"Model '{model_id}' matches more than one model in the "
                            f"catalog ({listed}). Send the fully-qualified id."
                        ),
                        "type": "invalid_request_error",
                        "code": "model_ambiguous",
                    }
                },
            )
        # Unresolved. Only a BARE name checked against a POPULATED index is
        # real evidence the model doesn't exist. A fully-qualified id keeps its
        # pre-resolution treatment (the pricing checks below decide), and a cold
        # or unreachable catalog falls through for every id — otherwise a cache
        # outage would answer "that model does not exist" to the entire API.
        if "/" in model_id or await asyncio.to_thread(index_is_empty):
            resolved = model_id
        else:
            logger.info(
                "Rejected unknown model (request_id=%s, model=%s, key=%s)",
                request_id,
                model_id,
                api_key_mask,
            )
            raise _model_not_found(model_id)
        resolved_from_catalog = False
    else:
        resolved = resolution.canonical_id
        resolved_from_catalog = True

    # Free models legitimately have no/zero pricing — exempt them so the
    # zero-price rejection in model_has_pricing only blocks PAID models whose
    # price is missing or zero (which would otherwise be served at a loss).
    # Covers both the `:free` suffix convention and the DB `is_free` flag.
    try:
        from src.services.cache.model_capabilities_cache import is_free_model

        if await asyncio.to_thread(is_free_model, resolved):
            return resolved
    except Exception:  # noqa: BLE001 - free-check is best-effort; fall through on any error
        pass

    try:
        has_pricing = await asyncio.to_thread(model_has_pricing, resolved)
    except ValueError as e:
        logger.error(
            "Rejected high-value unpriced request (request_id=%s, model=%s, "
            "resolved=%s, key=%s): %s",
            request_id,
            model_id,
            resolved,
            api_key_mask,
            e,
        )
        # Only a model the CATALOG knows can be "priced wrong" — that is ours
        # to fix and pages someone. An id the index never knew reaching this
        # branch is a caller typo that happened to match a high-value family
        # pattern, and 503 tells their SDK to retry it forever. Measured in
        # production 2026-09-09: `anthropic/claude-sonnet-4-5` -> 503 while the
        # identical bare `claude-sonnet-4-5` -> 400.
        if not resolved_from_catalog and not await asyncio.to_thread(index_is_empty):
            raise _model_not_found(model_id)
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "message": f"Pricing for model '{resolved}' is not configured. Please contact support.",
                    "type": "service_unavailable",
                    "code": "pricing_not_configured",
                }
            },
        )

    if not has_pricing:
        # An id the populated catalog index never knew is a caller typo, not a
        # catalog model we chose not to price: answer model_not_found, as the
        # docs promise. model_not_priced stays for ids the catalog does list.
        if not resolved_from_catalog and not await asyncio.to_thread(index_is_empty):
            logger.info(
                "Rejected unknown qualified model (request_id=%s, model=%s, key=%s)",
                request_id,
                model_id,
                api_key_mask,
            )
            raise _model_not_found(model_id)
        logger.warning(
            "Rejected unpriced model request (request_id=%s, model=%s, " "resolved=%s, key=%s)",
            request_id,
            model_id,
            resolved,
            api_key_mask,
        )
        raise HTTPException(
            status_code=400,
            detail={
                "error": {
                    "message": f"Model '{resolved}' is not available for inference (no pricing configured).",
                    "type": "invalid_request_error",
                    "code": "model_not_priced",
                }
            },
        )

    return resolved


def enforce_subscription_status_gate(
    user: dict[str, Any] | None,
    request_id: str | None = None,
) -> None:
    """
    Raise HTTPException 403 if user.subscription_status is in BLOCKED_SUBSCRIPTION_STATUSES.

    Handles None user (returns silently — caller is responsible for auth gating)
    and normalizes the DB value (lowercase + strip).
    """
    if not user:
        return
    raw = user.get("subscription_status")
    if not raw:
        return
    sub_status = str(raw).strip().lower()
    if sub_status in Config.BLOCKED_SUBSCRIPTION_STATUSES:
        # Payment-lapse statuses (canceled, past_due, ...) must not lock out
        # prepaid balances: purchased credits are retained on cancellation and
        # were already paid for. Only hard-blocked abuse statuses (bot,
        # suspended) block regardless of balance.
        if sub_status not in Config.HARD_BLOCKED_SUBSCRIPTION_STATUSES:
            purchased = float(user.get("purchased_credits") or 0)
            legacy = float(user.get("credits") or 0)
            allowance = float(user.get("subscription_allowance") or 0)
            has_prepaid_balance = purchased > 0 or (
                allowance == 0 and purchased == 0 and legacy > 0
            )
            if has_prepaid_balance:
                logger.info(
                    "Allowing request from lapsed-subscription user with prepaid credits "
                    "(request_id=%s, user_id=%s, subscription_status=%s)",
                    request_id,
                    user.get("id"),
                    sub_status,
                )
                return
        logger.warning(
            "Blocking request (request_id=%s, user_id=%s, subscription_status=%s)",
            request_id,
            user.get("id"),
            sub_status,
        )
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "message": (
                        f"Your account ({sub_status}) is not permitted to make API calls. "
                        f"Please contact support or renew your subscription."
                    ),
                    "type": "permission_error",
                    "code": f"subscription_{sub_status}",
                }
            },
        )


def enforce_anonymous_gate(
    is_anonymous: bool,
    request_id: str | None = None,
    model_id: str | None = None,
) -> None:
    """
    Raise HTTPException 401 if anonymous requests are disabled and this request is anonymous.
    """
    if not is_anonymous:
        return
    if Config.ANONYMOUS_ENABLED:
        return
    logger.warning(
        "Rejected anonymous request (request_id=%s, model=%s)",
        request_id,
        model_id,
    )
    raise HTTPException(
        status_code=401,
        detail={
            "error": {
                "message": "Authentication required. Provide a valid API key in the Authorization header.",
                "type": "authentication_error",
                "code": "missing_api_key",
            }
        },
    )


def enforce_community_auth_gate(
    is_anonymous: bool,
    model_id: str | None,
    request_id: str | None = None,
) -> None:
    """
    Raise HTTPException 403 if an anonymous caller requests a community/<model>
    (gatewayz-backend#2262 #2265, M4 spec §1).

    Community nodes are an elevated-trust, non-contractual party (the operator
    sees prompt content by construction) -- the model id prefix is the
    client's *explicit* consent to that trade-off, which an anonymous caller
    (no account, no accountability) cannot meaningfully give. It also has a
    practical consequence: without an authenticated request there is no
    reliable billing_ref-keyed accounting trail, so a community node would do
    unpaid, unattributable work. This runs independently of
    ``enforce_anonymous_gate`` (which only gates on ``Config.ANONYMOUS_ENABLED``
    being off) -- community is blocked for anonymous callers regardless of
    that flag.
    """
    if not is_anonymous:
        return
    if not model_id or not model_id.startswith("community/"):
        return
    logger.warning(
        "Rejected anonymous request for community model (request_id=%s, model=%s)",
        request_id,
        model_id,
    )
    raise HTTPException(
        status_code=403,
        detail={
            "error": {
                "message": (
                    "Community-provided models require an authenticated request. "
                    "Provide a valid API key in the Authorization header."
                ),
                "type": "permission_error",
                "code": "community_requires_auth",
            }
        },
    )
