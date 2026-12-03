from __future__ import annotations

import asyncio
import json
import logging
import re

import httpx
from fastapi import HTTPException

from src.services.provider_alerting import alert_provider_auth_failure
from src.utils.errors import is_provider_budget_error, sanitize_provider_error_for_user

logger = logging.getLogger(__name__)
# OpenAI Python SDK raises its own exception hierarchy which we need to
# translate into HTTP responses. Make these imports optional so the module
# still loads if the dependency is absent (e.g. in minimal test environments).
try:  # pragma: no cover - import guard
    from openai import (
        APIConnectionError,
        APIStatusError,
        APITimeoutError,
        AuthenticationError,
        BadRequestError,
        NotFoundError,
        OpenAIError,
        PermissionDeniedError,
        RateLimitError,
    )
except ImportError:  # pragma: no cover - handled gracefully below
    APIConnectionError = APITimeoutError = APIStatusError = AuthenticationError = None
    BadRequestError = NotFoundError = OpenAIError = PermissionDeniedError = RateLimitError = None

# Cerebras SDK has its own exception hierarchy separate from OpenAI's.
# Import these to properly handle Cerebras-specific errors.
try:  # pragma: no cover - import guard
    from cerebras.cloud.sdk import APIConnectionError as CerebrasAPIConnectionError
    from cerebras.cloud.sdk import APIStatusError as CerebrasAPIStatusError
    from cerebras.cloud.sdk import AuthenticationError as CerebrasAuthenticationError
    from cerebras.cloud.sdk import BadRequestError as CerebrasBadRequestError
    from cerebras.cloud.sdk import NotFoundError as CerebrasNotFoundError
    from cerebras.cloud.sdk import PermissionDeniedError as CerebrasPermissionDeniedError
    from cerebras.cloud.sdk import RateLimitError as CerebrasRateLimitError
except ImportError:  # pragma: no cover - handled gracefully below
    CerebrasAPIConnectionError = CerebrasAPIStatusError = CerebrasAuthenticationError = None
    CerebrasBadRequestError = CerebrasNotFoundError = CerebrasPermissionDeniedError = None
    CerebrasRateLimitError = None

FALLBACK_PROVIDER_PRIORITY: tuple[str, ...] = (
    "openai",  # Native OpenAI - try first for openai/* models
    "anthropic",  # Native Anthropic - try first for anthropic/* models
    "google-vertex",
    "openrouter",  # Primary router / fallback for OpenAI/Anthropic models
    "cerebras",
    "featherless",
    "alibaba",
    "fireworks",
    "together",
)


def _get_failover_priority() -> tuple[str, ...]:
    """Get failover priority from DB, falling back to hardcoded tuple.

    Only includes providers allowed by ENABLED_PROVIDERS.
    """
    from src.utils.provider_filter import is_provider_enabled

    try:
        from src.services.gateway_registry import get_gateway_registry

        registry = get_gateway_registry()
        prioritized = [
            (entry["failover_priority"], slug)
            for slug, entry in registry.items()
            if entry.get("failover_priority") is not None
        ]
        if prioritized:
            prioritized.sort()
            return tuple(slug for _, slug in prioritized if is_provider_enabled(slug))
    except Exception as exc:
        logger.warning("Failed to load failover priority from DB: %s", exc)
    return tuple(p for p in FALLBACK_PROVIDER_PRIORITY if is_provider_enabled(p))


# DEPRECATED: production code now uses _get_failover_priority() for eligibility.
# Kept for backward-compat with existing tests; will be removed in a follow-up.
FALLBACK_ELIGIBLE_PROVIDERS = set(FALLBACK_PROVIDER_PRIORITY)
# Include 402 (Payment Required) to allow failover when provider credits are exhausted
FAILOVER_STATUS_CODES = {401, 402, 403, 404, 502, 503, 504}


def _upstream_error_message(exc: Exception) -> str:
    """The provider's own error text, without the SDK's wrapping.

    OpenAI-compatible SDK errors keep the parsed body in ``exc.body``; its
    ``error.message`` is the sentence the caller needs ("Unsupported parameter:
    'logprobs' is not supported with this model."). ``str(exc)`` instead gives
    "Error code: 400 - {'error': {...}}", a Python dict dump.
    """
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        inner = body.get("error") if isinstance(body.get("error"), dict) else body
        message = inner.get("message") if isinstance(inner, dict) else None
        if isinstance(message, str) and message.strip():
            return message.strip()
    return getattr(exc, "message", None) or str(exc)


class ProviderRejectedRequest(HTTPException):
    """The provider answered that the request itself is invalid (upstream 400).

    Not a provider failure: another provider would reject the same request, or,
    worse, answer with its own "model not found", which then replaced the real
    reason in the response (production 2026-11-26: every GPT-5 request with a
    parameter OpenAI rejects came back as "Model 'openai/gpt-5.5' not found").
    Failover must stop on it and circuit breakers must not count it.
    """


class UpstreamCredentialRejected(HTTPException):
    """map_provider_error's answer when the upstream rejected a credential (401/403).

    Still a 401 for every existing caller; the subclass only lets the request
    path tell "the provider refused the key" apart from any other 401 without
    parsing the detail text.
    """


PROVIDER_CREDENTIALS_UNAVAILABLE_MESSAGE = (
    "This model is temporarily unavailable: the upstream provider rejected Gatewayz's "
    "credentials. The team has been alerted; please retry later or use a different model."
)


