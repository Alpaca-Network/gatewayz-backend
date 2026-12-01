"""
Credit Pre-flight Check Service

This module provides credit sufficiency checking BEFORE making provider requests.
Following OpenAI's model: use max_tokens to calculate maximum possible cost,
then verify user has sufficient credits to cover that maximum.

This prevents:
- Users starting expensive requests they can't afford
- Revenue loss from uncollectable charges
- Poor UX from post-generation billing failures
"""

import logging
import math

from src.services.pricing import calculate_cost
from src.utils.token_estimator import (
    estimate_request_input_tokens,
    request_cache_write_multiplier,
)

logger = logging.getLogger(__name__)

# Default max_tokens fallback when no DB or pattern match is found
DEFAULT_MAX_TOKENS = 4096


# Where /v1/messages leaves its input estimate made from the client's original
# Anthropic body (request.state), for the pre-checks of the translated request.
INPUT_TOKENS_FLOOR_STATE = "gatewayz_input_tokens_floor"


def input_tokens_floor(request) -> int | None:
    """The input estimate a route made from the client's original request
    body (see INPUT_TOKENS_FLOOR_STATE), or None."""
    state = getattr(request, "state", None) if request is not None else None
    value = getattr(state, INPUT_TOKENS_FLOOR_STATE, None) if state is not None else None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


# Where /v1/messages leaves the highest cache-write multiplier its client body
# asks for (request.state; see request_cache_write_multiplier).
CACHE_WRITE_MULTIPLIER_STATE = "gatewayz_cache_write_multiplier"

# Anthropic counts input with its own tokenizer, which yields more tokens than
# the cl100k estimate for the same text (and the gap grows on newer models).
# The pre-check prices a Claude request's estimated input with this margin.
ANTHROPIC_INPUT_SAFETY_FACTOR = 1.15


def cache_write_multiplier(request) -> float:
    """The cache-write multiplier a route noted for the client's original
    body (see CACHE_WRITE_MULTIPLIER_STATE), or 1.0."""
    state = getattr(request, "state", None) if request is not None else None
    value = getattr(state, CACHE_WRITE_MULTIPLIER_STATE, None) if state is not None else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 1.0
    return max(1.0, min(float(value), 2.0))


def is_anthropic_model(model_id: str | None) -> bool:
    """True for a Claude model id in any of its spellings."""
    lowered = (model_id or "").lower()
    return "claude" in lowered or lowered.startswith("anthropic/")


def priced_input_tokens(model_id: str, input_tokens: int, cache_multiplier: float = 1.0) -> int:
    """The input token count the pre-check prices a request at.

    For a Claude model the estimate is raised by the tokenizer margin
    (ANTHROPIC_INPUT_SAFETY_FACTOR) and by the cache-write multiplier the
    request asks for (1.25x for five-minute breakpoints, 2x for one-hour
    ones), so the worst-case charge is covered before the request runs.
    Other models: unchanged."""
    if not is_anthropic_model(model_id):
        return input_tokens
    factor = ANTHROPIC_INPUT_SAFETY_FACTOR * max(1.0, float(cache_multiplier or 1.0))
    return max(input_tokens, math.ceil(input_tokens * factor))


def get_model_max_tokens(model_id: str) -> int:
    """
    Get the maximum output tokens for a model.

    Queries the in-memory model capabilities cache (DB-backed).
    Falls back to pattern matching against a hardcoded dict when the cache
    is unavailable or the model is not in the DB.

    Args:
        model_id: Model identifier (e.g., "gpt-4o", "claude-3-opus")

    Returns:
        Maximum output tokens for the model
    """
    try:
        from src.services.model_capabilities_cache import get_max_output_tokens

        return get_max_output_tokens(model_id, default=DEFAULT_MAX_TOKENS)
    except Exception:
        return DEFAULT_MAX_TOKENS


