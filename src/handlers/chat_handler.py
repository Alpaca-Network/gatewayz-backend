"""
Chat Inference Handler - Unified handler for all chat endpoints.

This handler provides a single implementation of chat completion logic
that is used by all chat endpoints (OpenAI, Anthropic, AI SDK, etc.).
It handles provider routing, cost calculation, credit deduction, and logging.
"""

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, AsyncIterator

from fastapi import Request

from src.db.chat_completion_requests import save_chat_completion_request_with_cost
from src.db.users import deduct_credits, get_user, record_usage
from src.handlers.error_persistence import format_error_for_persistence
from src.schemas.internal.chat import (
    InternalChatRequest,
    InternalChatResponse,
    InternalStreamChunk,
    InternalUsage,
)
from src.services import job_usage_v2
from src.services.circuit_breaker import CircuitBreakerError
from src.services.credit_precheck import estimate_and_check_credits
from src.services.job_usage import is_job_key_name, record_job_usage
from src.services.key_purpose import enforce_same_model, is_validator_key
from src.services.output_token_limits import (
    acall_with_output_limit_retry,
    call_with_output_limit_retry,
    clamp_output_tokens,
)
from src.services.pricing import calculate_cost_split, get_model_pricing
from src.services.provider_selector import get_selector

# Providers with native async streaming use direct imports (currently OpenRouter).
# All other providers are dispatched via PROVIDER_ROUTING (lazy-imported to avoid
# circular deps with chat.py which imports this module).
from src.services.providers.openrouter_client import (
    make_openrouter_request_openai,
    make_openrouter_request_openai_stream_async,
)
from src.services.request_tag import extract_request_tag
from src.services.upstream.anonymize import scrub_upstream_kwargs
from src.services.usage_normalization import (
    EARLY_INPUT_USAGE_FIELD,
    billed_completion_tokens,
    client_wants_usage,
)
from src.utils.request_timing import phase
from src.utils.token_estimator import (
    estimate_output_tokens,
    estimate_request_input_tokens,
    request_uses_one_hour_cache,
)

logger = logging.getLogger(__name__)