class ProviderCredentialsUnavailable(HTTPException):
    """503 provider_unavailable: a provider rejected Gatewayz's OWN key.

    Production 2026-12-01: Anthropic rejected our key with 401, failover moved
    on to OpenRouter, OpenRouter answered 404 for the same id, and the caller
    was told ``400 Model 'anthropic/claude-haiku-4-5-20251001' not found`` --
    for a model that is in the catalog. This type is what the caller gets
    instead, and what select_failover_error keeps when a later attempt only
    says "not found".
    """


def provider_credentials_unavailable(provider: str, model: str) -> ProviderCredentialsUnavailable:
    """The caller-facing 503 for a rejected platform key, plus the ops alert.

    The alert is queued on a background thread (provider_auth_alerts); building
    this exception never waits on it. Nothing from the upstream body is put in
    the response or the alert: provider error bodies quote key fragments.
    """
    try:
        from src.services.provider_auth_alerts import report_provider_auth_failed

        report_provider_auth_failed(provider, model)
    except Exception:  # noqa: BLE001 - alerting must never change the response
        logger.warning("provider_auth_failed alert could not be queued", exc_info=True)
    return ProviderCredentialsUnavailable(
        status_code=503,
        detail={
            "error": {
                "message": PROVIDER_CREDENTIALS_UNAVAILABLE_MESSAGE,
                "type": "api_error",
                "code": "provider_unavailable",
                "status": 503,
            }
        },
    )


def is_model_not_found_error(exc: BaseException | None) -> bool:
    """True for an attempt that failed only because the provider lacks the model id.

    Covers map_provider_error's 404 and ChatHandler's 400 model_not_found
    envelope (it turns an upstream 404 into a 400).
    """
    if not isinstance(exc, HTTPException):
        return False
    if exc.status_code == 404:
        return True
    detail = exc.detail
    if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
        code = str(detail["error"].get("code") or "").lower()
        return code == "model_not_found"
    return False


def select_failover_error(errors: list[HTTPException]) -> HTTPException | None:
    """The error to report once every provider attempt has failed.

    The last attempt's error, unless it only says "model not found" while an
    earlier provider failed for a different reason. The model passed the catalog
    gates before any provider was tried, so a fallback that does not carry the
    id says nothing about whether it exists. A rejected platform key wins over
    other earlier failures because it is the one that needs a human.
    """
    errors = [e for e in errors if isinstance(e, HTTPException)]
    if not errors:
        return None
    final = errors[-1]
    if not is_model_not_found_error(final):
        return final
    earlier = [e for e in errors[:-1] if not is_model_not_found_error(e)]
    if not earlier:
        return final
    for exc in earlier:
        if isinstance(exc, ProviderCredentialsUnavailable):
            return exc
    return earlier[0]


_OPENROUTER_SUFFIX_LOCKS = {"exacto", "free", "extended"}
_OPENROUTER_ONLY_PREFIX_LOCKS = ("openrouter/",)  # Models that can ONLY use OpenRouter
# Models that should try native provider first, then OpenRouter as fallback.
# Bare-name prefixes ("gpt-", "claude-") are listed alongside org-prefixed variants so
# routing works correctly even when the alias cache is empty (e.g. DB unavailable at
# startup) and apply_model_alias cannot expand "gpt-4" → "openai/gpt-4".
_NATIVE_PROVIDER_PREFIXES = {
    "openai/": ("openai", "openrouter"),  # OpenAI models: try openai first, then openrouter
    "gpt-": ("openai", "openrouter"),  # bare OpenAI names (gpt-4, gpt-4o, gpt-3.5-turbo, …)
    "anthropic/": ("anthropic", "openrouter"),  # Anthropic models: try anthropic first
    "claude-": ("anthropic", "openrouter"),  # bare Anthropic names (claude-3-opus, …)
    "x-ai/": ("xai",),  # xAI models: xai only (no cross-provider support)
    "xai/": ("xai",),  # also handle xai/ prefix variant
}


# Community GPU-marketplace nodes are opt-in only (M4 spec §1): a client
# must explicitly request "community/<model>". They must never be entered
# as a fallback for another provider's chain, and never chosen by
# auto-routing. This filter is defense in depth against "community"
# acquiring a DB-backed failover_priority entry (src/services/gateway_registry.py)
# on top of the structural fact that it's never added to
# FALLBACK_PROVIDER_PRIORITY or the multi-provider registry — see
# tests/services/test_community_routing_exclusion.py.
_ROUTING_EXCLUDED_FROM_FAILOVER = frozenset({"community"})


def build_provider_failover_chain(initial_provider: str | None) -> list[str]:
    """Return the provider attempt order starting with the initial provider.

    Always includes all eligible providers in the failover chain.
    Provider availability checks happen at request time, not at chain building time.
    Disabled providers (per ENABLED_PROVIDERS) are strictly excluded.
    Community-marketplace providers (see _ROUTING_EXCLUDED_FROM_FAILOVER) are
    opt-in only: an explicit request for one gets exactly that provider and
    nothing else, and no other provider's chain can ever contain one.
    """
    from src.utils.provider_filter import is_provider_enabled

    provider = (initial_provider or "").lower()

    # Reject disabled providers outright — they must not enter the chain
    if provider and not is_provider_enabled(provider):
        logger.warning("Provider '%s' is disabled; excluded from failover chain", provider)
        provider = ""

    if provider in _ROUTING_EXCLUDED_FROM_FAILOVER:
        return [provider]

    priority = tuple(
        p for p in _get_failover_priority() if p not in _ROUTING_EXCLUDED_FROM_FAILOVER
    )
    eligible = set(priority)
    if provider not in eligible:
        return [provider] if provider else ["openrouter"]

    chain: list[str] = []
    if provider:
        chain.append(provider)

    for candidate in priority:
        if candidate not in chain:
            chain.append(candidate)

    # Always include openrouter as ultimate fallback if nothing else is available
    if not chain or (len(chain) == 1 and chain[0] == provider and provider != "openrouter"):
        if "openrouter" not in chain:
            chain.append("openrouter")

    return chain