def _maximum_cost_parts(
    model_id: str,
    messages: list[dict],
    max_tokens: int | None,
    tools: list | None,
    tool_choice: object,
    input_tokens_floor: int | None,
    cache_write_multiplier: float | None,
) -> tuple[float, int, int, int]:
    """(max_cost, input_tokens, priced_input_tokens, max_output_tokens)."""
    input_tokens = estimate_request_input_tokens(messages, tools, tool_choice)
    if input_tokens_floor:
        input_tokens = max(input_tokens, int(input_tokens_floor))
    input_tokens = max(1, input_tokens)

    if max_tokens is not None and max_tokens > 0:
        max_output_tokens = max_tokens
    else:
        max_output_tokens = get_model_max_tokens(model_id)

    multiplier = max(
        float(cache_write_multiplier or 1.0),
        request_cache_write_multiplier(messages, tools),
    )
    priced_input = priced_input_tokens(model_id, input_tokens, multiplier)
    max_cost = calculate_cost(model_id, priced_input, max_output_tokens)

    logger.debug(
        f"Maximum cost calculation for {model_id}: "
        f"input_tokens={input_tokens} (priced as {priced_input}), "
        f"max_output_tokens={max_output_tokens}, max_cost=${max_cost:.6f}"
    )
    return max_cost, input_tokens, priced_input, max_output_tokens


def calculate_maximum_cost(
    model_id: str,
    messages: list[dict],
    max_tokens: int | None = None,
    *,
    tools: list | None = None,
    tool_choice: object = None,
    input_tokens_floor: int | None = None,
    cache_write_multiplier: float | None = None,
) -> tuple[float, int, int]:
    """
    Calculate the MAXIMUM possible cost for a request.

    This uses:
    - Every input token the request sends (messages, tool definitions, tool
      calls and results, images and documents; see
      ``estimate_request_input_tokens``)
    - Maximum output tokens (from request or model default)

    Args:
        model_id: Model to use
        messages: Chat messages
        max_tokens: Maximum output tokens (from request parameter)
        tools: Tool definitions sent with the request
        tool_choice: The request's tool_choice
        input_tokens_floor: An input estimate made from the client's original
            request body (``/v1/messages``); the larger of the two is used
        cache_write_multiplier: The cache-write multiplier the client's
            original body asks for (``/v1/messages``); markers in ``messages``
            and ``tools`` are also detected here

    Returns:
        Tuple of (max_cost, input_tokens, max_output_tokens). ``input_tokens``
        is the plain estimate; ``max_cost`` prices it with the Claude margin
        and cache-write multiplier (see priced_input_tokens).
    """
    max_cost, input_tokens, _, max_output_tokens = _maximum_cost_parts(
        model_id,
        messages,
        max_tokens,
        tools,
        tool_choice,
        input_tokens_floor,
        cache_write_multiplier,
    )
    return max_cost, input_tokens, max_output_tokens


def calculate_affordable_max_tokens(
    model_id: str,
    input_tokens: int,
    user_credits: float,
) -> int | None:
    """Calculate the maximum output tokens a user can afford.

    Subtracts the input cost from the user's balance, then divides the
    remainder by the per-token completion rate (with markup) to get the
    maximum affordable output tokens.

    Returns:
        Maximum affordable output tokens, or *None* if the user cannot
        afford any output at all.
    """
    from src.config.config import Config
    from src.services.pricing import get_model_pricing
    from src.services.pricing.pricing import apply_long_context_tier

    try:
        # Input cost includes markup via calculate_cost()
        input_cost = calculate_cost(model_id, input_tokens, 0)
    except ValueError:
        # Pricing anomaly for input — cannot estimate
        return None

    remaining = user_credits - input_cost
    if remaining <= 0:
        logger.debug(
            "User cannot afford output for %s: credits=%.6f, input_cost=%.6f",
            model_id,
            user_credits,
            input_cost,
        )
        return None

    pricing = apply_long_context_tier(model_id, get_model_pricing(model_id), input_tokens)
    completion_rate = pricing.get("completion", 0.0)
    markup = Config.PRICING_MARKUP

    effective_rate = completion_rate * markup
    if effective_rate <= 0:
        # Free output model — no cap needed
        return 2**31 - 1

    affordable = int(remaining / effective_rate)
    if affordable <= 0:
        return None

    logger.debug(
        "Affordable max_tokens for %s: %d (remaining=%.6f, rate=%.10f)",
        model_id,
        affordable,
        remaining,
        effective_rate,
    )
    return affordable