def _rfield(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from a provider response that may be an OpenAI-SDK object OR a plain dict.

    Most provider clients return OpenAI-SDK objects (attribute access), but some —
    notably Google Vertex — return OpenAI-*shaped* dicts (``{"choices": [...]}``).
    This handler's extraction assumed attribute access only, so dict-returning
    providers raised ``"Provider response missing choices"`` on the authenticated path.
    Reading through this accessor makes extraction work for both shapes.
    """
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _tool_calls_as_dicts(tool_calls: Any) -> list[dict[str, Any]] | None:
    """Tool calls as plain dicts, whichever shape the provider client returned.

    Clients built on the OpenAI SDK return tool calls as SDK objects
    (``ChatCompletionMessageFunctionToolCall`` / ``ChoiceDeltaToolCall``);
    dict-returning clients (Anthropic native, Vertex) return dicts. The internal
    response models declare ``tool_calls`` as ``list[dict]``, so SDK objects
    failed validation and every tool-calling response from an SDK-backed
    provider became an error instead of reaching the caller.
    """
    if not tool_calls:
        return None
    out: list[dict[str, Any]] = []
    for call in tool_calls:
        if isinstance(call, dict):
            out.append(call)
        elif hasattr(call, "model_dump"):
            out.append(call.model_dump(exclude_none=True))
        else:
            # Unknown object shape: read the OpenAI fields by attribute.
            fn = getattr(call, "function", None)
            item: dict[str, Any] = {
                "id": getattr(call, "id", None),
                "type": getattr(call, "type", None) or "function",
                "function": {
                    "name": getattr(fn, "name", None),
                    "arguments": getattr(fn, "arguments", None),
                },
            }
            index = getattr(call, "index", None)
            if index is not None:
                item["index"] = index
            out.append(item)
    return out or None


# FREEZE FIX: Hard ceiling for streaming responses — prevents hung provider connections
# from monopolizing the event loop indefinitely. Configured via MAX_STREAM_DURATION_SECONDS env var.
# Mirrors the same constant in src/routes/chat.py (anonymous user path).
_MAX_STREAM_DURATION = int(os.getenv("MAX_STREAM_DURATION_SECONDS", "300"))

# Providers verified to accept stream_options={"include_usage": true}. Without
# it an OpenAI-style stream carries no usage at all and is billed on a len/4
# estimate. Extend only after checking the provider's docs: an unaccepted
# parameter is a 400 on a paid request.
_STREAM_USAGE_PROVIDERS = frozenset(
    {"openai", "openrouter", "xai", "deepseek", "together", "fireworks", "deepinfra"}
)


def _count_usage_source(
    provider: str | None, path: str, prompt_tokens: int, completion_tokens: int
) -> None:
    """billing_usage_source_total: provider counts vs the len/4 estimate. Never raises."""
    try:
        from src.services.metrics.prometheus_metrics import billing_usage_source

        source = "estimated" if prompt_tokens == 0 and completion_tokens == 0 else "provider"
        billing_usage_source.labels(provider=provider or "unknown", path=path, source=source).inc()
    except Exception as e:  # metrics must never break billing
        logger.debug(f"[ChatHandler] usage-source metric failed: {e}")


def _internal_usage(
    prompt_tokens: int, completion_tokens: int, cache_read_tokens: int, cache_write_tokens: int
) -> InternalUsage | None:
    """Usage for a stream chunk, or None before any usage is known."""
    if not (prompt_tokens > 0 or completion_tokens > 0):
        return None
    return InternalUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        # Cache counts are extracted for BILLING; carry them onto the chunk so the
        # caller can see them too. Without this a streaming client is charged the
        # cache rate but shown no cache tokens, and has no way to verify the
        # saving it just got.
        **(
            {
                "cache_read_input_tokens": cache_read_tokens,
                "cache_creation_input_tokens": cache_write_tokens,
                "prompt_tokens_details": {"cached_tokens": cache_read_tokens},
            }
            if (cache_read_tokens or cache_write_tokens)
            else {}
        ),
    )


def _cache_aware_split(
    model_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    provider: str | None,
    cache_write_1h_tokens: int = 0,
) -> tuple[float, float, float]:
    """``calculate_cost_split`` that prices cached input at its own rate.

    Delegates to the plain split when the request carried no cache tokens, so
    non-caching traffic keeps its exact previous cost. ``cache_write_1h_tokens``
    (part of ``cache_write_tokens``) are priced at the one-hour write rate.
    """
    if not cache_read_tokens and not cache_write_tokens:
        return calculate_cost_split(model_id, prompt_tokens, completion_tokens)

    from src.services.pricing.cache_pricing import calculate_cost_with_cache

    breakdown = calculate_cost_with_cache(
        model_id,
        prompt_tokens,
        completion_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        provider=provider,
        **({"cache_write_1h_tokens": cache_write_1h_tokens} if cache_write_1h_tokens else {}),
    )
    return (
        breakdown["total_cost"],
        breakdown["input_cost"],
        breakdown["output_cost"],
    )


def strip_free_suffix(model_id: str) -> str:
    return model_id[:-5] if model_id and model_id.lower().endswith(":free") else model_id


def _loss_proof_cost_split(
    requested_model: str,
    provider_model_id: str | None,
    prompt_tokens: int,
    completion_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    provider: str | None = None,
    priced: dict | None = None,
    cache_write_1h_tokens: int = 0,
) -> tuple[float, float, float]:
    """Cost split that never bills below the provider that actually served the request.

    ``priced``, when given, is filled with ``{"model": <id whose rates priced the
    charge>}`` so a usage line can publish the rates it was billed at.
    ``cache_write_1h_tokens`` is the one-hour part of ``cache_write_tokens``.

    The gateway is cost-plus (PRICING_MARKUP is applied on top of upstream cost).
    Pricing is resolved per canonical ``model_id`` via a ``.limit(1)`` lookup that can
    match an arbitrary provider row for a multi-provider model. When the provider
    selector / failover routes the request to a *different, pricier* provider than the
    one whose price was matched, billing by ``requested_model`` alone can charge below
    what we actually pay upstream — a per-request loss.

    This computes the requested-model cost and, only when the SERVED provider model has
    real (non-default, non-zero) pricing, takes the higher of the two. Effect:
      • never bill below the served provider's actual cost  → no gateway loss
      • never bill below the requested model's advertised rate → no customer under-bill
      • identical to the old behaviour whenever served == requested or the served
        provider has no distinct real price (falls back to requested-model cost).

    NOTE (billing behaviour): during a failover to a pricier provider this charges the
    higher served rate (cost-plus). If the product contract is a flat per-model price
    with the gateway absorbing failover variance, swap this back to a plain
    ``calculate_cost_split(requested_model, ...)`` and instead enforce
    catalog_price >= max(provider cost) in the pricing data.
    """
    # A ":free" request that failed over to a non-OpenRouter (paid) provider must be
    # billed at the paid provider's price, not $0.
    if provider and provider != "openrouter":
        requested_model = strip_free_suffix(requested_model)
        if provider_model_id:
            provider_model_id = strip_free_suffix(provider_model_id)
    base = _cache_aware_split(
        requested_model,
        prompt_tokens,
        completion_tokens,
        cache_read_tokens,
        cache_write_tokens,
        provider,
        cache_write_1h_tokens,
    )
    if priced is not None:
        priced["model"] = requested_model
    if not provider_model_id or provider_model_id == requested_model:
        return base
    try:
        served_pricing = get_model_pricing(provider_model_id)
        has_real_price = served_pricing.get("source", "default") != "default" and (
            float(served_pricing.get("prompt", 0) or 0) > 0
            or float(served_pricing.get("completion", 0) or 0) > 0
        )
        if has_real_price:
            served = _cache_aware_split(
                provider_model_id,
                prompt_tokens,
                completion_tokens,
                cache_read_tokens,
                cache_write_tokens,
                provider,
                cache_write_1h_tokens,
            )
            if served[0] > base[0]:
                logger.info(
                    "[Pricing] Failover re-price: served provider model %r cost $%.6f "
                    "exceeds requested %r cost $%.6f — billing the higher (cost-plus, no loss).",
                    provider_model_id,
                    served[0],
                    requested_model,
                    base[0],
                )
                if priced is not None:
                    priced["model"] = provider_model_id
                return served
    except Exception as e:
        # Any failure (high-value guard, unresolved id, etc.) → keep the safe base cost.
        logger.warning(
            "[Pricing] Failover re-price check failed for %r (kept requested-model cost): %s",
            provider_model_id,
            e,
        )
    return base


# Strong refs for detached billing tasks (the loop only keeps weak ones).
_BILLING_TASKS: set = set()


class ChatInferenceHandler:
    """
    Unified handler for chat inference across all endpoints.

    This handler implements the complete chat inference pipeline:
    1. Model transformation and provider selection
    2. Provider API calls (with failover)
    3. Token usage extraction
    4. Cost calculation
    5. Credit deduction (with trial support)
    6. Transaction logging
    7. Request metadata persistence

    All chat endpoints (OpenAI, Anthropic, AI SDK) use this same handler.
    """

    def __init__(
        self,
        api_key: str | None,
        background_tasks: Any | None = None,
        request: Request | None = None,
    ):
        """
        Initialize the handler with user context.

        Args:
            api_key: User's API key for authentication and billing, or None for anonymous requests
            background_tasks: FastAPI BackgroundTasks for async operations
            request: FastAPI Request object for disconnect detection
        """
        self.api_key = api_key
        self.is_anonymous = api_key is None
        self.background_tasks = background_tasks
        self.request = request
        self.user: dict[str, Any] | None = None
        self.trial: dict[str, Any] | None = None
        self.request_id = str(uuid.uuid4())
        self.start_time = time.monotonic()
        # Set True by _call_provider(_stream) when the served request used the
        # customer's own provider key (BYOK); consumed at billing time to charge a
        # routing fee instead of the full credit cost.
        self.is_byok = False
        # Set once streaming billing has been claimed (normal completion OR
        # client cancel) so the two paths can never both charge.
        self._stream_billed = False
        # Populated by _call_provider(_stream) with any generation params the
        # served provider does not accept. Surfaced to the client as the
        # X-Gatewayz-Dropped-Params response header so that a silently ignored
        # tool_choice or response_format is visible rather than mysterious.
        self.dropped_params: list[str] = []
        # Job keys only (cost disputes): the request body's `messages` exactly as
        # the client sent them, and the content fingerprint computed at billing.
        self._client_messages: Any = None
        self.content_hash: str | None = None
        # A job key's usage line, built in _save_request_record and written by
        # _flush_job_line() before the response is released.
        self._pending_job_line: tuple[tuple, dict] | None = None
        # The billing ref a discount credits hold was placed under at the
        # pre-check (None when none was). Billing settles that hold; every
        # exit that does not bill releases it (_release_discount_hold).
        self._discount_hold_ref: str | None = None
        # The billing ref a credit hold (CREDIT_HOLDS_ENABLED) was placed under
        # at the pre-check; settled by the charge, released on every exit that
        # does not bill (_release_discount_hold releases both holds).
        self._credit_hold_ref: str | None = None
        # The request's tools / tool_choice, counted in every input estimate.
        self._estimate_inputs: dict[str, Any] = {}
        # The pre-check's estimate of every input the request sends. A request
        # whose provider reports no usage is never billed for less input.
        self._precheck_input_tokens = 0

        logger.debug(
            f"[ChatHandler] Initialized with request_id={self.request_id}, anonymous={self.is_anonymous}"
        )

    def _billing_ref(self) -> str | None:
        """Opaque per-request correlator: the upstream pseudonym source, and
        (as of M3 W-C) the idempotency key for credit deduction and the join
        key between chat_completion_requests/credit_transactions rows.

        Minted by RequestIDMiddleware (``request.state.billing_ref``), read
        defensively so this module still works if invoked without a Request
        (returns None; callers fall back to ``self.request_id``). Never the
        client-settable ``X-Request-ID``.
        """
        if self.request is None:
            return None
        return getattr(self.request.state, "billing_ref", None)

    async def _initialize_user_context(self) -> None:
        """
        Load user and trial data with detailed error handling.

        For anonymous requests, sets user=None and a synthetic trial dict
        so that downstream code can proceed without auth.

        Raises:
            HTTPException: With detailed error response if authentication or authorization fails
        """
        if self.is_anonymous:
            self.user = None
            self.trial = {"is_valid": True, "is_trial": False, "is_anonymous": True}
            logger.debug(f"[ChatHandler] Anonymous request, request_id={self.request_id}")
            return

        from fastapi import HTTPException

        from src.utils.errors import DetailedErrorFactory

        # Get user
        try:
            self.user = await asyncio.to_thread(get_user, self.api_key)
            if not self.user:
                # Invalid API key - return detailed error
                error_response = DetailedErrorFactory.invalid_api_key(request_id=self.request_id)
                raise HTTPException(
                    status_code=error_response.error.status,
                    detail=error_response.dict(exclude_none=True),
                )
        except HTTPException:
            # Re-raise HTTP exceptions
            raise
        except Exception as e:
            # Unexpected error during user lookup
            logger.error(f"[ChatHandler] Error fetching user: {e}", exc_info=True)
            error_response = DetailedErrorFactory.internal_error(
                operation="user_lookup",
                error=e,
                request_id=self.request_id,
            )
            raise HTTPException(
                status_code=error_response.error.status,
                detail=error_response.dict(exclude_none=True),
            )

        self.trial = {"is_valid": True, "is_trial": False}

        logger.debug(f"[ChatHandler] User context loaded: user_id={self.user.get('id')}")

    def _records_v2(self) -> bool:
        """A job key, with v2 usage lines (cost disputes) switched on."""
        return (
            bool(self.user)
            and is_job_key_name(self.user.get("key_name"))
            and job_usage_v2.enabled()
        )

    async def _capture_client_messages(self) -> None:
        """Keep the client's original ``messages`` for a job key's content hash.

        Read from the raw request body, before any normalisation: by the billing
        hook ``messages`` has been rebuilt from InternalChatRequest (and
        /v1/messages converted from Anthropic format), which no client could
        reproduce. Starlette caches the body FastAPI already read, so this is a
        parse, not a second read. No-op for every other key; never raises.
        """
        if not self._records_v2() or self.request is None or not hasattr(self.request, "body"):
            return
        try:
            body = json.loads(await self.request.body())
        except Exception as e:
            logger.warning(
                f"[ChatHandler] Job key: request body not readable for content hash: {e}"
            )
            return
        path = str(getattr(getattr(self.request, "url", None), "path", "") or "")
        self._client_messages = job_usage_v2.bundle_messages(
            body, anthropic=path.endswith("/messages")
        )

    def _estimate_input_tokens(self, messages: list[dict]) -> int:
        """Every input token the request sends (messages, tools, tool calls and
        results, images, documents), never less than the pre-check's estimate
        or the route's estimate of the client's original body."""
        from src.services.billing.credit_precheck import input_tokens_floor

        estimate = estimate_request_input_tokens(
            messages,
            self._estimate_inputs.get("tools"),
            self._estimate_inputs.get("tool_choice"),
        )
        return max(estimate, self._precheck_input_tokens, input_tokens_floor(self.request) or 0)

    def _one_hour_cache_requested(self, messages: list[dict]) -> bool:
        """True when the request set a one-hour cache_control TTL anywhere (in
        its messages or tools here, or in the client's original body as noted
        by the route)."""
        state = getattr(self.request, "state", None) if self.request is not None else None
        if getattr(state, "gatewayz_cache_ttl_1h", False) is True:
            return True
        return request_uses_one_hour_cache(messages, self._estimate_inputs.get("tools"))

    async def _check_credit_sufficiency(
        self,
        model_id: str,
        messages: list[dict],
        max_tokens: int | None,
        tools: list | None = None,
        tool_choice: Any = None,
    ) -> int | None:
        """
        Pre-flight credit check with automatic max_tokens capping.

        If the user cannot afford the full ``max_tokens`` but CAN afford
        some output, the method returns a reduced ``max_tokens`` value that
        the caller must use instead.

        Returns:
            Effective max_tokens to use (may be lower than the requested
            value).  ``None`` only when the check is skipped entirely
            (anonymous / trial).

        Raises:
            HTTPException: 402 Payment Required if the user cannot afford
                any output at all.
        """

        # Anonymous requests don't require credits
        if self.is_anonymous:
            logger.debug("[ChatHandler] Skipping credit check for anonymous request")
            return max_tokens

        # Get user's current spendable balance (subscription allowance + purchased credits)
        user_credits = float(self.user.get("subscription_allowance") or 0) + float(
            self.user.get("purchased_credits") or 0
        )

        # Free models cost $0 — always allow regardless of balance
        from src.routes.chat_helpers import is_free_model as _is_known_free

        if _is_known_free(model_id):
            logger.debug("[ChatHandler] Skipping credit check for free model %s", model_id)
            return max_tokens

        from src.services.billing import credit_holds

        # An unpaid balance from earlier usage blocks new paid requests
        # (CREDIT_DEBT_ENABLED; no DB call while off).
        if await credit_holds.has_unpaid_debt_async(self.user.get("id")):
            raise credit_holds.outstanding_balance_error()

        # What the paid balance can buy at list price once this request's
        # discount credits are counted (identity, no DB call, while disabled).
        from src.services.billing.credit_precheck import (
            cache_write_multiplier,
            calculate_maximum_cost,
            input_tokens_floor,
        )
        from src.services.discount_credits.billing import (
            discount_aware_credits_async,
            discount_enabled_for,
        )

        # Every input counts, tool definitions included; /v1/messages also
        # passes its estimate of the client's original body.
        estimate_inputs = {
            "tools": tools,
            "tool_choice": tool_choice,
            "input_tokens_floor": input_tokens_floor(self.request),
            "cache_write_multiplier": cache_write_multiplier(self.request),
        }
        credit_capacity = user_credits
        if discount_enabled_for(self.user.get("id")):
            # Holds this request's discount (keyed by the same billing ref
            # deduct_credits settles on), so concurrent pre-checks cannot
            # all count one balance.
            max_cost, _, _ = calculate_maximum_cost(
                model_id, messages, max_tokens, **estimate_inputs
            )
            self._discount_hold_ref = self._billing_ref() or self.request_id
            credit_capacity = await discount_aware_credits_async(
                self.user.get("id"),
                user_credits,
                max_cost,
                self._discount_hold_ref,
            )

        # Perform pre-flight check (now includes affordability capping)
        check_result = estimate_and_check_credits(
            model_id=model_id,
            messages=messages,
            user_credits=credit_capacity,
            max_tokens=max_tokens,
            is_trial=False,
            **estimate_inputs,
        )
        from src.services.billing import card_auto_topup

        if card_auto_topup.needs_topup(check_result):
            # Discount credits and the paid balance fall short: charge the saved
            # card for the account's top-up amount (CARD_AUTO_TOPUP_ENABLED; 0 at
            # once, no DB call, unless the account set it up), then check again.
            added = float(
                await card_auto_topup.auto_topup_async(
                    self.user, card_auto_topup.shortfall_usd(check_result)
                )
            )
            if added > 0:
                user_credits += added
                credit_capacity += added
                check_result = estimate_and_check_credits(
                    model_id=model_id,
                    messages=messages,
                    user_credits=credit_capacity,
                    max_tokens=max_tokens,
                    is_trial=False,
                    **estimate_inputs,
                )
        self._precheck_input_tokens = int(check_result.get("input_tokens") or 0)

        if not check_result["allowed"]:
            # Cannot afford any output — reject before provider call
            from src.utils.errors import APIExceptions

            max_cost = check_result["max_cost"]
            max_output_tokens = check_result["max_output_tokens"]
            input_tokens = check_result.get("input_tokens", 0)

            logger.warning(
                f"[ChatHandler] Insufficient credits for user {self.user.get('id')}: "
                f"need ${max_cost:.4f}, have ${user_credits:.4f}"
            )

            raise APIExceptions.insufficient_credits_for_reservation(
                current_credits=user_credits,
                max_cost=max_cost,
                model_id=model_id,
                max_tokens=max_output_tokens,
                input_tokens=input_tokens,
                request_id=self.request_id,
            )

        # Reserve the request's maximum paid cost so concurrent requests cannot
        # all count the same balance (CREDIT_HOLDS_ENABLED; no DB call while
        # off). Keyed by the billing ref deduct_credits charges under, which
        # settles it; a repeat for the same request reuses the hold.
        if credit_holds.holds_enabled():
            self._credit_hold_ref = self._billing_ref() or self.request_id
            hold_amount = credit_holds.paid_part(
                check_result["max_cost"], user_credits, credit_capacity
            )
            if not await credit_holds.place_hold_async(
                self.user.get("id"), hold_amount, self._credit_hold_ref
            ):
                from src.utils.errors import APIExceptions

                self._credit_hold_ref = None
                logger.warning(
                    "[ChatHandler] Credit hold refused for user %s (other requests in "
                    "flight hold the balance)",
                    self.user.get("id"),
                )
                raise APIExceptions.insufficient_credits_for_reservation(
                    current_credits=user_credits,
                    max_cost=check_result["max_cost"],
                    model_id=model_id,
                    max_tokens=check_result["max_output_tokens"],
                    input_tokens=check_result.get("input_tokens", 0),
                    request_id=self.request_id,
                )

        # Check if max_tokens was capped to an affordable limit
        capped = check_result.get("capped_max_tokens")
        if capped is not None:
            logger.warning(
                "[ChatHandler] max_tokens capped for user %s: "
                "original=%s → capped=%d (credits=%.4f, model=%s)",
                self.user.get("id"),
                check_result.get("original_max_tokens"),
                capped,
                user_credits,
                model_id,
            )
            return capped

        # Full budget is affordable — no cap needed
        logger.info(
            f"[ChatHandler] Credit pre-check passed: max_cost=${check_result['max_cost']:.4f}, "
            f"available=${user_credits:.4f}"
        )
        return max_tokens

    async def _release_discount_hold(self) -> None:
        """Free this request's discount credits hold -- and its credit hold
        (CREDIT_HOLDS_ENABLED) -- when the request ends without being billed
        (provider error, refused after the pre-check, nothing to charge).
        No-op when no hold was placed; safe after billing (the charge already
        settled the holds). Best effort: never raises, and an unreleased hold
        still expires on its own."""
        credit_ref, self._credit_hold_ref = self._credit_hold_ref, None
        if credit_ref is not None and self.user:
            from src.services.billing.credit_holds import release_hold_async

            await release_hold_async(self.user.get("id"), credit_ref)
        ref, self._discount_hold_ref = self._discount_hold_ref, None
        if ref is None or not self.user:
            return
        try:
            from src.services.discount_credits.billing import release_for_request_async

            await release_for_request_async(self.user.get("id"), ref)
        except Exception as e:  # noqa: BLE001 - best effort
            logger.warning(f"[ChatHandler] Discount hold release failed: {type(e).__name__}")

    def _bind_byok(self, provider_name: str):
        """Bind the customer's own key for *provider_name* to the request context.

        No-op (returns None) for anonymous users, when BYOK is disabled for the
        deployment, or when the user has no stored key for this provider. When it
        returns a token, the central key-resolution points substitute the
        customer's key for the upstream call, and billing charges a routing fee.
        """
        if self.is_anonymous or not self.user:
            return None
        try:
            from src.services.byok import byok_enabled, resolve_byok_key, set_byok_context

            if not byok_enabled():
                return None
            key = resolve_byok_key(self.user.get("id"), provider_name)
            if key:
                logger.info(
                    "[ChatHandler] Using BYOK key for provider=%s (user_id=%s)",
                    provider_name,
                    self.user.get("id"),
                )
                return set_byok_context(provider_name, key)
        except Exception as e:
            logger.warning("[ChatHandler] BYOK bind failed for %s: %s", provider_name, e)
        return None

    def _byok_served(self, token, provider_name: str) -> bool:
        """True when the call bound by *token* ran on the customer's own key.

        A key was bound but the provider client never took it (its client
        reads only the platform key): the platform paid, so the request is
        billed in full, not at the BYOK routing fee."""
        if token is None:
            return False
        from src.services.byok import byok_key_used

        if byok_key_used(token):
            return True
        logger.warning(
            "[ChatHandler] BYOK key bound for provider=%s but its client used the "
            "platform key; billing in full (user_id=%s)",
            provider_name,
            (self.user or {}).get("id"),
        )
        return False

    @staticmethod
    def _platform_credential_rejected(mapped: Any, byok_token) -> bool:
        """True when the upstream rejected Gatewayz's own key, not a BYOK key."""
        from src.services.provider_failover import UpstreamCredentialRejected

        if not isinstance(mapped, UpstreamCredentialRejected):
            return False
        if byok_token is None:
            return True
        from src.services.byok import byok_key_used

        # A key was bound but the provider client read the platform key: the
        # rejected credential is ours.
        return not byok_key_used(byok_token)

    @staticmethod
    def _unbind_byok(token) -> None:
        if token is None:
            return
        try:
            from src.services.byok import reset_byok_context

            reset_byok_context(token)
        except Exception:
            pass

    def _enforce_validator_registry_hops(self, selector, requested_model: str) -> None:
        """Validator keys only: refuse when any enabled registry hop is a different model."""
        if not is_validator_key(self.user):
            return
        registry_model = selector.registry.get_model(requested_model)
        for provider in registry_model.get_enabled_providers() if registry_model else []:
            enforce_same_model(self.user, requested_model, provider.model_id)

    def _input_tokens_or_none(self, messages: list) -> int | None:
        """Estimated input tokens for the context-window clamp; None if unknown."""
        try:
            if not hasattr(self, "_estimate_inputs"):
                return None
            return self._estimate_input_tokens(messages)
        except Exception:
            return None

    def _call_provider(
        self,
        provider_name: str,
        model_id: str,
        messages: list,
        **kwargs,
    ) -> Any:
        """
        Route request to the appropriate provider client with detailed error handling.

        Args:
            provider_name: Provider to use (e.g., "openrouter", "cerebras", "groq")
            model_id: Model identifier to use
            messages: Chat messages in OpenAI format
            **kwargs: Additional parameters (temperature, max_tokens, etc.)

        Returns:
            Provider response object

        Raises:
            HTTPException: With detailed error response if provider call fails
        """
        from fastapi import HTTPException

        from src.services.provider_param_support import filter_params_for_provider
        from src.utils.errors import DetailedErrorFactory

        logger.info(f"[ChatHandler] Calling provider={provider_name}, model={model_id}")

        # Prune params this provider does not accept. Done here rather than at
        # the route because failover can hand the same request to a provider
        # with a different supported set.
        kwargs, dropped_params = filter_params_for_provider(provider_name, kwargs)
        if dropped_params:
            self.dropped_params = dropped_params
        # Keep max_tokens within this provider's output limit for the model.
        kwargs = clamp_output_tokens(
            provider_name, model_id, kwargs, self._input_tokens_or_none(messages)
        )

        # Bind the customer's own key (if any) for the duration of this call so
        # the provider client uses it instead of the platform key.
        byok_token = self._bind_byok(provider_name)
        try:
            # Route to appropriate provider
            # OpenRouter has native async — check via DB flag with fallback
            _is_openrouter_async = False
            try:
                from src.services.gateway_registry import get_gateway_registry

                _reg = get_gateway_registry()
                _is_openrouter_async = provider_name == "openrouter" and _reg.get(
                    provider_name, {}
                ).get("async_streaming", False)
            except Exception:
                _is_openrouter_async = provider_name == "openrouter"

            def _dispatch(call_kwargs: dict) -> Any:
                if _is_openrouter_async:
                    return make_openrouter_request_openai(messages, model_id, **call_kwargs)
                # Registry-based dispatch for all other providers
                from src.handlers.provider_registry import PROVIDER_ROUTING

                routing = PROVIDER_ROUTING.get(provider_name)
                if routing and routing.get("request"):
                    # Community adapter needs billing_ref for the provider_work
                    # receipt (spec §4) but it isn't one of the OpenAI-shaped
                    # generation params filter_params_for_provider() forwards --
                    # inject it as a private kwarg the adapter pops immediately.
                    if provider_name == "community":
                        call_kwargs = {
                            **call_kwargs,
                            "_gatewayz_billing_ref": self._billing_ref(),
                        }
                    return routing["request"](messages, model_id, **call_kwargs)
                # Fallback to OpenRouter for unknown providers
                logger.warning(
                    f"[ChatHandler] Provider '{provider_name}' not in PROVIDER_ROUTING, "
                    f"falling back to OpenRouter"
                )
                return make_openrouter_request_openai(messages, model_id, **call_kwargs)

            # A provider that still rejects max_tokens with a stated maximum
            # ("must be less than or equal to N") is retried once with N.
            result = call_with_output_limit_retry(_dispatch, kwargs, provider_name, model_id)

            # Record BYOK status only on success, so failover to a platform-key
            # provider correctly reflects the provider that actually served --
            # and only when the provider client actually took the customer's
            # key: a client that used the platform key is billed in full.
            self.is_byok = self._byok_served(byok_token, provider_name)
            return result
        except HTTPException:
            # Re-raise HTTP exceptions (already formatted)
            raise
        except CircuitBreakerError as e:
            # Circuit breaker is open - provider temporarily unavailable
            logger.warning(
                f"[ChatHandler] Circuit breaker open: provider={e.provider}, "
                f"state={e.state.value}, model={model_id}"
            )

            # Get circuit breaker state for retry_after calculation
            from src.services.circuit_breaker import get_circuit_breaker

            breaker = get_circuit_breaker(e.provider)
            state_info = breaker.get_state()
            retry_after = state_info.get("seconds_until_retry", 60)

            # Create detailed circuit breaker error
            error_response = DetailedErrorFactory.provider_unavailable(
                provider=e.provider,
                model=model_id,
                retry_after=retry_after,
                circuit_breaker_state=e.state.value,
                request_id=self.request_id,
            )

            raise HTTPException(
                status_code=error_response.error.status,
                detail=error_response.dict(exclude_none=True),
            )
        except Exception as e:
            # Convert provider exceptions to detailed errors
            logger.error(
                f"[ChatHandler] Provider error: provider={provider_name}, model={model_id}, error={e}",
                exc_info=True,
            )

            # Surface upstream rate limits (e.g. OpenRouter free-tier 429) as a
            # retryable 429 with Retry-After instead of a generic 502 — otherwise
            # rate-limited models look "broken" in the model selector.
            from src.services.provider_failover import (
                map_provider_error,
                provider_credentials_unavailable,
            )

            # byok= keeps a user's own exhausted key out of the operator budget
            # record, for the same reason the capacity message is skipped below.
            mapped = map_provider_error(provider_name, model_id, e, byok=bool(byok_token))

            # The provider rejected GATEWAYZ's key (revoked/rotated/expired):
            # 503 provider_unavailable plus an ops alert. This used to fall to
            # the generic 502 below, failover then tried a provider that does
            # not carry the id, and the caller was told the model does not
            # exist (production 2026-12-01). A customer's own BYOK key keeps
            # the existing path: that one is theirs to fix.
            if self._platform_credential_rejected(mapped, byok_token):
                raise provider_credentials_unavailable(provider_name, model_id) from e

            if mapped.status_code == 429:
                retry_after = None
                if mapped.headers and "Retry-After" in mapped.headers:
                    try:
                        retry_after = int(mapped.headers["Retry-After"])
                    except (TypeError, ValueError):
                        retry_after = None
                error_response = DetailedErrorFactory.rate_limit_exceeded(
                    limit_type="provider_rate_limit",
                    retry_after=retry_after,
                    request_id=self.request_id,
                )
                raise HTTPException(
                    status_code=429,
                    detail=error_response.dict(exclude_none=True),
                    headers=mapped.headers,
                ) from e

            # Provider account/key budget exhausted (e.g. an OpenRouter key hitting its
            # weekly spend limit -> upstream 402). This is a gateway-side capacity issue,
            # NOT the user's — show a friendly message, never leak the upstream key/URL,
            # and fire a distinct Sentry alert so the team is notified to top up.
            from src.utils.errors import (
                is_provider_budget_error,
                sanitize_provider_error_for_user,
            )

            # BYOK requests run on the USER's provider key: their empty balance
            # is not a gateway capacity outage, so skip the "our side" message
            # and the ops top-up alert and fall through to the sanitized
            # provider-error path instead.
            if not byok_token and (mapped.status_code == 402 or is_provider_budget_error(str(e))):
                try:
                    from src.utils.sentry_context import capture_provider_error

                    capture_provider_error(
                        e,
                        provider=provider_name,
                        model=model_id,
                        request_id=self.request_id,
                        endpoint="/v1/chat/completions",
                        extra_context={
                            "error_category": "provider_budget_exhausted",
                            "alert": True,
                        },
                    )
                except Exception:
                    logger.warning("Failed to capture provider-budget alert", exc_info=True)

                # Durable, operator-facing record of the same condition. Sentry alerts
                # whoever is watching Sentry; this one is readable at GET /admin/status
                # and survives the deploy that would clear an in-memory signal.
                #
                # Not redundant with the 402-keyed record inside map_provider_error():
                # this branch also fires on is_provider_budget_error(str(e)), which
                # catches the budget errors the mapper classifies as something else --
                # an httpx.HTTPStatusError lands in its generic `400 <= status < 500`
                # arm and comes back a 400. Where both fire, the recorder latches on the
                # exception so one failure still counts once.
                try:
                    from src.services.provider_budget_alerts import (
                        record_provider_budget_error,
                    )

                    record_provider_budget_error(provider_name, model_id, str(e), exc=e)
                except Exception:
                    logger.warning("Failed to record provider budget event", exc_info=True)

                # 402, NOT 503, and no Retry-After.
                #
                # A provider account or key that is out of budget stays out of
                # budget until a human tops it up or raises the limit. 503 with
                # Retry-After: 30 tells every SDK retry policy the opposite --
                # so a spend limit reads as transient capacity and callers
                # retry it forever, which is how eleven Anthropic models can be
                # down for a day with the only accurate signal sitting on an
                # admin-only page.
                #
                # provider_failover.map_provider_error already maps this exact
                # condition to 402. Two code paths disagreeing about the same
                # cause is the bug; this is the one /v1/messages reaches.
                #
                # Same family as #2292, which moved an exhausted request cap
                # from 429 to 402 for the identical reason: could retrying ever
                # help? If not, the status must not invite it.
                # Carries error.action -> POST /v1/support/topup-request, so a
                # client can let the user ping the team.
                error_response = DetailedErrorFactory.provider_out_of_credit(
                    provider=provider_name,
                    model=model_id,
                    request_id=self.request_id,
                )
                raise HTTPException(
                    status_code=error_response.error.status,
                    detail=error_response.dict(exclude_none=True),
                ) from e

            # Upstream says this model does not exist -- retired, deprecated, or
            # never served under this id. 400, NOT 502.
            #
            # map_provider_error already classifies this as 404 (NotFoundError, or
            # "Error code: 404" in the upstream text). This handler used to drop
            # every non-429/402 mapping into the generic 502 below, so a permanent
            # deprecation reached the caller as "Provider error ... This is usually
            # temporary." It is not temporary: OpenAI retired
            # gpt-4o-search-preview, our catalog kept advertising it, and every SDK
            # retry policy retried a model that is never coming back.
            #
            # 400 rather than 404 deliberately: it is the SAME answer we already
            # give for an id that was never in the catalog (the pricing gate), and
            # the caller's correct action is identical -- pick another model. Two
            # statuses for one condition is the bug this family keeps producing.
            #
            # Failover has already run by the time we get here: 404 is in
            # FAILOVER_STATUS_CODES, so every other provider that could serve this
            # id has been tried.
            #
            # Sixth instance of the family, after #2291 (bare ids 503), #2292
            # (exhausted cap 429), #2296 (mid-stream silence), #2297 (unknown id
            # 503) and #2355 (provider budget 503). Could retrying ever help? No.
            if mapped.status_code == 404:
                error_response = DetailedErrorFactory.model_not_found(
                    model_id=model_id,
                    provider=provider_name,
                    request_id=self.request_id,
                )
                detail = error_response.dict(exclude_none=True)
                # Keep the envelope's own `status` in step with the HTTP status --
                # the factory's default is 404 and a body that disagrees with its
                # own response code is how a client ends up branching on the wrong
                # one.
                if isinstance(detail.get("error"), dict):
                    detail["error"]["status"] = 400
                raise HTTPException(status_code=400, detail=detail) from e

            # Upstream 400: the provider says the request itself is invalid (an
            # unsupported parameter or value). Return that reason as a 400. It
            # used to fall through to the 502 below, which the multi-provider
            # selector treats as a provider failure: it failed over, the next
            # provider answered with its own "model not found", and that is what
            # the caller saw. ProviderRejectedRequest stops the failover.
            if mapped.status_code == 400:
                from src.services.provider_failover import ProviderRejectedRequest

                # mapped.detail is "Provider 'x' rejected request for model 'y':
                # <reason>"; the factory adds its own provider/model prefix.
                reason = str(mapped.detail)
                prefix = f"Provider '{provider_name}' rejected request for model '{model_id}': "
                if reason.startswith(prefix):
                    reason = reason[len(prefix) :]
                error_response = DetailedErrorFactory.provider_error(
                    provider=provider_name,
                    model=model_id,
                    provider_message=sanitize_provider_error_for_user(reason),
                    status_code=400,
                    request_id=self.request_id,
                )
                raise ProviderRejectedRequest(
                    status_code=400,
                    detail=error_response.dict(exclude_none=True),
                ) from e

            # Other provider errors keep the existing 502 provider-error contract,
            # sanitized so we never leak upstream URLs/key ids to end users.
            error_response = DetailedErrorFactory.provider_error(
                provider=provider_name,
                model=model_id,
                provider_message=sanitize_provider_error_for_user(str(e)),
                status_code=502,
                request_id=self.request_id,
            )

            raise HTTPException(
                status_code=error_response.error.status,
                detail=error_response.dict(exclude_none=True),
            )
        finally:
            # Always clear the BYOK key binding for this attempt.
            self._unbind_byok(byok_token)

    async def _call_provider_stream(
        self,
        provider_name: str,
        model_id: str,
        messages: list,
        **kwargs,
    ) -> AsyncIterator[Any]:
        """
        Route streaming request to the appropriate provider client.

        Args:
            provider_name: Provider to use (e.g., "openrouter", "cerebras", "groq", "together")
            model_id: Model identifier to use
            messages: Chat messages in OpenAI format
            **kwargs: Additional parameters (temperature, max_tokens, etc.)

        Yields:
            Provider stream chunks

        Raises:
            ValueError: If provider is not supported
            Exception: Provider-specific errors
        """
        logger.info(f"[ChatHandler] Calling provider={provider_name} (streaming), model={model_id}")

        # Prune params this provider does not accept (see _call_provider).
        from src.services.provider_param_support import filter_params_for_provider

        kwargs, dropped_params = filter_params_for_provider(provider_name, kwargs)
        if dropped_params:
            self.dropped_params = dropped_params
        # Keep max_tokens within this provider's output limit (see _call_provider).
        kwargs = clamp_output_tokens(
            provider_name, model_id, kwargs, self._input_tokens_or_none(messages)
        )

        # Sentinel value to signal iterator exhaustion (PEP 479 compliance)
        _STREAM_EXHAUSTED = object()

        def _safe_next(iterator):
            """Wrapper for next() that returns a sentinel instead of raising StopIteration.

            This is necessary because StopIteration cannot be raised into a Future
            (PEP 479), which causes issues when using asyncio.to_thread(next, iterator).
            """
            try:
                return next(iterator)
            except StopIteration:
                return _STREAM_EXHAUSTED

        async def _iterate_sync_stream(sync_stream):
            """Non-blocking iteration over sync streams using asyncio.to_thread.

            This prevents blocking the event loop while waiting for chunks from
            providers that use synchronous HTTP clients.
            """
            iterator = iter(sync_stream)
            while True:
                chunk = await asyncio.to_thread(_safe_next, iterator)
                if chunk is _STREAM_EXHAUSTED:
                    break
                yield chunk

        # Route to appropriate provider with circuit breaker error handling
        from fastapi import HTTPException

        from src.utils.errors import DetailedErrorFactory

        # Bind the customer's BYOK key (if any) only around stream CREATION — the
        # key is consumed when the client/stream is built. It is reset before any
        # chunk is yielded so the binding can never leak across an async-generator
        # suspension point into the caller's context.
        byok_token = self._bind_byok(provider_name)
        stream = None
        is_sync_stream = False
        try:
            # OpenRouter has native async streaming — check via DB flag
            _is_openrouter_async_stream = False
            try:
                from src.services.gateway_registry import get_gateway_registry

                _reg = get_gateway_registry()
                _is_openrouter_async_stream = provider_name == "openrouter" and _reg.get(
                    provider_name, {}
                ).get("async_streaming", False)
            except Exception:
                _is_openrouter_async_stream = provider_name == "openrouter"

            from src.handlers.provider_registry import PROVIDER_ROUTING

            routing = None if _is_openrouter_async_stream else PROVIDER_ROUTING.get(provider_name)
            is_sync_stream = bool(routing and routing.get("stream"))

            async def _open_stream(call_kwargs: dict) -> Any:
                if is_sync_stream:
                    # See the non-stream call site above for why this is injected here.
                    if provider_name == "community":
                        call_kwargs = {
                            **call_kwargs,
                            "_gatewayz_billing_ref": self._billing_ref(),
                        }
                    # All non-OpenRouter providers use sync streaming clients
                    # Opening a sync stream waits for the provider's first response;
                    # do it in a thread so it doesn't block the event loop.
                    return await asyncio.to_thread(
                        routing["stream"], messages, model_id, **call_kwargs
                    )
                if not _is_openrouter_async_stream:
                    # Fallback to OpenRouter for unknown providers
                    logger.warning(
                        f"[ChatHandler] Provider '{provider_name}' not in PROVIDER_ROUTING, "
                        f"falling back to OpenRouter (streaming)"
                    )
                # OpenRouter supports native async streaming
                return await make_openrouter_request_openai_stream_async(
                    messages, model_id, **call_kwargs
                )

            # Opening the stream is where a provider rejects max_tokens; retry
            # that once with the maximum it states (see _call_provider).
            stream = await acall_with_output_limit_retry(
                _open_stream, kwargs, provider_name, model_id
            )
            # Record BYOK status only on successful stream creation, and only
            # when the provider client took the customer's key.
            self.is_byok = self._byok_served(byok_token, provider_name)
        except CircuitBreakerError as e:
            # Circuit breaker is open - provider temporarily unavailable
            logger.warning(
                f"[ChatHandler] Circuit breaker open (streaming): provider={e.provider}, "
                f"state={e.state.value}, model={model_id}"
            )

            # Get circuit breaker state for retry_after calculation
            from src.services.circuit_breaker import get_circuit_breaker

            breaker = get_circuit_breaker(e.provider)
            state_info = breaker.get_state()
            retry_after = state_info.get("seconds_until_retry", 60)

            # Create detailed circuit breaker error
            error_response = DetailedErrorFactory.provider_unavailable(
                provider=e.provider,
                model=model_id,
                retry_after=retry_after,
                circuit_breaker_state=e.state.value,
                request_id=self.request_id,
            )

            raise HTTPException(
                status_code=error_response.error.status,
                detail=error_response.dict(exclude_none=True),
            )
        except HTTPException:
            raise
        except Exception as e:
            # Same rule as _call_provider: a rejected PLATFORM key is a 503
            # provider_unavailable, never left for failover to turn into
            # "model not found". Everything else propagates unchanged; the
            # route maps it.
            from src.services.provider_failover import (
                _map_provider_error_impl,
                provider_credentials_unavailable,
            )

            if self._platform_credential_rejected(
                _map_provider_error_impl(provider_name, model_id, e), byok_token
            ):
                raise provider_credentials_unavailable(provider_name, model_id) from e
            raise
        finally:
            # Clear the BYOK binding before yielding any chunks.
            self._unbind_byok(byok_token)

        # Iterate outside the BYOK binding — the key was already applied when the
        # stream was created above.
        if is_sync_stream:
            async for chunk in _iterate_sync_stream(stream):
                yield chunk
        else:
            async for chunk in stream:
                yield chunk

    def _apply_byok_fee(self, cost: float) -> float:
        """Return the amount to bill, applying the BYOK routing fee when applicable.

        When the request was served on the customer's own provider key
        (``self.is_byok``), the inference cost was paid on their upstream account,
        so we bill only ``byok_routing_fee(cost)`` (a fraction, default 0) instead
        of the full credit cost. Otherwise the cost is unchanged.
        """
        if not getattr(self, "is_byok", False):
            return cost
        from src.services.byok import byok_routing_fee

        fee = byok_routing_fee(cost)
        logger.info(
            "[ChatHandler] BYOK request: billing routing fee $%.6f instead of upstream "
            "cost $%.6f (request_id=%s)",
            fee,
            cost,
            self.request_id,
        )
        return fee

    async def _charge_user(
        self,
        cost: float,
        model_name: str,
        prompt_tokens: int,
        completion_tokens: int,
        defer_usage_record: bool = False,
    ) -> None:
        """
        Charge user credits or track trial usage.

        Args:
            cost: Cost in USD to charge
            model_name: Model used
            prompt_tokens: Input tokens
            completion_tokens: Output tokens

        Raises:
            Exception: If credit deduction fails
        """
        # Anonymous requests are not charged
        if self.is_anonymous:
            logger.debug("[ChatHandler] Skipping charge for anonymous request")
            return

        total_tokens = prompt_tokens + completion_tokens

        # Server-minted billing correlation ref (threat model G4/L7): prefer
        # request.state.billing_ref (set by RequestIDMiddleware, independent of
        # any client input); fall back to this handler's own instance-level
        # uuid4 if unavailable (e.g. invoked outside the normal middleware
        # stack). Either way it's never client-controlled. This is the value
        # deduct_credits uses as its idempotency key -- passing it is what
        # makes get_transaction_by_request_id's double-charge guard apply here.
        billing_ref = self._billing_ref() or self.request_id

        if cost <= 0:
            # deduct_credits returns at once for a zero cost (free model, a
            # BYOK request with no routing fee), so the hold is never settled.
            await self._release_discount_hold()

        # The provider has already generated this response, so a balance too
        # small for the final charge must never mean charging nothing: it is
        # charged in full and the rest recorded as an unpaid balance
        # (CREDIT_DEBT_ENABLED) or, with that off, the balance is drained to
        # zero and the shortfall reported (see deduct_credits).
        debt_kwargs = {"allow_debt": True}

        # Deduct credits
        try:
            await asyncio.to_thread(
                deduct_credits,
                self.api_key,
                cost,
                f"Chat completion - {model_name}",
                {
                    "model": model_name,
                    "total_tokens": total_tokens,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cost_usd": cost,
                    "request_id": billing_ref,
                },
                billing_ref,
                **debt_kwargs,
            )

            # Record usage for analytics. It is not billing (deduct_credits above
            # is), so a non-streaming response need not wait for the insert.
            elapsed_ms = int((time.monotonic() - self.start_time) * 1000)
            usage_args = (self.user["id"], self.api_key, model_name, total_tokens, cost, elapsed_ms)
            if defer_usage_record and self.background_tasks:
                self.background_tasks.add_task(record_usage, *usage_args)
            else:
                await asyncio.to_thread(record_usage, *usage_args)

            logger.debug(
                f"[ChatHandler] Charged ${cost:.6f} for {total_tokens} tokens "
                f"(user_id={self.user.get('id')})"
            )
        except Exception as e:
            logger.error(f"[ChatHandler] Credit deduction failed: {e}")
            # A refused or failed charge settles nothing: free the hold too.
            await self._release_discount_hold()
            raise
        # Settled by the draw inside deduct_credits (or there was none); the
        # charge also removed this request's credit hold.
        self._discount_hold_ref = None
        self._credit_hold_ref = None

    def _save_request_record(
        self,
        model_name: str,
        provider_name: str,
        input_tokens: int,
        output_tokens: int,
        status: str = "completed",
        error_message: str | None = None,
        cost_usd: float = 0.0,
        input_cost_usd: float = 0.0,
        output_cost_usd: float = 0.0,
        cancelled: bool = False,
        job_line: dict | None = None,
    ) -> None:
        """
        Log request metadata to chat_completion_requests table.

        Args:
            model_name: Model used
            provider_name: Provider used
            input_tokens: Prompt tokens
            output_tokens: Completion tokens
            status: Request status (completed, failed, partial)
            error_message: Error message if failed
            job_line: v2 usage-line facts for a job key: ``output`` (visible text),
                ``tokens_reasoning``, ``finish_reason``, ``priced_model``,
                ``usage_estimated``
        """
        elapsed_ms = int((time.monotonic() - self.start_time) * 1000)

        # pricing_source enum (per migration 20260115000001):
        # 'calculated' = computed from model_pricing on a successful billable call
        # 'free'       = legitimate zero-cost call (e.g. OpenRouter :free models)
        # Failed/errored requests inherit the DB default ('calculated') with cost=0.
        if status == "completed":
            pricing_source = "calculated" if cost_usd > 0 else "free"
        else:
            pricing_source = "calculated"  # DB default; tokens/cost will be 0

        save_kwargs = {
            # Same billing_ref used for credit deduction (see _charge_user) so
            # chat_completion_requests and credit_transactions rows for the
            # same request share one join key (threat model G4).
            "request_id": self._billing_ref() or self.request_id,
            "model_name": model_name,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "processing_time_ms": elapsed_ms,
            "cost_usd": cost_usd,
            "input_cost_usd": input_cost_usd,
            "output_cost_usd": output_cost_usd,
            "pricing_source": pricing_source,
            "status": status,
            "error_message": error_message,
            "user_id": self.user.get("id") if self.user else None,
            "provider_name": provider_name,
            "model_id": None,
            "api_key_id": self.user.get("key_id") if self.user else None,
            "is_anonymous": self.is_anonymous,
        }

        # Caller-supplied attribution, recorded at the call rather than
        # reconstructed afterwards. Only set when a tag was actually sent, so
        # an untagged call's row is byte-identical to what it was before --
        # attribution is opt-in and must never change an existing caller.
        tag = extract_request_tag(self.request)
        if tag:
            save_kwargs["metadata"] = {"tag": tag}

        # Client aborted the stream: still a billed, completed row (tokens were
        # consumed upstream) but flagged so analytics can tell it was partial.
        if cancelled:
            save_kwargs["metadata"] = {**save_kwargs.get("metadata", {}), "cancelled": True}

        # Request-scoped BackgroundTasks never run when the response was
        # cancelled, so a cancelled row is written directly.
        if self.background_tasks and not cancelled:
            self.background_tasks.add_task(save_chat_completion_request_with_cost, **save_kwargs)
        else:
            save_chat_completion_request_with_cost(**save_kwargs)

        # Inference-escrow usage line; a no-op unless this is a job-scoped key.
        # Same billing_ref as the request row, so the two join.
        if status == "completed" and not self.is_anonymous:
            job_args = (
                self.user,
                model_name,
                provider_name,
                input_tokens,
                output_tokens,
                cost_usd,
                save_kwargs["request_id"] or "",
            )
            job_kwargs = self._job_line_kwargs(save_kwargs["request_id"], job_line)
            if is_job_key_name(self.user.get("key_name") if self.user else None):
                # Written by _flush_job_line() before the response is released, never
                # as a response background task: a client that closes the job as soon
                # as it has its answer would otherwise seal a record missing this line.
                self._pending_job_line = (job_args, job_kwargs)

        logger.debug(
            f"[ChatHandler] Saved request record: request_id={self.request_id}, "
            f"status={status}, tokens={input_tokens}+{output_tokens}"
        )

    async def _flush_job_line(self) -> None:
        """Append the pending job usage line (see _save_request_record). Off the event
        loop; record_job_usage never raises."""
        pending, self._pending_job_line = self._pending_job_line, None
        if pending is not None:
            args, kwargs = pending
            await asyncio.to_thread(record_job_usage, *args, **kwargs)

    def _job_line_kwargs(self, request_id: str | None, job_line: dict | None) -> dict[str, Any]:
        """v2 fields for record_job_usage; {} unless this is a job key.

        Computes the content fingerprint here, in memory, and exposes it on
        ``request.state`` so the route can return it as X-Gatewayz-Content-Hash.
        """
        if not job_line or not self._records_v2():
            return {}
        content_hash = job_usage_v2.ZERO_HASH
        if self._client_messages is not None:
            content_hash = job_usage_v2.content_hash(
                self._client_messages, job_line.get("output") or ""
            )
            self.content_hash = content_hash
            state = getattr(self.request, "state", None)
            if state is not None:
                state.gatewayz_content_hash = content_hash
            self._keep_for_disputes(request_id, job_line.get("output") or "", content_hash)
        return {
            "request_id": request_id,
            "tokens_reasoning": int(job_line.get("tokens_reasoning") or 0),
            "finish_reason": job_line.get("finish_reason"),
            "content_hash": content_hash,
            "priced_model": job_line.get("priced_model"),
            "usage_estimated": bool(job_line.get("usage_estimated")),
        }

    def _keep_for_disputes(self, request_id: str | None, output: str, content_hash: str) -> None:
        """Opt-in dispute vault: keep this request's bundle, encrypted, until the
        job's dispute window closes. Only when the client sent
        X-Gatewayz-Dispute-Vault: on; off the request path when a background
        task runner is available (services/dispute_vault.py)."""
        try:
            from src.services import dispute_vault
            from src.services.job_usage import JOB_KEY_PREFIX

            if not dispute_vault.opted_in(self.request) or not dispute_vault.enabled():
                return
            job_id = (self.user or {}).get("key_name", "")[len(JOB_KEY_PREFIX) :]
            args = (job_id, request_id, self._client_messages, output, content_hash)
            if self.background_tasks:
                self.background_tasks.add_task(dispute_vault.store, *args)
            else:
                dispute_vault.store(*args)
        except Exception as e:  # the vault must never cost the request its usage line
            logger.error("dispute vault: not scheduled for %s: %s", request_id, e)

    async def process(self, request: InternalChatRequest) -> InternalChatResponse:
        """
        Process a non-streaming chat completion request.

        This is the SINGLE implementation used by ALL chat endpoints for
        non-streaming requests. It handles the complete pipeline:
        1. User context initialization
        2. Model transformation
        3. Provider selection and API call
        4. Token usage extraction
        5. Cost calculation
        6. Credit deduction
        7. Request logging
        8. Response formatting

        Args:
            request: Internal chat request (already converted from external format)

        Returns:
            InternalChatResponse with all metadata populated

        Raises:
            ValueError: If user is invalid or has insufficient credits
            Exception: Provider or system errors
        """
        try:
            # Step 1: Initialize user context
            await self._initialize_user_context()
            await self._capture_client_messages()

            logger.info(
                f"[ChatHandler] Processing request: model={request.model}, "
                f"messages={len(request.messages)}, user_id={self.user.get('id') if self.user else 'anonymous'}"
            )

            # Step 1.5: Convert internal messages to OpenAI format for provider clients
            messages = [
                {
                    "role": msg.role,
                    "content": msg.content,
                    **({"name": msg.name} if msg.name else {}),
                    **({"tool_call_id": msg.tool_call_id} if msg.tool_call_id else {}),
                    **({"tool_calls": msg.tool_calls} if msg.tool_calls else {}),
                }
                for msg in request.messages
            ]

            # Step 1.6: Pre-flight credit check (may cap max_tokens to affordable limit)
            self._estimate_inputs = {"tools": request.tools, "tool_choice": request.tool_choice}
            with phase("handler_credit_check"):
                effective_max_tokens = await self._check_credit_sufficiency(
                    model_id=request.model,
                    messages=messages,
                    max_tokens=request.max_tokens,
                    **self._estimate_inputs,
                )

            # Step 2: Build provider kwargs
            kwargs = {
                "temperature": request.temperature,
                "max_tokens": effective_max_tokens,
                "top_p": request.top_p,
                "frequency_penalty": request.frequency_penalty,
                "presence_penalty": request.presence_penalty,
                "stop": request.stop,
                "tools": request.tools,
                "tool_choice": request.tool_choice,
                "parallel_tool_calls": request.parallel_tool_calls,
                "response_format": request.response_format,
                "n": request.n,
                "seed": request.seed,
                "logprobs": request.logprobs,
                "top_logprobs": request.top_logprobs,
                "logit_bias": request.logit_bias,
                "stream_options": request.stream_options,
                "user": request.user,
            }
            # Remove None values
            kwargs = {k: v for k, v in kwargs.items() if v is not None}
            # Upstream identity firewall (docs/security/ANONYMITY_THREAT_MODEL.md
            # G1): strip client-supplied identity passthrough fields before any
            # provider ever sees this dict. Must be the last thing done to
            # `kwargs` before it reaches a provider client.
            kwargs = scrub_upstream_kwargs(kwargs, billing_ref=self._billing_ref())

            # Try using provider selector for multi-provider models
            selector = get_selector()

            # Check if model is in multi-provider registry
            model_in_registry = selector.registry.get_model(request.model) is not None

            if model_in_registry:
                # Validator keys: every hop the selector might take must serve the
                # requested model. Checked up front -- refusing inside execute_fn
                # would count as a provider failure and trip its circuit breaker.
                self._enforce_validator_registry_hops(selector, request.model)

                # Use intelligent routing with failover for multi-provider models
                with phase("handler_provider_call"):
                    result = await asyncio.to_thread(
                        selector.execute_with_failover,
                        model_id=request.model,
                        execute_fn=lambda provider_name, provider_model_id: self._call_provider(
                            provider_name, provider_model_id, messages, **kwargs
                        ),
                    )

                if not result["success"]:
                    error_msg = result.get("error", "All providers failed")
                    logger.error(f"[ChatHandler] All providers failed: {error_msg}")
                    # Save failed request
                    self._save_request_record(
                        model_name=request.model,
                        provider_name="unknown",
                        input_tokens=0,
                        output_tokens=0,
                        status="failed",
                        error_message=error_msg,
                    )
                    # Re-raise the attempt's own HTTPException (chosen so a
                    # fallback's "model not found" cannot mask a rejected
                    # platform key) instead of flattening it into text.
                    from fastapi import HTTPException

                    selected = result.get("exception")
                    if isinstance(selected, HTTPException):
                        raise selected
                    raise Exception(error_msg)

                # Extract provider response
                provider_response = result["response"]
                provider_used = result["provider"]
                provider_model_id = result.get("provider_model_id", request.model)
            else:
                # Use provider hint from chat.py (already detected from model ID + catalog)
                # Falls back to detect_provider_from_model_id if no hint
                from src.services.model_transformations import (
                    detect_provider_from_model_id,
                    transform_model_id,
                )

                provider_used = (
                    request.provider or detect_provider_from_model_id(request.model) or "openrouter"
                )
                provider_model_id = transform_model_id(request.model, provider_used)
                enforce_same_model(self.user, request.model, provider_model_id)
                logger.info(
                    f"[ChatHandler] Model {request.model} not in registry, "
                    f"using provider='{provider_used}', model_id='{provider_model_id}'"
                )
                # The provider clients are synchronous. Called inline, the upstream
                # round trip blocked the event loop: with one worker, every other
                # request waited for it (production 2026-10-27: 8 concurrent
                # requests took ~8 s each instead of ~1 s). The registry branch
                # above already runs _call_provider in a thread.
                with phase("handler_provider_call"):
                    provider_response = await asyncio.to_thread(
                        self._call_provider, provider_used, provider_model_id, messages, **kwargs
                    )

            logger.info(
                f"[ChatHandler] Provider call successful: provider={provider_used}, "
                f"model={provider_model_id}"
            )

            # Step 4: Extract token usage from response
            # (_rfield handles both OpenAI-SDK objects and dict-shaped responses, e.g. Vertex.)
            usage = _rfield(provider_response, "usage")
            if usage:
                prompt_tokens = _rfield(usage, "prompt_tokens", 0) or 0
                # Reasoning a provider reports outside completion_tokens (xAI) is
                # billed at the completion rate upstream; bill it here too.
                completion_tokens = billed_completion_tokens(
                    usage, prompt_tokens, _rfield(usage, "completion_tokens", 0) or 0
                )
            else:
                prompt_tokens = 0
                completion_tokens = 0
            # Hidden reasoning inside the billed completion count (cost disputes).
            _, reasoning_tokens = job_usage_v2.split_completion_tokens(
                usage, prompt_tokens, completion_tokens
            )

            # Prompt-cache accounting. Cache reads cost a fraction of full input
            # tokens; billing them at the input rate is the difference between
            # beating and losing to the provider's direct pricing.
            from src.services.pricing.cache_pricing import (
                cache_write_split,
                extract_cache_tokens,
            )

            cache_read_tokens, cache_write_tokens = extract_cache_tokens(usage)
            # One-hour cache writes are priced above five-minute ones.
            cache_write_tokens, cache_write_1h_tokens = cache_write_split(
                usage,
                cache_write_tokens,
                bool(cache_write_tokens) and self._one_hour_cache_requested(messages),
            )

            # Extract response content
            choices = _rfield(provider_response, "choices")
            if choices:
                choice = choices[0]
                message = _rfield(choice, "message")
                if not message:
                    raise ValueError("Provider response missing message")

                content = _rfield(message, "content", "")
                finish_reason = _rfield(choice, "finish_reason", "stop")
                tool_calls = _tool_calls_as_dicts(_rfield(message, "tool_calls"))
                # Reasoning models (Kimi, DeepSeek-R1, ...) return their reasoning
                # next to the answer. It is billed as output, so pass it on
                # instead of dropping it.
                message_reasoning = _rfield(message, "reasoning_content") or _rfield(
                    message, "reasoning"
                )
            else:
                raise ValueError("Provider response missing choices")

            # Token estimation fallback if provider didn't return usage data
            _count_usage_source(provider_used, "non_stream", prompt_tokens, completion_tokens)
            usage_estimated = prompt_tokens == 0 and completion_tokens == 0
            if usage_estimated:
                # Everything the response produced (text, tool-call arguments,
                # reasoning) and everything the request sent, never less input
                # than the pre-check estimated.
                reasoning_text = _rfield(message, "reasoning_content") or _rfield(
                    message, "reasoning"
                )
                completion_tokens = max(
                    1,
                    estimate_output_tokens(
                        content if isinstance(content, str) else None,
                        tool_calls,
                        reasoning_text if isinstance(reasoning_text, str) else "",
                    ),
                )
                prompt_tokens = max(1, self._estimate_input_tokens(messages))
                logger.info(
                    f"[ChatHandler] No usage data from provider {provider_used}, estimated "
                    f"{prompt_tokens} prompt + {completion_tokens} completion tokens"
                )

            total_tokens = prompt_tokens + completion_tokens

            # Step 5: Calculate cost (loss-proof: never bill below the served provider)
            priced: dict = {}
            with phase("handler_cost"):
                cost, input_cost, output_cost = await asyncio.to_thread(
                    _loss_proof_cost_split,
                    request.model,
                    provider_model_id,
                    prompt_tokens,
                    completion_tokens,
                    cache_read_tokens,
                    cache_write_tokens,
                    provider_used,
                    priced=priced,
                    **(
                        {"cache_write_1h_tokens": cache_write_1h_tokens}
                        if cache_write_1h_tokens
                        else {}
                    ),
                )

            logger.debug(
                f"[ChatHandler] Cost calculation: total=${cost:.6f}, "
                f"input=${input_cost:.6f}, output=${output_cost:.6f}"
            )

            # BYOK: bill a routing fee instead of the full upstream cost when the
            # request was served on the customer's own key. cost flows into the
            # request record and response below, so they reflect the billed amount.
            cost = self._apply_byok_fee(cost)

            # Step 6: Charge user (before responding: billing stays exact)
            with phase("handler_charge"):
                await self._charge_user(
                    cost, request.model, prompt_tokens, completion_tokens, defer_usage_record=True
                )

            # Step 7: Save request record
            self._save_request_record(
                model_name=request.model,
                provider_name=provider_used,
                input_tokens=prompt_tokens,
                output_tokens=completion_tokens,
                status="completed",
                cost_usd=cost,
                input_cost_usd=input_cost,
                output_cost_usd=output_cost,
                job_line={
                    "output": content or "",
                    "tokens_reasoning": reasoning_tokens,
                    "finish_reason": finish_reason,
                    "priced_model": priced.get("model"),
                    "usage_estimated": usage_estimated,
                },
            )
            await self._flush_job_line()

            # Step 8: Return InternalChatResponse with all metadata
            elapsed_ms = int((time.monotonic() - self.start_time) * 1000)

            response = InternalChatResponse(
                id=self.request_id,
                model=request.model,
                content=content or "",
                finish_reason=finish_reason,
                usage=InternalUsage(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    # InternalUsage allows extras; these are surfaced to the
                    # client so a caller can verify their cache breakpoints
                    # actually hit rather than trusting the bill.
                    **(
                        {
                            "cache_read_input_tokens": cache_read_tokens,
                            "cache_creation_input_tokens": cache_write_tokens,
                            "prompt_tokens_details": {"cached_tokens": cache_read_tokens},
                        }
                        if (cache_read_tokens or cache_write_tokens)
                        else {}
                    ),
                ),
                cost_usd=cost,
                input_cost_usd=input_cost,
                output_cost_usd=output_cost,
                provider_used=provider_used,
                processing_time_ms=elapsed_ms,
                tool_calls=tool_calls,
                reasoning_content=(
                    message_reasoning if isinstance(message_reasoning, str) else None
                ),
            )

            logger.info(
                f"[ChatHandler] Request completed successfully: "
                f"tokens={total_tokens}, cost=${cost:.6f}, time={elapsed_ms}ms"
            )

            return response

        except Exception as e:
            # Log error and save failed request
            logger.error(f"[ChatHandler] Request failed: {e}", exc_info=True)
            # Not billed (or billing itself failed): free the discount hold.
            await self._release_discount_hold()

            # Save failed request metadata
            self._save_request_record(
                model_name=request.model,
                provider_name="unknown",
                input_tokens=0,
                output_tokens=0,
                status="failed",
                error_message=format_error_for_persistence(e),
            )

            raise

    def _spawn_billing_task(self, coro):
        """Run ``coro`` as a detached task that outlives request cancellation."""
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:  # no running loop (generator finalised at shutdown)
            coro.close()
            logger.error(
                "[ChatHandler] Could not schedule stream billing: no running loop "
                f"(request_id={self.request_id})"
            )
            return None
        _BILLING_TASKS.add(task)

        def _done(t):
            _BILLING_TASKS.discard(t)
            if not t.cancelled() and t.exception() is not None:
                logger.error(
                    f"[ChatHandler] Detached stream billing failed "
                    f"(request_id={self.request_id}): {t.exception()}"
                )

        task.add_done_callback(_done)
        return task

    async def _run_shielded_billing(self, **kwargs) -> None:
        """Bill in a detached task and await it shielded from cancellation."""
        task = self._spawn_billing_task(self._bill_stream(**kwargs))
        if task is not None:
            await asyncio.shield(task)

    async def _bill_stream(
        self,
        *,
        model: str,
        provider_used: str,
        provider_model_id: str,
        messages: list[dict],
        accumulated_content: str,
        prompt_tokens: int,
        completion_tokens: int,
        cache_read_tokens: int,
        cache_write_tokens: int,
        cancelled: bool,
        tokens_reasoning: int = 0,
        finish_reason: str | None = None,
        cache_write_1h_tokens: int = 0,
        early_usage: dict | None = None,
        tool_call_text: str = "",
        reasoning_text: str = "",
        errored: bool = False,
    ) -> None:
        """Estimate usage if needed, charge the user and save the request row.

        Idempotent per handler (``_stream_billed``) and, across processes, on
        the billing_ref passed to ``deduct_credits``. ``cancelled`` marks a
        client abort and ``errored`` a provider error after output was sent:
        usage is whatever streamed so far (estimated if the provider's usage
        chunk never arrived). ``finish_reason`` is the last chunk's, or
        ``cancelled`` / ``timeout`` / ``error`` when the stream was cut short;
        ``tokens_reasoning`` is hidden reasoning inside ``completion_tokens``.

        When the provider's final usage never arrived: input is the usage the
        provider reported at the start of the stream (``early_usage``) if any,
        else the estimate of every input the request sent, never below the
        pre-check's estimate; output is estimated from the text, tool-call
        arguments (``tool_call_text``) and reasoning text streamed.
        """
        if self._stream_billed:
            return
        self._stream_billed = True
        cut_short = cancelled or errored

        # Step 6: Token estimation fallback if provider didn't provide usage
        _count_usage_source(provider_used, "stream", prompt_tokens, completion_tokens)
        usage_estimated = prompt_tokens == 0 and completion_tokens == 0
        if usage_estimated:
            produced = estimate_output_tokens(accumulated_content, tool_call_text, reasoning_text)
            # A stream cut short may legitimately have produced no output yet.
            completion_tokens = produced if cut_short else max(1, produced)
            early = early_usage if isinstance(early_usage, dict) else {}
            early_prompt = int(early.get("prompt_tokens") or 0)
            if early_prompt > 0:
                # The provider's own input count, reported when the stream began.
                from src.services.pricing.cache_pricing import (
                    cache_write_split,
                    extract_cache_tokens,
                )

                prompt_tokens = early_prompt
                cache_read_tokens, cache_write_tokens = extract_cache_tokens(early)
                cache_write_tokens, cache_write_1h_tokens = cache_write_split(
                    early,
                    cache_write_tokens,
                    bool(cache_write_tokens) and self._one_hour_cache_requested(messages),
                )
                completion_tokens = max(completion_tokens, int(early.get("completion_tokens") or 0))
            else:
                prompt_tokens = max(1, self._estimate_input_tokens(messages))

            logger.info(
                f"[ChatHandler] No usage data from provider, estimated "
                f"{prompt_tokens} prompt + {completion_tokens} completion tokens"
                f"{' (client cancelled)' if cancelled else ''}"
                f"{' (provider error)' if errored else ''}"
            )

        # Step 7: Calculate cost and charge user after stream completes
        # (loss-proof: never bill below the provider that actually served)
        priced: dict = {}
        cost, input_cost, output_cost = await asyncio.to_thread(
            _loss_proof_cost_split,
            model,
            provider_model_id,
            prompt_tokens,
            completion_tokens,
            cache_read_tokens,
            cache_write_tokens,
            provider_used,
            priced=priced,
            **({"cache_write_1h_tokens": cache_write_1h_tokens} if cache_write_1h_tokens else {}),
        )

        logger.debug(f"[ChatHandler] Streaming cost: ${cost:.6f}")

        # BYOK: bill a routing fee instead of the full upstream cost.
        cost = self._apply_byok_fee(cost)

        await self._charge_user(cost, model, prompt_tokens, completion_tokens)
        # The request counter and rate-limit token usage, as the non-streaming
        # path records them; once per stream (guarded by _stream_billed above).
        await self._record_key_usage(prompt_tokens + completion_tokens)

        # Step 8: Save request record
        self._save_request_record(
            model_name=model,
            provider_name=provider_used,
            input_tokens=prompt_tokens,
            output_tokens=completion_tokens,
            status="completed",
            # A stream cut short (cancel or provider error) is written at once:
            # request-scoped background tasks do not run for it.
            cancelled=cut_short,
            cost_usd=cost,
            input_cost_usd=input_cost,
            output_cost_usd=output_cost,
            job_line={
                "output": accumulated_content,
                "tokens_reasoning": 0 if usage_estimated else tokens_reasoning,
                "finish_reason": (
                    "error" if errored else ("cancelled" if cancelled else finish_reason)
                ),
                "priced_model": priced.get("model"),
                "usage_estimated": usage_estimated,
            },
        )
        await self._flush_job_line()

        logger.info(
            f"[ChatHandler] Streaming request completed: "
            f"tokens={prompt_tokens + completion_tokens}, cost=${cost:.6f}"
        )

    async def _record_key_usage(self, total_tokens: int) -> None:
        """Count this request against its API key: the key's request counter
        and the rate-limit token usage, when STREAM_KEY_USAGE_ENABLED is on.
        Never raises."""
        from src.config.config import Config

        if self.is_anonymous or not self.api_key or not Config.STREAM_KEY_USAGE_ENABLED:
            return
        try:
            from src.db import api_keys as api_keys_db

            await asyncio.to_thread(api_keys_db.increment_api_key_usage, self.api_key)
        except Exception as e:  # noqa: BLE001 - bookkeeping must never break billing
            logger.warning(f"[ChatHandler] API key usage counter update failed: {e}")
        try:
            from src.db import rate_limits as rate_limits_db

            await asyncio.to_thread(
                rate_limits_db.update_rate_limit_usage, self.api_key, int(total_tokens)
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[ChatHandler] Rate-limit usage update failed: {e}")

    async def process_stream(
        self, request: InternalChatRequest
    ) -> AsyncIterator[InternalStreamChunk]:
        """
        Process a streaming chat completion request.

        This is the SINGLE implementation used by ALL chat endpoints for
        streaming requests. It handles:
        1. User context initialization
        2. Model transformation and provider selection
        3. Streaming from provider
        4. Yielding normalized internal chunks
        5. Token tracking during stream
        6. Post-stream cost calculation and charging
        7. Request logging

        Args:
            request: Internal chat request with stream=True

        Yields:
            InternalStreamChunk objects as they arrive from provider

        Raises:
            ValueError: If user is invalid or has insufficient credits
            Exception: Provider or system errors
        """
        prompt_tokens = 0
        completion_tokens = 0
        cache_read_tokens = 0
        cache_write_tokens = 0
        provider_used = None
        provider_model_id = None
        messages: list[dict] = []
        accumulated_content = ""  # For token estimation fallback
        chunk_count = 0
        stream_started = False  # True once an upstream call may have consumed tokens
        reasoning_tokens = 0  # hidden reasoning inside completion_tokens (job usage lines)
        last_finish_reason: str | None = None  # the real one, for job usage lines
        cache_write_1h_tokens = 0  # one-hour part of cache_write_tokens
        early_usage: dict | None = None  # input usage reported as the stream began
        tool_call_text = ""  # streamed tool-call names and arguments (usage fallback)
        reasoning_text = ""  # streamed reasoning text (usage fallback)
        output_sent = False  # True once a chunk reached the caller: no failover after

        try:
            # Step 1: Initialize user context
            await self._initialize_user_context()
            await self._capture_client_messages()

            logger.info(
                f"[ChatHandler] Processing streaming request: model={request.model}, "
                f"messages={len(request.messages)}, user_id={self.user.get('id') if self.user else 'anonymous'}"
            )

            # Step 2: Prepare messages and kwargs (provider selector handles model transformation)
            messages = [
                {
                    "role": msg.role,
                    "content": msg.content,
                    **({"name": msg.name} if msg.name else {}),
                    **({"tool_call_id": msg.tool_call_id} if msg.tool_call_id else {}),
                    **({"tool_calls": msg.tool_calls} if msg.tool_calls else {}),
                }
                for msg in request.messages
            ]

            # Step 2.5: Pre-flight credit check (streaming, may cap max_tokens)
            self._estimate_inputs = {"tools": request.tools, "tool_choice": request.tool_choice}
            effective_max_tokens = await self._check_credit_sufficiency(
                model_id=request.model,
                messages=messages,
                max_tokens=request.max_tokens,
                **self._estimate_inputs,
            )

            kwargs = {
                "temperature": request.temperature,
                "max_tokens": effective_max_tokens,
                "top_p": request.top_p,
                "frequency_penalty": request.frequency_penalty,
                "presence_penalty": request.presence_penalty,
                "stop": request.stop,
                "tools": request.tools,
                "tool_choice": request.tool_choice,
                "parallel_tool_calls": request.parallel_tool_calls,
                "response_format": request.response_format,
                "n": request.n,
                "seed": request.seed,
                "logprobs": request.logprobs,
                "top_logprobs": request.top_logprobs,
                "logit_bias": request.logit_bias,
                "stream_options": request.stream_options,
                "user": request.user,
            }
            kwargs = {k: v for k, v in kwargs.items() if v is not None}
            # Upstream identity firewall -- see the non-streaming call site above.
            kwargs = scrub_upstream_kwargs(kwargs, billing_ref=self._billing_ref())

            # Check if model is in multi-provider registry
            selector = get_selector()
            model_in_registry = selector.registry.get_model(request.model) is not None

            if model_in_registry:
                # Use multi-provider routing for models in registry
                primary_provider = await asyncio.to_thread(
                    selector.registry.select_provider, request.model
                )

                if not primary_provider:
                    raise ValueError(f"No provider found for model {request.model}")

                provider_used = primary_provider.name
                provider_model_id = primary_provider.model_id
                enforce_same_model(self.user, request.model, provider_model_id)
            else:
                # Use provider hint from chat.py (already detected from model ID + catalog)
                from src.services.model_transformations import (
                    detect_provider_from_model_id,
                    transform_model_id,
                )

                provider_used = (
                    request.provider or detect_provider_from_model_id(request.model) or "openrouter"
                )
                provider_model_id = transform_model_id(request.model, provider_used)
                enforce_same_model(self.user, request.model, provider_model_id)
                logger.info(
                    f"[ChatHandler] Model {request.model} not in registry, "
                    f"using provider='{provider_used}', model_id='{provider_model_id}' (streaming)"
                )

            logger.info(
                f"[ChatHandler] Streaming from provider={provider_used}, model={provider_model_id}"
            )

            # Ask for the usage chunk where the provider is known to accept it, so
            # the stream is billed on the provider's counts rather than len/4.
            # Whether the CLIENT sees a usage chunk still follows its own request.
            wants_usage = client_wants_usage(request.stream_options)
            if (provider_used or "").lower() in _STREAM_USAGE_PROVIDERS:
                so = kwargs.get("stream_options") or {}
                if hasattr(so, "model_dump"):
                    so = so.model_dump(exclude_none=True)
                kwargs["stream_options"] = {**dict(so), "include_usage": True}

            # Step 3: Stream from provider
            stream = self._call_provider_stream(
                provider_used, provider_model_id, messages, **kwargs
            )

            # Validate stream before iteration
            if stream is None:
                raise ValueError(
                    f"Provider {provider_used} returned None instead of stream for model {provider_model_id}"
                )

            stream_started = True

            # Step 5: Yield normalized chunks

            # FREEZE FIX: Set wall-clock deadline before entering the streaming loop.
            # A hung provider that sends headers then goes silent will hold this coroutine
            # (and therefore the entire event loop) indefinitely without this guard.
            _stream_deadline = time.monotonic() + _MAX_STREAM_DURATION

            try:
                async for provider_chunk in stream:
                    # CRITICAL: Check for client disconnect to prevent zombie requests (499)
                    if self.request and await self.request.is_disconnected():
                        logger.warning(
                            f"[ChatHandler] Client disconnected during stream (request_id={self.request_id})"
                        )
                        last_finish_reason = "cancelled"
                        break

                    # FREEZE FIX: Wall-clock deadline — abort if provider stream exceeds limit.
                    if time.monotonic() > _stream_deadline:
                        _elapsed = time.monotonic() - (_stream_deadline - _MAX_STREAM_DURATION)
                        logger.error(
                            f"[STREAM WATCHDOG] ChatInferenceHandler stream exceeded "
                            f"{_MAX_STREAM_DURATION}s ({_elapsed:.1f}s elapsed) for "
                            f"provider={provider_used}, model={provider_model_id}. Terminating."
                        )
                        last_finish_reason = "timeout"
                        break

                    chunk_count += 1

                    # Input usage a provider reports as the stream begins (no
                    # choices, nothing for the caller): billed if the final
                    # usage never arrives.
                    chunk_early = _rfield(provider_chunk, EARLY_INPUT_USAGE_FIELD)
                    if isinstance(chunk_early, dict):
                        early_usage = chunk_early

                    # Usage first, whatever else the chunk carries: OpenAI's
                    # include_usage chunk has `choices: []`, and reading usage only
                    # inside the choices branch dropped it, billing the stream on
                    # the len/4 estimate instead.
                    chunk_usage = _rfield(provider_chunk, "usage")
                    if chunk_usage:
                        prompt_tokens = _rfield(chunk_usage, "prompt_tokens", 0) or 0
                        completion_tokens = billed_completion_tokens(
                            chunk_usage,
                            prompt_tokens,
                            _rfield(chunk_usage, "completion_tokens", 0) or 0,
                        )
                        # Hidden reasoning inside the billed count (job usage lines).
                        _, reasoning_tokens = job_usage_v2.split_completion_tokens(
                            chunk_usage, prompt_tokens, completion_tokens
                        )
                        from src.services.pricing.cache_pricing import (
                            cache_write_split,
                            extract_cache_tokens,
                        )

                        cache_read_tokens, cache_write_tokens = extract_cache_tokens(chunk_usage)
                        cache_write_tokens, cache_write_1h_tokens = cache_write_split(
                            chunk_usage,
                            cache_write_tokens,
                            bool(cache_write_tokens) and self._one_hour_cache_requested(messages),
                        )

                    # Extract delta content
                    # (_rfield handles both OpenAI-SDK objects and dict-shaped chunks, e.g. Vertex.)
                    choices = _rfield(provider_chunk, "choices")
                    if choices:
                        choice = choices[0]
                        delta = _rfield(choice, "delta")
                        chunk_finish_reason = _rfield(choice, "finish_reason")

                        # Emit when the chunk carries a delta or a terminating finish_reason.
                        # A finish-only chunk has an empty delta ({}) — must not be dropped.
                        if delta is not None or chunk_finish_reason is not None:
                            content = _rfield(delta, "content")
                            role = _rfield(delta, "role")
                            tool_calls = _tool_calls_as_dicts(_rfield(delta, "tool_calls"))

                            if content:
                                accumulated_content += content
                            if chunk_finish_reason is not None:
                                last_finish_reason = chunk_finish_reason
                            # Tool-call arguments and reasoning are output too
                            # (only used when the provider reports no usage).
                            for call in tool_calls or []:
                                fn = call.get("function") if isinstance(call, dict) else None
                                if isinstance(fn, dict):
                                    tool_call_text += str(fn.get("name") or "")
                                    tool_call_text += str(fn.get("arguments") or "")
                            delta_reasoning = _rfield(delta, "reasoning_content") or _rfield(
                                delta, "reasoning"
                            )
                            if isinstance(delta_reasoning, str):
                                reasoning_text += delta_reasoning

                            # Yield internal chunk
                            internal_chunk = InternalStreamChunk(
                                id=self.request_id,
                                model=request.model,
                                created=int(time.time()),
                                content=content,
                                reasoning_content=(
                                    delta_reasoning if isinstance(delta_reasoning, str) else None
                                ),
                                role=role,
                                finish_reason=chunk_finish_reason,
                                tool_calls=tool_calls,
                                usage=_internal_usage(
                                    prompt_tokens,
                                    completion_tokens,
                                    cache_read_tokens,
                                    cache_write_tokens,
                                ),
                            )

                            output_sent = True
                            yield internal_chunk

                    elif chunk_usage and wants_usage:
                        # A usage-only chunk the client asked for (include_usage).
                        yield InternalStreamChunk(
                            id=self.request_id,
                            model=request.model,
                            created=int(time.time()),
                            usage=_internal_usage(
                                prompt_tokens,
                                completion_tokens,
                                cache_read_tokens,
                                cache_write_tokens,
                            ),
                        )

            finally:
                # FREEZE FIX: Always release the underlying provider connection back to the pool.
                # Without this, an aborted/timed-out stream holds the httpx connection open,
                # exhausting the connection pool and eventually freezing new requests.
                try:
                    if hasattr(stream, "aclose"):
                        await stream.aclose()
                    elif hasattr(stream, "close"):
                        stream.close()
                except Exception:
                    pass  # Never let cleanup block the generator teardown

            logger.debug(f"[ChatHandler] Streamed {chunk_count} chunks")

            # Steps 6-8: estimate usage if needed, charge, save the request record.
            # Shielded: if the client cancels while the charge is in flight the
            # deduction still completes (it runs as its own task).
            await self._run_shielded_billing(
                model=request.model,
                provider_used=provider_used,
                provider_model_id=provider_model_id,
                messages=messages,
                accumulated_content=accumulated_content,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                cancelled=False,
                tokens_reasoning=reasoning_tokens,
                finish_reason=last_finish_reason,
                cache_write_1h_tokens=cache_write_1h_tokens,
                early_usage=early_usage,
                tool_call_text=tool_call_text,
                reasoning_text=reasoning_text,
            )

        except (asyncio.CancelledError, GeneratorExit):
            # Client disconnected / task cancelled mid-stream. Neither is an
            # Exception, so the handler below never sees them -- and without
            # this the tokens the provider already generated were never charged.
            # Bill what was accumulated so far, in a task that survives the
            # cancellation, then let the cancellation continue.
            if not stream_started and (
                self._discount_hold_ref is not None or self._credit_hold_ref is not None
            ):
                # Cancelled before any provider call: nothing will be billed.
                self._spawn_billing_task(self._release_discount_hold())
            if stream_started and not self._stream_billed and not self.is_anonymous:
                self._spawn_billing_task(
                    self._bill_stream(
                        model=request.model,
                        provider_used=provider_used,
                        provider_model_id=provider_model_id,
                        messages=messages,
                        accumulated_content=accumulated_content,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        cache_read_tokens=cache_read_tokens,
                        cache_write_tokens=cache_write_tokens,
                        cancelled=True,
                        tokens_reasoning=reasoning_tokens,
                        cache_write_1h_tokens=cache_write_1h_tokens,
                        early_usage=early_usage,
                        tool_call_text=tool_call_text,
                        reasoning_text=reasoning_text,
                    )
                )
            raise

        except Exception as e:
            # Log error and save failed request
            logger.error(f"[ChatHandler] Streaming request failed: {e}", exc_info=True)

            # A provider error after output reached the caller: bill what was
            # produced, as a client cancel does (once: _stream_billed). Before
            # any output the request may still fail over to another provider,
            # which bills under the same billing ref, so nothing is billed here.
            produced = (
                accumulated_content
                or tool_call_text
                or reasoning_text
                or prompt_tokens
                or completion_tokens
                or early_usage
            )
            if (
                stream_started
                and output_sent
                and produced
                and not self._stream_billed
                and not self.is_anonymous
            ):
                billed = False
                try:
                    await self._run_shielded_billing(
                        model=request.model,
                        provider_used=provider_used,
                        provider_model_id=provider_model_id,
                        messages=messages,
                        accumulated_content=accumulated_content,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        cache_read_tokens=cache_read_tokens,
                        cache_write_tokens=cache_write_tokens,
                        cancelled=False,
                        tokens_reasoning=reasoning_tokens,
                        finish_reason="error",
                        cache_write_1h_tokens=cache_write_1h_tokens,
                        early_usage=early_usage,
                        tool_call_text=tool_call_text,
                        reasoning_text=reasoning_text,
                        errored=True,
                    )
                    billed = True
                except Exception as bill_error:  # noqa: BLE001 - the provider error wins
                    logger.error(
                        f"[ChatHandler] Billing after a provider error failed "
                        f"(request_id={self.request_id}): {bill_error}"
                    )
                if billed:
                    # Its request record was written by the billing above.
                    raise

            # Not billed (or billing itself failed): free the discount hold.
            await self._release_discount_hold()

            # Save failed request metadata
            self._save_request_record(
                model_name=request.model,
                provider_name=provider_used or "unknown",
                input_tokens=prompt_tokens,
                output_tokens=completion_tokens,
                status="failed",
                error_message=format_error_for_persistence(e),
            )

            raise