def should_failover(http_exc: HTTPException) -> bool:
    """Return True if the raised HTTPException qualifies for a failover attempt."""
    return http_exc.status_code in FAILOVER_STATUS_CODES


def enforce_model_failover_rules(
    model_id: str | None,
    provider_chain: list[str],
    allow_payment_failover: bool = False,
) -> list[str]:
    """Apply the per-model provider rules below, then PROVIDER_MODEL_ALLOWLIST.

    A provider whose allowlist does not name the model is dropped, so it can
    neither be the primary nor be entered on failover.
    """
    from src.utils.provider_filter import filter_chain_by_model_allowlist

    chain = _apply_model_failover_rules(model_id, provider_chain, allow_payment_failover)
    return filter_chain_by_model_allowlist(model_id, chain)


def _apply_model_failover_rules(
    model_id: str | None,
    provider_chain: list[str],
    allow_payment_failover: bool = False,
) -> list[str]:
    """
    Restrict the provider chain when a model is provider-specific.

    For OpenAI and Anthropic models:
    - Try the native provider first (openai for openai/*, anthropic for anthropic/*)
    - Fall back to OpenRouter if the native provider fails

    For OpenRouter-specific models (openrouter/* prefix or :exacto/:free/:extended suffix):
    - Lock to OpenRouter only

    Args:
        model_id: The model identifier being requested
        provider_chain: List of providers to attempt
        allow_payment_failover: If True, allow failover even for provider-locked models
            when the primary provider returned a 402 (Payment Required) error.
            This ensures users can still be served via alternative providers when
            a provider's credits are exhausted.

    Returns:
        Filtered provider chain based on model restrictions
    """
    if not model_id:
        return provider_chain

    # Apply model aliases to normalize model IDs (e.g., "gpt-4" -> "openai/gpt-4")
    # This ensures bare OpenAI/Anthropic model names are correctly routed
    from src.services.model_transformations import apply_model_alias

    aliased_model_id = apply_model_alias(model_id)
    normalized = aliased_model_id.lower()

    # Check for OpenRouter-specific suffixes FIRST (:free, :exacto, :extended)
    # These must be checked before native prefix rules — a model like
    # "openai/gpt-oss-120b:free" has the openai/ prefix but is only available
    # on OpenRouter (native OpenAI API returns 404 for open-weight :free models).
    if ":" in normalized:
        suffix = normalized.split(":", 1)[1]
        if suffix in _OPENROUTER_SUFFIX_LOCKS and "openrouter" in provider_chain:
            logger.info(
                "Model '%s' has OpenRouter-specific suffix ':%s'; locking to OpenRouter "
                "(takes priority over native provider prefix rules)",
                model_id,
                suffix,
            )
            return ["openrouter"]

    # Check for native provider prefixes (openai/, anthropic/)
    # These should try native provider first, then OpenRouter as fallback
    # IMPORTANT: These restrictions apply EVEN with payment failover enabled,
    # because these models can ONLY work with their native provider or OpenRouter.
    # Routing them to other providers like Cerebras/HuggingFace will always fail.
    for prefix, allowed_providers in _NATIVE_PROVIDER_PREFIXES.items():
        if normalized.startswith(prefix):
            # Filter chain to only include the allowed providers for this model type
            filtered_chain = [p for p in provider_chain if p in allowed_providers]
            if filtered_chain:
                # Ensure native provider comes first if it's in the chain
                native_provider = allowed_providers[0]
                if native_provider in filtered_chain and filtered_chain[0] != native_provider:
                    filtered_chain.remove(native_provider)
                    filtered_chain.insert(0, native_provider)
                logger.info(
                    "Model '%s' routed to native provider chain: %s (allow_payment_failover=%s)",
                    model_id,
                    filtered_chain,
                    allow_payment_failover,
                )
                return filtered_chain
            # If no allowed providers in chain, return original chain
            return provider_chain

    # If payment failover is allowed (e.g., after a 402 error), allow broader provider chain
    # for models that are not vendor-specific (i.e., not openai/* or anthropic/*)
    # Note: OpenRouter-only models (:free, :exacto, :extended suffixes) still need to respect
    # their restrictions even with payment failover, as these models only exist on OpenRouter.
    if allow_payment_failover:
        # Check for OpenRouter-only suffixes first - these must still be restricted
        if ":" in normalized:
            suffix = normalized.split(":", 1)[1]
            if suffix in _OPENROUTER_SUFFIX_LOCKS:
                if "openrouter" in provider_chain:
                    logger.info(
                        "Model '%s' has OpenRouter-specific suffix ':%s'; "
                        "locking to OpenRouter (even with payment failover)",
                        model_id,
                        suffix,
                    )
                    return ["openrouter"]
        # Check for OpenRouter-only prefixes
        if normalized.startswith(_OPENROUTER_ONLY_PREFIX_LOCKS):
            if "openrouter" in provider_chain:
                logger.info(
                    "Model '%s' is restricted to OpenRouter only (even with payment failover)",
                    model_id,
                )
                return ["openrouter"]
        # For other models, allow broader failover
        logger.info(
            "Payment failover enabled for model '%s'; allowing alternative providers",
            model_id,
        )
        return provider_chain

    # Check for OpenRouter-only prefixes
    if normalized.startswith(_OPENROUTER_ONLY_PREFIX_LOCKS):
        if "openrouter" in provider_chain:
            logger.info(
                "Model '%s' is restricted to OpenRouter only",
                model_id,
            )
            return ["openrouter"]
        return provider_chain

    # Check for OpenRouter-specific suffixes (:exacto, :free, :extended)
    if ":" in normalized:
        suffix = normalized.split(":", 1)[1]
        if suffix in _OPENROUTER_SUFFIX_LOCKS:
            if "openrouter" in provider_chain:
                # EMERGENCY FAILOVER: If OpenRouter circuit breaker is open,
                # allow failover to paid alternatives for :free models
                # This prevents complete service failure when OpenRouter is down
                if suffix == "free":
                    try:
                        from src.services.circuit_breaker import CircuitState, get_circuit_breaker

                        breaker = get_circuit_breaker("openrouter")
                        breaker_state = breaker.get_state()

                        if breaker_state.get("state") == CircuitState.OPEN.value:
                            # Circuit breaker is open - try fallback providers
                            # Strip :free suffix and use the base model
                            base_model = model_id.rsplit(":", 1)[0]
                            logger.warning(
                                "⚠️ EMERGENCY FAILOVER: OpenRouter circuit breaker OPEN for model '%s'. "
                                "Attempting failover to paid alternatives using base model '%s'. "
                                "Paid rates may apply. Retry in %ss.",
                                model_id,
                                base_model,
                                breaker_state.get("seconds_until_retry", 60),
                            )
                            # Return full provider chain to allow failover
                            # The base model (without :free) should work on other providers
                            return provider_chain
                    except Exception as e:
                        # If circuit breaker check fails, fall through to normal logic
                        logger.warning(f"Failed to check circuit breaker for {model_id}: {e}")

                logger.info(
                    "Model '%s' has OpenRouter-specific suffix ':%s'; locking to OpenRouter",
                    model_id,
                    suffix,
                )
                return ["openrouter"]

    return provider_chain