def check_credit_sufficiency(
    user_credits: float,
    max_cost: float,
    model_id: str,
    max_tokens: int,
    is_trial: bool = False,
    input_tokens: int = 0,
) -> dict[str, any]:
    """
    Check if user has sufficient credits for the maximum possible cost.

    When the user cannot afford the full ``max_tokens`` but CAN afford some
    output, returns ``allowed=True`` with a ``capped_max_tokens`` value that
    the caller should use instead.

    Args:
        user_credits: User's current credit balance
        max_cost: Maximum possible cost for the request
        model_id: Model being used
        max_tokens: Maximum output tokens
        is_trial: Whether user is on trial (trial users skip credit checks)
        input_tokens: Estimated input token count (for affordability calc)

    Returns:
        Dictionary with allowed, reason, max_cost, available_credits, and
        optionally capped_max_tokens / original_max_tokens.
    """
    # Check sufficiency — can afford full max_tokens
    if user_credits >= max_cost:
        return {
            "allowed": True,
            "reason": "Sufficient credits",
            "max_cost": max_cost,
            "available_credits": user_credits,
            "remaining_after_max": user_credits - max_cost,
        }

    # Cannot afford full max_tokens — check if partial output is affordable
    affordable = calculate_affordable_max_tokens(model_id, input_tokens, user_credits)

    if affordable is not None and affordable > 0:
        # User can afford some output — allow with capped max_tokens
        capped_cost = calculate_cost(model_id, input_tokens, affordable)
        logger.info(
            "Credit cap: %s max_tokens %d→%d (credits=%.4f, capped_cost=%.6f)",
            model_id,
            max_tokens,
            affordable,
            user_credits,
            capped_cost,
        )
        return {
            "allowed": True,
            "reason": "Capped max_tokens to affordable limit",
            "max_cost": capped_cost,
            "available_credits": user_credits,
            "original_max_tokens": max_tokens,
            "capped_max_tokens": affordable,
        }

    # Cannot afford any output at all — block
    shortfall = max_cost - user_credits
    return {
        "allowed": False,
        "reason": "Insufficient credits",
        "max_cost": max_cost,
        "available_credits": user_credits,
        "shortfall": shortfall,
        "capped_max_tokens": None,
        "suggestion": (
            f"Reduce max_tokens from {max_tokens} to lower the maximum cost, "
            f"or add ${shortfall:.4f} in credits."
        ),
    }


def estimate_and_check_credits(
    model_id: str,
    messages: list[dict],
    user_credits: float,
    max_tokens: int | None = None,
    is_trial: bool = False,
    *,
    tools: list | None = None,
    tool_choice: object = None,
    input_tokens_floor: int | None = None,
    cache_write_multiplier: float | None = None,
) -> dict[str, any]:
    """
    Complete pre-flight check: estimate maximum cost and verify sufficiency.

    This is the main entry point for credit pre-checks.

    Args:
        model_id: Model to use
        messages: Chat messages
        user_credits: User's current credit balance
        max_tokens: Maximum output tokens (from request)
        is_trial: Whether user is on trial
        tools / tool_choice / input_tokens_floor: see calculate_maximum_cost

    Returns:
        Dictionary with check results (see check_credit_sufficiency)

    Example:
        >>> result = estimate_and_check_credits(
        ...     "gpt-4o",
        ...     [{"role": "user", "content": "Hello"}],
        ...     user_credits=5.0,
        ...     max_tokens=1000
        ... )
        >>> if not result["allowed"]:
        ...     raise HTTPException(402, detail="Insufficient credits. Please add credits to continue.")
    """
    # Calculate maximum cost
    max_cost, input_tokens, priced_input, max_output_tokens = _maximum_cost_parts(
        model_id,
        messages,
        max_tokens,
        tools,
        tool_choice,
        input_tokens_floor,
        cache_write_multiplier,
    )

    # Check sufficiency (with affordability-based capping), pricing the input
    # the same way max_cost did.
    check_result = check_credit_sufficiency(
        user_credits,
        max_cost,
        model_id,
        max_output_tokens,
        is_trial,
        input_tokens=priced_input,
    )

    # Add token info to result
    check_result["input_tokens"] = input_tokens
    check_result["max_output_tokens"] = max_output_tokens

    return check_result
