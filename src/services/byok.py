"""BYOK routing/billing logic — Phase 5 of the direct-supply pivot.

Helpers the inference paths use:
  * ``byok_enabled`` — deployment flag gating all BYOK work (zero hot-path cost off).
  * ``resolve_byok_key`` — a customer's decrypted own key for a provider, or None.
  * ``resolve_provider_key`` — prefer a customer's own key, else the platform key.
  * ``byok_routing_fee`` — the fee charged (instead of credit debit) when a
    request is served on a customer's key.

Key injection uses a provider-scoped context variable (``byok_context``): the
handler sets it around a provider call, and the key-resolution points
(``gateway_registry.get_provider_api_key``, the OpenRouter clients, the
OpenAI-compatible adapter and the Anthropic clients) read it via
``get_byok_key_for`` and substitute the customer's key. This avoids threading
an ``api_key`` argument through every provider client. The context is copied
into ``asyncio.to_thread`` workers automatically, so sync provider clients see
it too.

Billing: a request is billed as BYOK (routing fee only) ONLY when the provider
client actually took the customer's key -- ``get_byok_key_for`` marks the
binding used when it hands the key out (:func:`byok_key_used`). A provider
whose client reads the platform key never marks it, so the request is billed
at the normal rate: Gatewayz never pays for a request billed fee-only.

See docs/BUSINESS_PIVOT_DIRECT_SUPPLY.md Phase 5.
"""

import contextvars
import logging
import os

logger = logging.getLogger(__name__)


class ByokBinding:
    """The customer key bound for one provider call. ``used`` turns True when a
    provider client takes the key (see get_byok_key_for). Shared by reference
    with the worker threads the call runs in, so a sync client marking it is
    seen by the handler."""

    __slots__ = ("provider_slug", "api_key", "used")

    def __init__(self, provider_slug: str, api_key: str) -> None:
        self.provider_slug = provider_slug
        self.api_key = api_key
        self.used = False


# The BYOK binding in effect for the running request, or None.
_byok_context: contextvars.ContextVar[ByokBinding | None] = contextvars.ContextVar(
    "byok_context", default=None
)


def byok_enabled() -> bool:
    """True if BYOK is enabled for this deployment (env BYOK_ENABLED, default off).

    Read via Config so .env files and test overrides apply; falls back to the raw
    env var if Config is unavailable.
    """
    try:
        from src.config import Config

        return bool(getattr(Config, "BYOK_ENABLED", False))
    except Exception:
        return os.getenv("BYOK_ENABLED", "false").strip().lower() in ("1", "true", "yes")


class ByokToken:
    """What :func:`set_byok_context` returns: the context-variable token plus
    the binding it set."""

    __slots__ = ("var_token", "binding")

    def __init__(self, var_token, binding: ByokBinding) -> None:
        self.var_token = var_token
        self.binding = binding


def set_byok_context(provider_slug: str, api_key: str) -> ByokToken:
    """Bind *api_key* as the BYOK key for *provider_slug* for the current context.

    Returns a token to pass to :func:`reset_byok_context` in a ``finally`` block
    and to :func:`byok_key_used` to learn whether the provider took the key.
    """
    binding = ByokBinding(provider_slug, api_key)
    return ByokToken(_byok_context.set(binding), binding)


def reset_byok_context(token) -> None:
    """Undo a prior :func:`set_byok_context` using its token."""
    var_token = token.var_token if isinstance(token, ByokToken) else token
    try:
        _byok_context.reset(var_token)
    except (ValueError, LookupError, TypeError):
        # Token from a different context (e.g. reset in a worker thread). Clearing
        # is best-effort; a stale value cannot leak across requests because the
        # context is per-request.
        _byok_context.set(None)


def byok_key_used(token) -> bool:
    """True when a provider client took the customer's key during the call
    bound by *token*. False for None, anything that is not a BYOK token, and a
    binding no client read: such a request ran on the platform key and must
    be billed in full."""
    binding = getattr(token, "binding", None)
    return isinstance(binding, ByokBinding) and binding.used


def get_byok_key_for(provider_slug: str) -> str | None:
    """Return the BYOK key bound for *provider_slug* in the current context, else None.

    Provider-scoped so a key bound for one provider is never used for another
    (e.g. during failover to a different upstream). Call this only where the
    returned key is then used for the upstream call: it marks the binding
    used, which is what lets the request be billed as BYOK.
    """
    binding = _byok_context.get()
    if binding is not None and binding.provider_slug == provider_slug:
        binding.used = True
        return binding.api_key
    return None