FREE_MODEL_UNAVAILABLE_CODE = "free_model_unavailable"


def _free_providers_for_model(model_id: str) -> set[str]:
    """Providers on which *model_id* is genuinely free. A ``:free`` model is only free
    on OpenRouter; any other provider serving the base model bills at paid rates."""
    if model_id and model_id.lower().endswith(":free"):
        return {"openrouter"}
    return set()


def _is_known_free_model(model_id: str) -> bool:
    if not model_id or not model_id.lower().endswith(":free"):
        return False
    from src.services.cache.model_capabilities_cache import is_free_model

    return bool(is_free_model(model_id))


def _refuse_free_model_for_gated_signup(user: dict) -> None:
    """402 for a $0-balance account whose sign-up was gated, when
    SIGNUP_GUARD_RESTRICT_FREE_MODELS is on (off by default: no lookup at all)."""
    from src.services import signup_guard

    if not signup_guard.free_models_withheld(user.get("id")):
        return
    raise HTTPException(
        status_code=402,
        detail={
            "error": {
                "message": (
                    "Free models are not available on this account yet. "
                    "Add credits to start using the API."
                ),
                "type": "insufficient_credits",
                "code": "credits_required",
            }
        },
    )


def restrict_chain_for_zero_balance_free_model(
    model_id: str,
    provider_chain: list[str],
    *,
    user: dict | None,
    is_anonymous: bool,
    raise_if_empty: bool = True,
) -> list[str]:
    """Keep a $0-balance (or anonymous) caller on a free model from failing over to a
    PAID provider.

    The credit check is skipped for genuinely free models before the serving provider
    is known, so an unrestricted chain lets a user with no spendable balance get
    served -- and billed after the fact, unpaid -- by a paid provider. When the caller
    can't pay, only providers where the model is free stay in the chain. If none
    remain, raise a clear 503 (or return [] when ``raise_if_empty`` is False).
    Callers with a positive spendable balance are untouched.
    """
    if not _is_known_free_model(model_id):
        return provider_chain
    if not is_anonymous:
        u = user or {}
        spendable = float(u.get("subscription_allowance") or 0) + float(
            u.get("purchased_credits") or 0
        )
        if spendable > 0:
            return provider_chain
        _refuse_free_model_for_gated_signup(u)

    free_providers = _free_providers_for_model(model_id)
    restricted = [p for p in provider_chain if p in free_providers]
    if len(restricted) != len(provider_chain):
        logger.info(
            "Free model '%s': caller has no spendable balance; restricting failover chain "
            "%s -> %s",
            model_id,
            provider_chain,
            restricted,
        )
    if not restricted and raise_if_empty:
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "message": (
                        f"The free model '{model_id}' is temporarily unavailable on its free "
                        "provider, and failing over to a paid provider requires account credits. "
                        "Add credits or retry shortly."
                    ),
                    "type": "service_unavailable",
                    "code": FREE_MODEL_UNAVAILABLE_CODE,
                }
            },
        )
    return restricted


def get_fallback_model_id(model_id: str, provider: str) -> str:
    """
    Transform model ID for fallback provider when circuit breaker triggers failover.

    For :free models when OpenRouter circuit breaker is open, strip the :free suffix
    to allow the model to work on alternative (paid) providers.

    Args:
        model_id: Original model ID (e.g., "xiaomi/mimo-v2-flash:free")
        provider: The fallback provider being used

    Returns:
        Transformed model ID suitable for the fallback provider
    """
    # Only transform :free models when failing over from OpenRouter
    if ":free" in model_id.lower() and provider != "openrouter":
        base_model = model_id.rsplit(":", 1)[0]
        logger.info(
            f"🔄 Model transformation for failover: '{model_id}' → '{base_model}' (provider: {provider})"
        )
        return base_model

    return model_id


