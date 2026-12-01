"""Keep a request's max_tokens within what the serving model can produce.

Clients such as Claude Code send a large ``max_tokens`` (32k-64k) whatever the
model. Providers that cap output lower reject that outright instead of
generating less, e.g. Groq::

    max_tokens must be less than or equal to `16384`, the maximum value for
    `max_tokens` is less than the `context_window` for this model

so the caller got a 400 for a request we could have served. Three layers fix it:

1. ``clamp_request_max_tokens`` (route, before the credit pre-check): lowers
   ``req.max_tokens`` to the largest output any provider of the model allows,
   so the pre-check, the hold and the spend cap price the clamped request.
2. ``clamp_output_tokens`` (per provider attempt): lowers ``max_tokens`` /
   ``max_completion_tokens`` to THAT provider's limit and to the room left in
   its context window.
3. ``call_with_output_limit_retry``: when a provider still answers 400 saying
   max_tokens must be <= N, retry once with N. Never more than once.

Limits come only from what a provider reported in its catalog
(``metadata.max_output_tokens_reported``, filled by the catalog sync) plus the
small table below. Unknown means "do not clamp": the seeded max_output_tokens
column holds family guesses (gpt-4o 4096, claude-sonnet-4 8192) that would cut
real output, so it is not used here.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

TOKEN_LIMIT_KEYS = ("max_tokens", "max_completion_tokens")

# Limits we know before the next catalog sync records them, keyed by
# (provider slug, provider model id). Only values a provider has stated:
#   groq qwen/qwen3.8-27b -- Groq 400, 2026-12-01: "max_tokens must be less
#   than or equal to `16384`" (context_window 131072).
# Anything else is left to the sync (Groq reports max_completion_tokens).
KNOWN_OUTPUT_LIMITS: dict[tuple[str, str], int] = {
    ("groq", "qwen/qwen3.8-27b"): 16384,
}


def _manual_limit(provider: str, model_id: str) -> int | None:
    from src.services.model_capabilities_cache import strip_provider_prefix

    slug = (provider or "").strip().lower()
    return KNOWN_OUTPUT_LIMITS.get((slug, strip_provider_prefix(model_id, slug)))


def provider_output_limit(provider: str | None, model_id: str | None) -> int | None:
    """Max output tokens for ``model_id`` on ``provider``, or None if unknown."""
    if not provider or not model_id:
        return None
    try:
        from src.services.model_capabilities_cache import get_provider_output_limit

        limit = get_provider_output_limit(provider, model_id)
    except Exception as exc:  # cache unavailable: fall back to the table
        logger.debug("output limit lookup failed for %s/%s: %s", provider, model_id, exc)
        limit = None
    return limit or _manual_limit(provider, model_id)


def model_output_limit(model_id: str | None) -> int | None:
    """Largest output any provider of ``model_id`` allows, when ALL of them are known.

    Used before the provider is chosen. If one provider's limit is unknown it
    might allow more, so the answer is None (no clamp) rather than a guess.
    """
    if not model_id:
        return None
    try:
        from src.services.model_capabilities_cache import get_model_provider_output_limits

        providers = get_model_provider_output_limits(model_id)
    except Exception as exc:
        logger.debug("model output limit lookup failed for %s: %s", model_id, exc)
        return None
    if not providers:
        return None
    limits = []
    for slug, limit in providers.items():
        limit = limit or _manual_limit(slug, model_id)
        if limit is None:
            return None
        limits.append(limit)
    return max(limits)


def _context_room(provider: str, model_id: str, input_tokens: int | None) -> int | None:
    if not input_tokens or input_tokens <= 0:
        return None
    try:
        from src.services.model_capabilities_cache import get_provider_context_length

        context = get_provider_context_length(provider, model_id)
    except Exception:
        return None
    if not context:
        return None
    room = context - input_tokens
    return room if room > 0 else None


def clamp_output_tokens(
    provider: str | None,
    model_id: str | None,
    kwargs: dict[str, Any],
    input_tokens: int | None = None,
) -> dict[str, Any]:
    """Return ``kwargs`` with max_tokens / max_completion_tokens clamped for this provider.

    Clamps to the provider's reported output limit and, when that limit is
    known, also to ``context_length - input_tokens`` if that is smaller and
    positive. Returns the same dict when nothing changes, a copy otherwise (the
    caller's dict is shared across failover attempts and is never mutated).
    """
    if not kwargs or not any(isinstance(kwargs.get(k), int) for k in TOKEN_LIMIT_KEYS):
        return kwargs
    limit = provider_output_limit(provider, model_id)
    if limit is None:
        return kwargs
    room = _context_room(provider, model_id, input_tokens)
    if room is not None:
        limit = min(limit, room)
    clamped = None
    for key in TOKEN_LIMIT_KEYS:
        value = kwargs.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > limit:
            clamped = clamped if clamped is not None else dict(kwargs)
            clamped[key] = limit
            logger.info(
                "Clamped %s %s -> %s for provider=%s model=%s (model output limit)",
                key,
                value,
                limit,
                provider,
                model_id,
            )
    return clamped if clamped is not None else kwargs


def clamp_request_max_tokens(req: Any) -> int | None:
    """Lower ``req.max_tokens`` to the model's known output limit (before routing).

    Returns the clamped value, or None when nothing changed.
    """
    requested = getattr(req, "max_tokens", None)
    if not isinstance(requested, int) or isinstance(requested, bool):
        return None
    limit = model_output_limit(getattr(req, "model", None))
    if limit is None or requested <= limit:
        return None
    req.max_tokens = limit
    logger.info(
        "Clamped max_tokens %s -> %s for model=%s (model output limit)",
        requested,
        limit,
        getattr(req, "model", None),
    )
    return limit


# --- Fallback: parse the limit out of a provider's 400 ------------------------

# max_new_tokens is left out: TGI-style hosts use it in "inputs + max_new_tokens
# must be <= <context>", where the number is the whole window, not the output cap.
_TOKEN_PARAM = r"(?:max_tokens|max_completion_tokens|max_output_tokens)"
_NUM = r"`?'?\"?(\d[\d,]*)"
# Groq / OpenAI-compatible: "max_tokens must be less than or equal to `16384`",
# "... must be <= 8192", "max_tokens must be at most 4096", "... cannot exceed 8192".
_LE_RE = re.compile(
    _TOKEN_PARAM
    + r"`?'?\"?[^.\n]{0,60}?(?:less than or equal to|<=|≤|at most|not exceed|"
    + r"cannot exceed|can't exceed|must not exceed|no more than|maximum (?:value )?(?:is|of))\s*"
    + _NUM,
    re.IGNORECASE,
)
# OpenAI: "This model supports at most 16384 completion tokens".
_SUPPORTS_RE = re.compile(
    r"supports at most\s*" + _NUM + r"\s*(?:completion|output)\s*tokens", re.IGNORECASE
)
# Anthropic: "max_tokens: 100000 > 64000, which is the maximum allowed number of
# output tokens for claude-...".
_GT_RE = re.compile(
    _TOKEN_PARAM + r"`?:?\s*\d[\d,]*\s*>\s*" + _NUM + r"[^.\n]{0,40}maximum", re.IGNORECASE
)


# vLLM (DeepInfra and other OpenAI-compatible hosts): "This model's maximum
# context length is 131072 tokens. However, you requested 140000 tokens (8000 in
# the messages, 132000 in the completion)" -> output room = 131072 - 8000.
_CONTEXT_RE = re.compile(
    r"maximum context length is\s*(\d[\d,]*)\s*tokens[^()]{0,200}\(\s*(\d[\d,]*)\s*in the "
    r"messages,\s*\d[\d,]*\s*in the completion\)",
    re.IGNORECASE,
)
_MENTIONS_OUTPUT_RE = re.compile(
    r"max_tokens|max_completion_tokens|max_output_tokens|completion tokens|output tokens|"
    r"in the completion",
    re.IGNORECASE,
)


def _to_int(text: str) -> int | None:
    try:
        value = int(text.replace(",", ""))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def parse_output_limit_error(message: Any) -> int | None:
    """The N in a provider error saying max_tokens must be <= N, else None."""
    if message is None:
        return None
    text = str(message)
    if not _MENTIONS_OUTPUT_RE.search(text):
        return None
    for pattern in (_LE_RE, _GT_RE, _SUPPORTS_RE):
        match = pattern.search(text)
        if match:
            return _to_int(match.group(1))
    match = _CONTEXT_RE.search(text)
    if match:
        context, used = _to_int(match.group(1)), _to_int(match.group(2))
        if context and used and context > used:
            return context - used
    return None


def _requested_tokens(kwargs: dict[str, Any]) -> int | None:
    values = [kwargs.get(k) for k in TOKEN_LIMIT_KEYS]
    ints = [v for v in values if isinstance(v, int) and not isinstance(v, bool)]
    return max(ints) if ints else None


def _error_text(exc: BaseException) -> str:
    parts = [str(exc)]
    detail = getattr(exc, "detail", None)
    if detail is not None:
        parts.append(str(detail))
    body = getattr(exc, "body", None)
    if body is not None:
        parts.append(str(body))
    response = getattr(exc, "response", None)
    text = getattr(response, "text", None) if response is not None else None
    if isinstance(text, str):
        parts.append(text)
    return " ".join(parts)


def retry_kwargs_for_output_limit_error(
    exc: BaseException, kwargs: dict[str, Any]
) -> dict[str, Any] | None:
    """kwargs to retry with when ``exc`` says max_tokens must be <= N, else None.

    Only when N is positive and below what was requested, so a retry always
    asks for less than the failed attempt.
    """
    requested = _requested_tokens(kwargs)
    if requested is None:
        return None
    limit = parse_output_limit_error(_error_text(exc))
    if limit is None or limit >= requested:
        return None
    retry = dict(kwargs)
    for key in TOKEN_LIMIT_KEYS:
        value = retry.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > limit:
            retry[key] = limit
    return retry


def call_with_output_limit_retry(
    call: Callable[[dict[str, Any]], Any],
    kwargs: dict[str, Any],
    provider: str | None = None,
    model_id: str | None = None,
) -> Any:
    """``call(kwargs)``; if the provider rejects max_tokens with a stated
    maximum, retry ONCE with that maximum. Any other error, or a second
    failure, propagates unchanged."""
    try:
        return call(kwargs)
    except Exception as exc:
        retry = retry_kwargs_for_output_limit_error(exc, kwargs)
        if retry is None:
            raise
        logger.info(
            "Provider %s rejected max_tokens for model %s; retrying once with %s",
            provider,
            model_id,
            _requested_tokens(retry),
        )
    return call(retry)


async def acall_with_output_limit_retry(
    call: Callable[[dict[str, Any]], Any],
    kwargs: dict[str, Any],
    provider: str | None = None,
    model_id: str | None = None,
) -> Any:
    """Async form of :func:`call_with_output_limit_retry` (``call`` returns an awaitable)."""
    try:
        return await call(kwargs)
    except Exception as exc:
        retry = retry_kwargs_for_output_limit_error(exc, kwargs)
        if retry is None:
            raise
        logger.info(
            "Provider %s rejected max_tokens for model %s; retrying once with %s",
            provider,
            model_id,
            _requested_tokens(retry),
        )
    return await call(retry)