def resolve_byok_key(user_id: int | None, provider_slug: str) -> str | None:
    """Return the customer's decrypted own key for *provider_slug*, or None.

    Never raises — a lookup/decryption failure logs and returns None so inference
    falls back to the platform key.
    """
    if user_id is None:
        return None
    try:
        from src.db.user_provider_keys import get_decrypted_provider_key

        return get_decrypted_provider_key(user_id, provider_slug) or None
    except Exception as e:  # never let BYOK lookup break inference
        logger.warning("BYOK resolve failed for %s: %s", provider_slug, e)
        return None


def resolve_provider_key(user_id: int | None, provider_slug: str) -> tuple[str | None, bool]:
    """Resolve the API key to use for an upstream call to *provider_slug*.

    Returns ``(key, is_byok)``:
      * the customer's decrypted BYOK key when they have one (is_byok=True), else
      * the platform key from the gateway registry (is_byok=False), else
      * ``(None, False)`` when neither exists.
    """
    byok = resolve_byok_key(user_id, provider_slug)
    if byok:
        return byok, True

    try:
        from src.services.gateway_registry import get_provider_api_key

        return get_provider_api_key(provider_slug), False
    except Exception:
        return None, False


def byok_routing_fee(upstream_cost: float) -> float:
    """Fee charged for serving a request on a customer's own key.

    ``upstream_cost`` is the computed provider-side cost of the request (already
    paid on the customer's upstream account). We bill only a fraction of it as a
    routing fee. Rate is env-driven (``BYOK_ROUTING_FEE_RATE``), default 0.0,
    clamped to [0, 0.5].
    """
    try:
        rate = max(0.0, min(0.5, float(os.getenv("BYOK_ROUTING_FEE_RATE", "0.0"))))
    except (TypeError, ValueError):
        rate = 0.0
    if upstream_cost <= 0:
        return 0.0
    return round(upstream_cost * rate, 6)


# ---------------------------------------------------------------------------
# Which providers can serve on a customer's key, and checking a key
# ---------------------------------------------------------------------------

# Providers whose inference client reads the key through get_byok_key_for
# (besides the OpenAI-compatible adapters without a pooled client factory,
# added in byok_capable_providers). A key stored for any other provider would
# never be used, so registering one is refused.
_BYOK_CLIENT_PROVIDERS = frozenset({"anthropic", "openrouter"})

ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models?limit=1"
OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
KEY_CHECK_TIMEOUT_SECONDS = 10.0


def byok_capable_providers() -> frozenset[str]:
    """Provider slugs whose client serves a request on a bound customer key."""
    slugs = set(_BYOK_CLIENT_PROVIDERS)
    try:
        from src.services.providers.adapter_configs import ADAPTER_CONFIGS

        slugs.update(slug for slug, cfg in ADAPTER_CONFIGS.items() if cfg.client_factory is None)
    except Exception as e:  # noqa: BLE001 - fall back to the fixed set
        logger.warning("BYOK capability lookup failed: %s", type(e).__name__)
    return frozenset(slugs)


def provider_supports_byok(provider_slug: str) -> bool:
    return (provider_slug or "").lower() in byok_capable_providers()


def _key_check_request(provider_slug: str, api_key: str) -> tuple[str, dict[str, str]] | None:
    """(url, headers) of a cheap authenticated read for the provider, or None."""
    if provider_slug == "anthropic":
        return ANTHROPIC_MODELS_URL, {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    if provider_slug == "openrouter":
        # /models is public on OpenRouter; /key requires a valid key.
        return OPENROUTER_KEY_URL, {"Authorization": f"Bearer {api_key}"}
    try:
        from src.services.providers.adapter_configs import ADAPTER_CONFIGS

        cfg = ADAPTER_CONFIGS.get(provider_slug)
    except Exception:  # noqa: BLE001
        cfg = None
    if cfg is None or not cfg.base_url:
        return None
    return f"{cfg.base_url.rstrip('/')}/models", {"Authorization": f"Bearer {api_key}"}


async def verify_provider_key(provider_slug: str, api_key: str) -> bool | None:
    """Check a customer's key against the provider before it is stored.

    True: the provider accepted it. False: the provider rejected it (401/403).
    None: it could not be checked (no check for this provider, network error,
    unexpected status). The key itself is never logged."""
    request = _key_check_request((provider_slug or "").lower(), api_key)
    if request is None:
        return None
    url, headers = request
    try:
        import httpx

        async with httpx.AsyncClient(timeout=KEY_CHECK_TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers=headers)
    except Exception as e:  # noqa: BLE001
        logger.warning("BYOK key check for %s failed: %s", provider_slug, type(e).__name__)
        return None
    if response.status_code in (401, 403):
        return False
    if 200 <= response.status_code < 300:
        return True
    logger.warning("BYOK key check for %s returned HTTP %s", provider_slug, response.status_code)
    return None