def filter_by_circuit_breaker(
    model_id: str | None, provider_chain: list[str], allow_emergency_fallback: bool = True
) -> list[str]:
    """
    Filter provider chain based on circuit breaker state.

    Removes providers with OPEN circuit breakers, but keeps at least one provider
    if allow_emergency_fallback is True to prevent complete failure.

    Args:
        model_id: The model being requested
        provider_chain: Original provider chain
        allow_emergency_fallback: If True, keep least-failed provider even if circuit is open

    Returns:
        Filtered provider chain with circuit breakers considered
    """
    if not model_id or not provider_chain:
        return provider_chain

    try:
        from src.services.model_availability import availability_service

        # Filter providers based on circuit breaker state
        available_providers = []
        unavailable_providers = []

        for provider in provider_chain:
            is_available = availability_service.is_model_available(model_id, provider)

            if is_available:
                available_providers.append(provider)
            else:
                unavailable_providers.append(provider)

                # Log why provider was filtered out
                availability = availability_service.get_model_availability(model_id, provider)
                if availability:
                    logger.info(
                        f"Provider '{provider}' filtered from chain for model '{model_id}': "
                        f"circuit_breaker={availability.circuit_breaker_state}, "
                        f"status={availability.status}"
                    )

        # If all providers filtered out and emergency fallback allowed, use least-failed
        if not available_providers and allow_emergency_fallback and unavailable_providers:
            # Use the first provider from original chain as emergency fallback
            emergency_provider = unavailable_providers[0]
            logger.warning(
                f"All providers have open circuits for model '{model_id}'. "
                f"Using emergency fallback: {emergency_provider}"
            )
            return [emergency_provider]

        # Log filtering results
        if unavailable_providers:
            logger.info(
                f"Circuit breaker filtering for '{model_id}': "
                f"available={available_providers}, filtered_out={unavailable_providers}"
            )

        return available_providers if available_providers else provider_chain

    except Exception as e:
        # Never let circuit breaker checking break routing
        logger.warning(f"Circuit breaker filter error for '{model_id}': {e}")
        return provider_chain


def _upstream_rate_limit_exception(
    provider: str, model: str, retry_after: str | int | None
) -> HTTPException:
    """Build the client-facing 429 for an UPSTREAM provider rate limit.

    Free-tier models (locked to a single provider) hit shared upstream limits
    frequently; the message and X-RateLimit-Scope header make clear this is
    model congestion, not the caller exceeding their own gateway limits.
    """
    headers = {
        "Retry-After": str(retry_after) if retry_after else "30",
        "X-RateLimit-Scope": "upstream",
    }
    return HTTPException(
        status_code=429,
        detail=(
            f"The model '{model}' is temporarily rate limited upstream due to high demand. "
            "This is congestion at the model provider, not your account limit. "
            "Please retry shortly."
        ),
        headers=headers,
    )


def _upstream_auth_detail(provider: str) -> str:
    """Say WHOSE credential failed.

    "anthropic authentication error" beside a 401 reads, to a partner, as "your
    key is bad" -- so their engineer rotates a key that was never the problem.
    The failing credential is the one GATEWAYZ holds for the upstream, and the
    caller cannot do anything about it. Name that, and name it before the SDK's
    own generic 401 text gets a chance to mislead.
    """
    return (
        f"Gatewayz's own credential for provider '{provider}' was rejected upstream. "
        "This is not a problem with your API key and retrying will not clear it — "
        "our team has been alerted."
    )


def _upstream_auth_exception(provider: str, model: str, raw: str) -> HTTPException:
    """One answer for one condition: the upstream rejected OUR credential.

    Before this there were FIVE paths for that single cause and three different
    statuses between them -- the typed OpenAI and Cerebras branches said 401,
    the httpx branch said 500, and an untyped exception carrying "Error code:
    401" fell through to the generic 502. Only one of the five alerted anybody.

    A caller could therefore be told to re-authenticate, or that we had crashed,
    or to retry, depending on which SDK happened to be in the path -- for the
    same expired key.
    """
    alert_provider_auth_failure(provider, model, (raw or "")[:500])
    return UpstreamCredentialRejected(status_code=401, detail=_upstream_auth_detail(provider))


def map_provider_error(
    provider: str,
    model: str,
    exc: Exception,
    byok: bool = False,
) -> HTTPException:
    """
    Map upstream exceptions to HTTPException responses.

    All client-visible details are sanitized (no raw provider response bodies,
    URLs, or key ids); the raw error is logged server-side and captured to
    Sentry for retryable/upstream failures so the team is alerted instead of
    end users seeing internals.

    ``byok``: the request ran on the *user's* provider key. Their empty balance is
    not a gateway outage, so it is kept out of the operator budget record (same
    carve-out ChatHandler already applies to the user-facing message).
    """
    http_exc = _map_provider_error_impl(provider, model, exc)

    # Operator signal for provider budget exhaustion. 402 is emitted by exactly one
    # branch of _map_provider_error_impl -- the `parsed_status == 402 or
    # is_provider_budget_error(msg)` branch below -- so this mirrors that detection
    # without giving the mapper a side-effect. The user still gets only the sanitized
    # "capacity limit" text; this is the other half, the one an operator can act on.
    if http_exc.status_code == 402 and not isinstance(exc, HTTPException) and not byok:
        try:
            from src.services.provider_budget_alerts import record_provider_budget_error

            record_provider_budget_error(provider, model, str(exc), exc=exc)
        except Exception:  # noqa: BLE001 - monitoring must never break error mapping
            logger.debug("Failed to record provider budget event", exc_info=True)

    # Alert telemetry for upstream failures. HTTPExceptions are deliberately
    # skipped by AutoSentryMiddleware, so without this capture provider
    # outages/rate-limits/budget exhaustion never reach Sentry.
    if not isinstance(exc, HTTPException) and (
        http_exc.status_code in (402, 429) or http_exc.status_code >= 500
    ):
        try:
            from src.utils.sentry_context import capture_provider_error

            capture_provider_error(
                exc,
                provider=provider,
                model=model,
                extra_context={
                    "mapped_status": http_exc.status_code,
                    "error_category": "upstream_provider_error",
                },
            )
        except Exception:  # noqa: BLE001 - telemetry must never break error mapping
            logger.debug("Failed to capture provider error to Sentry", exc_info=True)

    return http_exc


def _map_provider_error_impl(
    provider: str,
    model: str,
    exc: Exception,
) -> HTTPException:
    # Log all upstream errors for debugging (full detail stays server-side)
    logger.warning(
        f"Provider error: provider={provider}, model={model}, "
        f"error_type={type(exc).__name__}, error={str(exc)[:500]}"
    )

    if isinstance(exc, HTTPException):
        return exc

    if isinstance(exc, ValueError):
        error_msg = str(exc)
        # Check if this is a credential/authentication error that should trigger failover
        credential_keywords = [
            "access token",
            "credential",
            "authentication",
            "api key",
            "not configured",
            "id_token",
            "service account",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GOOGLE_VERTEX_CREDENTIALS_JSON",
        ]
        if any(keyword.lower() in error_msg.lower() for keyword in credential_keywords):
            # Map credential errors to 503 to trigger failover to alternative providers
            logger.info(
                f"Detected credential error for provider '{provider}': {error_msg[:200]}. "
                "This will trigger failover to alternative providers."
            )
            return HTTPException(
                status_code=503,
                detail=f"{provider} credentials not configured or invalid. Trying alternative providers.",
            )

        # Check if this is a "no candidates" error from Vertex AI or Gemini
        # This can happen due to safety filters, model overload, or transient issues
        # Map to 503 to trigger failover to alternative providers
        no_candidates_keywords = [
            "no candidates",
            "returned no candidates",
            "empty candidates",
            "promptfeedback",
            "block reason",
        ]
        if any(keyword.lower() in error_msg.lower() for keyword in no_candidates_keywords):
            logger.info(
                f"Detected 'no candidates' error for provider '{provider}': {error_msg[:300]}. "
                "This will trigger failover to alternative providers."
            )
            return HTTPException(
                status_code=503,
                detail=f"{provider} returned no response candidates. Trying alternative providers.",
            )

        # An unreadable upstream body is the provider's fault, not the
        # caller's: 502, so the next provider is tried. As a 400 it would end
        # the request (ProviderRejectedRequest stops failover).
        if isinstance(exc, json.JSONDecodeError):
            return HTTPException(
                status_code=502,
                detail=f"Provider '{provider}' returned an unreadable response for model '{model}'",
            )

        # Other ValueErrors are treated as bad requests (sanitized: never leak
        # raw URLs/tokens embedded in upstream error text)
        return HTTPException(
            status_code=400, detail=sanitize_provider_error_for_user(error_msg, max_length=300)
        )

    # OpenAI SDK exceptions (used for OpenRouter and other compatible providers)
    # Check APITimeoutError before APIConnectionError as it may be a subclass
    if APITimeoutError and isinstance(exc, APITimeoutError):
        return HTTPException(status_code=504, detail="Upstream timeout")

    if APIConnectionError and isinstance(exc, APIConnectionError):
        return HTTPException(status_code=503, detail="Upstream service unavailable")

    if APIStatusError and isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", None)
        try:
            status = int(status)
        except (TypeError, ValueError):
            status = 500
        detail = "Upstream error"
        headers: dict[str, str] | None = None

        if RateLimitError and isinstance(exc, RateLimitError):
            retry_after = None
            if getattr(exc, "response", None):
                retry_after = exc.response.headers.get("retry-after")
            if retry_after is None and isinstance(getattr(exc, "body", None), dict):
                retry_after = exc.body.get("retry_after")
            return _upstream_rate_limit_exception(provider, model, retry_after)

        auth_error_classes = tuple(
            err for err in (AuthenticationError, PermissionDeniedError) if err is not None
        )
        if auth_error_classes and isinstance(exc, auth_error_classes):
            return _upstream_auth_exception(provider, model, str(exc))
        elif NotFoundError and isinstance(exc, NotFoundError):
            detail = f"Model {model} not found or unavailable on {provider}"
            status = 404
        elif BadRequestError and isinstance(exc, BadRequestError):
            # Extract actual error message from BadRequestError. The raw
            # response body is logged server-side only — provider bodies can
            # embed key ids, internal URLs, and infra details.
            error_msg = _upstream_error_message(exc)
            try:
                if hasattr(exc, "response") and exc.response:
                    response_text = getattr(exc.response, "text", None)
                    if response_text:
                        logger.warning(
                            "OpenAI BadRequestError response body (provider=%s, model=%s): %s",
                            provider,
                            model,
                            response_text[:500],
                        )
            except Exception as log_exc:
                logger.debug("Failed to extract OpenAI BadRequestError response body: %r", log_exc)
            detail = (
                f"Provider '{provider}' rejected request for model '{model}': "
                f"{sanitize_provider_error_for_user(error_msg, max_length=300)}"
            )
            status = 400
        elif status == 403:
            return _upstream_auth_exception(provider, model, str(exc))
        elif status == 404:
            detail = f"Model {model} not found or unavailable on {provider}"
        elif 500 <= status < 600:
            detail = "Upstream service error"

        # Fall back to message body if we still have the generic detail
        if detail == "Upstream error":
            error_msg = getattr(exc, "message", None) or str(exc)
            # Include provider and model in error message for better error tracking
            detail = (
                f"Provider '{provider}' error for model '{model}': "
                f"{sanitize_provider_error_for_user(error_msg, max_length=300)}"
            )

        return HTTPException(status_code=status, detail=detail, headers=headers)

    if OpenAIError and isinstance(exc, OpenAIError):
        return HTTPException(
            status_code=502,
            detail=(
                f"Provider '{provider}' error for model '{model}': "
                f"{sanitize_provider_error_for_user(str(exc), max_length=300)}"
            ),
        )

    # Cerebras SDK exceptions (similar structure to OpenAI SDK but separate classes)
    if CerebrasAPIConnectionError and isinstance(exc, CerebrasAPIConnectionError):
        return HTTPException(status_code=503, detail="Upstream service unavailable")

    if CerebrasAPIStatusError and isinstance(exc, CerebrasAPIStatusError):
        status = getattr(exc, "status_code", None)
        try:
            status = int(status)
        except (TypeError, ValueError):
            status = 500
        detail = "Upstream error"
        headers: dict[str, str] | None = None

        if CerebrasRateLimitError and isinstance(exc, CerebrasRateLimitError):
            retry_after = None
            if getattr(exc, "response", None):
                retry_after = exc.response.headers.get("retry-after")
            if retry_after is None and isinstance(getattr(exc, "body", None), dict):
                retry_after = exc.body.get("retry_after")
            return _upstream_rate_limit_exception(provider, model, retry_after)

        cerebras_auth_error_classes = tuple(
            err
            for err in (CerebrasAuthenticationError, CerebrasPermissionDeniedError)
            if err is not None
        )
        if cerebras_auth_error_classes and isinstance(exc, cerebras_auth_error_classes):
            return _upstream_auth_exception(provider, model, str(exc))
        elif CerebrasNotFoundError and isinstance(exc, CerebrasNotFoundError):
            detail = f"Model {model} not found or unavailable on {provider}"
            status = 404
        elif CerebrasBadRequestError and isinstance(exc, CerebrasBadRequestError):
            # Extract actual error message from BadRequestError. The raw
            # response body is logged server-side only — provider bodies can
            # embed key ids, internal URLs, and infra details.
            error_msg = _upstream_error_message(exc)
            try:
                if hasattr(exc, "response") and exc.response:
                    response_text = getattr(exc.response, "text", None)
                    if response_text:
                        logger.warning(
                            "Cerebras BadRequestError response body (provider=%s, model=%s): %s",
                            provider,
                            model,
                            response_text[:500],
                        )
            except Exception as log_exc:
                logger.debug(
                    "Failed to extract Cerebras BadRequestError response body: %r", log_exc
                )
            detail = (
                f"Provider '{provider}' rejected request for model '{model}': "
                f"{sanitize_provider_error_for_user(error_msg, max_length=300)}"
            )
            status = 400
        elif status == 403:
            return _upstream_auth_exception(provider, model, str(exc))
        elif status == 404:
            detail = f"Model {model} not found or unavailable on {provider}"
        elif 500 <= status < 600:
            detail = "Upstream service error"

        # Fall back to message body if we still have the generic detail
        if detail == "Upstream error":
            error_msg = getattr(exc, "message", None) or str(exc)
            # Include provider and model in error message for better error tracking
            detail = (
                f"Provider '{provider}' error for model '{model}': "
                f"{sanitize_provider_error_for_user(error_msg, max_length=300)}"
            )

        return HTTPException(status_code=status, detail=detail, headers=headers)

    if isinstance(exc, httpx.TimeoutException | asyncio.TimeoutError):
        return HTTPException(status_code=504, detail="Upstream timeout")

    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        retry_after = exc.response.headers.get("retry-after")

        if status == 429:
            return _upstream_rate_limit_exception(provider, model, retry_after)
        if status in (401, 403):
            # Was 500. Same condition as every branch above; a 500 told the
            # caller we had crashed, for an expired key of ours.
            return _upstream_auth_exception(provider, model, str(exc))
        if status == 404:
            return HTTPException(
                status_code=404,
                detail=f"Model {model} not found or unavailable on {provider}",
            )
        if 400 <= status < 500:
            # Client-visible detail carries only a sanitized summary; the raw
            # response body is logged server-side for debugging.
            error_detail = (
                f"Provider '{provider}' rejected request for model '{model}' (HTTP {status})"
            )
            try:
                response_body = exc.response.text[:500] if exc.response.text else ""
                if response_body:
                    logger.warning(
                        "Upstream 4xx response body (provider=%s, model=%s, status=%s): %s",
                        provider,
                        model,
                        status,
                        response_body,
                    )
                    # The provider's own sentence when the body is a JSON error,
                    # not the raw JSON.
                    try:
                        parsed = json.loads(response_body)
                        inner = parsed.get("error") if isinstance(parsed, dict) else None
                        if isinstance(inner, dict) and inner.get("message"):
                            response_body = str(inner["message"])
                    except ValueError:
                        pass
                    error_detail += (
                        f": {sanitize_provider_error_for_user(response_body, max_length=200)}"
                    )
            except Exception as log_exc:
                logger.debug("Failed to extract httpx response body: %r", log_exc)
            return HTTPException(status_code=400, detail=error_detail)
        return HTTPException(
            status_code=502, detail=f"Provider '{provider}' service error for model '{model}'"
        )

    if isinstance(exc, httpx.RequestError):
        return HTTPException(
            status_code=503, detail=f"Provider '{provider}' service unavailable for model '{model}'"
        )

    # Final fallback. Before defaulting to 502, best-effort extract the upstream
    # HTTP status from the message: some provider clients re-raise upstream errors
    # as plain exceptions whose text preserves the status (e.g. the OpenAI SDK's
    # "Error code: 429 - {...}"). A rate limit must surface as a retryable 429 with
    # Retry-After, not a misleading 502 (this is why OpenRouter free-tier models
    # appeared "broken" in the model selector).
    msg = str(exc)
    # Narrower on purpose than errors.parse_upstream_status(), which chat_streaming uses:
    # this status decides the *mapped HTTP status*, and therefore whether failover fires
    # (FAILOVER_STATUS_CODES). Widening the shapes accepted here would change which
    # upstream errors get retried against another provider -- a routing decision, not a
    # message-copy one. Both are safe against the key-id problem for the same reason
    # (they require a label, never a bare digit run); if a third reader appears, it
    # should use the shared helper rather than grow a third regex.
    code_match = re.search(r"Error code:\s*(\d{3})", msg)
    parsed_status = int(code_match.group(1)) if code_match else None
    is_rate_limited = (
        parsed_status == 429 or "rate limit" in msg.lower() or "too many requests" in msg.lower()
    )
    if is_rate_limited:
        return _upstream_rate_limit_exception(provider, model, None)
    if parsed_status == 404:
        return HTTPException(
            status_code=404, detail=f"Model {model} not found or unavailable on {provider}"
        )
    # OUR credential for the upstream is rejected -- expired, revoked or wrong.
    #
    # Two things were wrong here. It reached the generic 502 below, which tells
    # an SDK to retry a condition only a key rotation clears. And it raised no
    # alert, while the TYPED branch above (openai.AuthenticationError) both
    # maps to 401 and pages someone -- the same two-paths-disagree-about-one-
    # cause shape as #2355 and #2354, for the third time.
    #
    # Found 2026-09-22: two catalog models returned 502 whose upstream body was
    # `401 API key expired`. The catalog advertised them throughout, and
    # nothing anywhere said a credential had lapsed.
    if parsed_status in (401, 403):
        return _upstream_auth_exception(provider, model, msg)
    # Provider account/key out of budget (e.g. OpenRouter weekly key limit). Keep the 402
    # status so failover logic still applies, but never surface the raw upstream message
    # (it embeds the key id in a dashboard URL).
    if parsed_status == 402 or is_provider_budget_error(msg):
        return HTTPException(
            status_code=402,
            detail=f"Provider '{provider}' capacity limit reached for model '{model}'.",
        )

    # Default: sanitize the upstream message so we never leak URLs/key ids to end users.
    return HTTPException(
        status_code=502,
        detail=(
            f"Provider '{provider}' error for model '{model}': "
            f"{sanitize_provider_error_for_user(msg)}"
        ),
    )


def map_provider_error_detailed(
    provider: str,
    model: str,
    exc: Exception,
    request_id: str | None = None,
) -> HTTPException:
    """
    Map provider errors to detailed error responses with suggestions and context.

    This function wraps map_provider_error and enhances the response with
    detailed error information including suggestions, context, and documentation links.

    Args:
        provider: Provider name
        model: Model ID
        exc: Exception raised by provider
        request_id: Optional request ID for tracking

    Returns:
        HTTPException with detailed error response

    Usage:
        try:
            response = provider_client.make_request(...)
        except Exception as e:
            raise map_provider_error_detailed(provider, model, e, request_id)
    """
    from src.utils.errors import DetailedErrorFactory

    # Get the basic HTTP exception from the existing mapper
    http_exc = map_provider_error(provider, model, exc)

    # Enhance with detailed error response based on status code
    status_code = http_exc.status_code
    provider_message = str(exc)

    # Determine the appropriate detailed error type
    if status_code == 404:
        # Model not found - add suggestions
        error_response = DetailedErrorFactory.model_not_found(
            model_id=model,
            provider=provider,
            suggested_models=None,  # Could fetch similar models here
            request_id=request_id,
        )
    elif status_code == 429:
        # Rate limit exceeded
        retry_after = None
        if http_exc.headers and "Retry-After" in http_exc.headers:
            try:
                retry_after = int(http_exc.headers["Retry-After"])
            except ValueError:
                pass

        error_response = DetailedErrorFactory.rate_limit_exceeded(
            limit_type="provider_rate_limit",
            retry_after=retry_after,
            request_id=request_id,
        )
    elif status_code == 401 or status_code == 403:
        # Authentication/authorization error
        error_response = DetailedErrorFactory.provider_error(
            provider=provider,
            model=model,
            provider_message=provider_message,
            status_code=401,
            request_id=request_id,
        )
    elif status_code == 504:
        # Timeout
        error_response = DetailedErrorFactory.provider_timeout(
            provider=provider,
            model=model,
            request_id=request_id,
        )
    elif status_code in (502, 503):
        # Provider unavailable
        error_response = DetailedErrorFactory.provider_error(
            provider=provider,
            model=model,
            provider_message=provider_message,
            status_code=status_code,
            request_id=request_id,
        )
    else:
        # Generic provider error
        error_response = DetailedErrorFactory.provider_error(
            provider=provider,
            model=model,
            provider_message=provider_message,
            status_code=status_code,
            request_id=request_id,
        )

    # Return HTTPException with detailed error response
    return HTTPException(
        status_code=error_response.error.status,
        detail=error_response.dict(exclude_none=True),
        headers=http_exc.headers,
    )
