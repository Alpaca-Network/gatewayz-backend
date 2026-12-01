"""
Dynamic model catalog synchronization service
Fetches models from all provider APIs and syncs to database
"""

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from src.config.supabase_config import get_client_for_query
from src.db.models_catalog_db import bulk_upsert_models, deactivate_models_by_provider
from src.db.providers_db import (
    create_provider,
    get_provider_by_slug,
)
from src.services.providers.alibaba_cloud_client import fetch_models_from_alibaba
from src.services.providers.anthropic_client import fetch_models_from_anthropic
from src.services.providers.cerebras_client import fetch_models_from_cerebras
from src.services.providers.deepinfra_catalog import fetch_models_from_deepinfra
from src.services.providers.deepseek_catalog import fetch_models_from_deepseek
from src.services.providers.featherless_client import fetch_models_from_featherless
from src.services.providers.fireworks_catalog import fetch_models_from_fireworks
from src.services.providers.google_vertex_catalog import fetch_models_from_google_vertex
from src.services.providers.groq_catalog import fetch_models_from_groq
from src.services.providers.meta_catalog import fetch_models_from_meta
from src.services.providers.minimax_catalog import fetch_models_from_minimax
from src.services.providers.moonshot_catalog import fetch_models_from_moonshot
from src.services.providers.novita_client import fetch_models_from_novita
from src.services.providers.openai_client import fetch_models_from_openai
from src.services.providers.opencode_catalog import fetch_models_from_opencode
from src.services.providers.openrouter_client import fetch_models_from_openrouter
from src.services.providers.sambanova_catalog import fetch_models_from_sambanova
from src.services.providers.together_catalog import fetch_models_from_together
from src.services.providers.xai_client import fetch_models_from_xai
from src.services.providers.xiaomi_catalog import fetch_models_from_xiaomi
from src.services.providers.zai_catalog import fetch_models_from_zai
from src.utils.pricing_normalization import (
    PricingFormat,
    get_provider_format,
    normalize_to_per_token,
)

logger = logging.getLogger(__name__)

# Provider latency tier baseline — defined once at module level so it isn't
# re-created on every call to extract_capabilities() (called ~17k times per sync).
# Tier 1 = ultra (<100ms), 2 = fast (<500ms), 3 = standard (default).
_PROVIDER_TIERS: dict[str, int] = {
    "groq": 1,
    "cerebras": 1,
    "fireworks": 2,
    "together": 2,
}


# FALLBACK — dynamic loader reads from DB first (Phase 2D).
# Kept as documented fallback for when DB / importlib lookup fails.
PROVIDER_FETCH_FUNCTIONS = _FALLBACK_FETCH_FUNCTIONS = {
    "openrouter": fetch_models_from_openrouter,
    "deepinfra": fetch_models_from_deepinfra,
    "featherless": fetch_models_from_featherless,
    "groq": fetch_models_from_groq,
    "fireworks": fetch_models_from_fireworks,
    "together": fetch_models_from_together,
    "alibaba": fetch_models_from_alibaba,
    "cerebras": fetch_models_from_cerebras,
    "google-vertex": fetch_models_from_google_vertex,
    "xai": fetch_models_from_xai,
    "novita": fetch_models_from_novita,
    # Additional providers that were missing
    "openai": fetch_models_from_openai,
    "anthropic": fetch_models_from_anthropic,
    # Recently added providers
    "zai": fetch_models_from_zai,
    # Tier-2 providers (Task 18)
    "deepseek": fetch_models_from_deepseek,
    "moonshot": fetch_models_from_moonshot,
    "minimax": fetch_models_from_minimax,
    "xiaomi": fetch_models_from_xiaomi,
    "meta": fetch_models_from_meta,
    "opencode": fetch_models_from_opencode,
    "sambanova": fetch_models_from_sambanova,
}


# Stale detection is skipped when a fetch looks partial. Below this many active
# models a provider is exempt from the 50% rule: deactivation already needs
# three consecutive misses, and a small provider retiring most of its models
# (Groq, 2026-10: 5 of 11 still served) must not be frozen out of cleanup.
STALE_GUARD_MIN_ACTIVE = 20


def _should_run_stale_detection(fetched: int, pre_sync_active: int) -> bool:
    if pre_sync_active <= 0 or fetched <= 0:
        return False
    if pre_sync_active < STALE_GUARD_MIN_ACTIVE:
        return True
    return fetched >= pre_sync_active * 0.5


def safe_decimal(value: Any) -> Decimal | None:
    """Safely convert a value to Decimal"""
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return Decimal(str(value))
        if isinstance(value, str):
            s = value.strip()
            if not s:
                return None
            # Parse directly first — Decimal natively handles scientific
            # notation (e.g. "5e-07"), which many provider APIs emit for
            # per-token prices. The char-stripping fallback below would
            # otherwise drop the "e" and corrupt the value.
            try:
                return Decimal(s)
            except ArithmeticError:
                pass
            # Fallback for currency-formatted strings ("$0.5", "1,234"):
            # keep digits, decimal point, sign, and exponent notation.
            cleaned = "".join(c for c in s if c.isdigit() or c in ".-+eE")
            if cleaned:
                return Decimal(cleaned)
        return None
    except (ValueError, TypeError, ArithmeticError):
        return None


def extract_modality(model: dict[str, Any]) -> str:
    """Extract modality from normalized model structure"""
    # Check metadata.architecture first (new location)
    metadata = model.get("metadata", {})
    if isinstance(metadata, dict):
        architecture = metadata.get("architecture")
        if isinstance(architecture, dict):
            modality = architecture.get("modality")
            if modality:
                return modality

    # Fallback to architecture field (deprecated, for backwards compatibility)
    architecture = model.get("architecture")
    if isinstance(architecture, dict):
        modality = architecture.get("modality")
        if modality:
            return modality

    # Check top-level modality field
    if model.get("modality"):
        return model["modality"]

    # Default to text->text
    return "text->text"


def extract_pricing(model: dict[str, Any]) -> dict[str, Decimal | None]:
    """Extract pricing from normalized model structure"""
    pricing = model.get("pricing", {})

    if not isinstance(pricing, dict):
        return {
            "prompt": None,
            "completion": None,
            "image": None,
            "request": None,
        }

    return {
        "prompt": safe_decimal(pricing.get("prompt")),
        "completion": safe_decimal(pricing.get("completion")),
        "image": safe_decimal(pricing.get("image")),
        "request": safe_decimal(pricing.get("request")),
    }


# Unambiguous names providers use for a model's maximum OUTPUT tokens in their
# /models listings (Groq and OpenAI-compatible hosts: max_completion_tokens).
# A bare "max_tokens" is left out on purpose: some listings use it for the
# context window.
_OUTPUT_LIMIT_KEYS = ("max_completion_tokens", "max_output_tokens", "max_output_length")


def _reported_output_limit(model: dict[str, Any]) -> int | None:
    """The max output tokens the provider itself reported for this model, if any.

    Looks at the normalized model, OpenRouter's ``top_provider`` and the raw
    provider entry every normalizer keeps (``raw_<gateway>``), so a provider
    that reports a limit is captured even when its normalizer does not map it.
    """
    sources: list[Any] = [model, model.get("top_provider")]
    gateway = model.get("source_gateway") or model.get("provider_slug")
    if gateway:
        raw = model.get(f"raw_{str(gateway).replace('-', '_')}")
        sources.extend([raw, raw.get("top_provider") if isinstance(raw, dict) else None])
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in _OUTPUT_LIMIT_KEYS:
            value = source.get(key)
            try:
                limit = int(value) if value is not None and not isinstance(value, bool) else 0
            except (TypeError, ValueError):
                limit = 0
            if limit > 0:
                return limit
    return None


def extract_capabilities(model: dict[str, Any]) -> dict[str, bool]:
    """Extract capability flags from normalized model.

    Capability resolution strategy (metadata-first, name-based fallback):
    1. Check explicit capability fields on the model dict (set by provider clients
       that have authoritative knowledge).
    2. Check architecture metadata (input_modalities for vision; supported_parameters
       for function calling) — derived from provider API responses.
    3. Fall back to model-name heuristics only when metadata is absent.
       Name-based detection is a last resort because it breaks for new models
       whose names don't follow the expected pattern.
    """
    # Check metadata.architecture first (new location)
    metadata = model.get("metadata", {})
    architecture = metadata.get("architecture") if isinstance(metadata, dict) else None

    # Fallback to architecture field (deprecated, for backwards compatibility)
    if not architecture:
        architecture = model.get("architecture", {})

    # Determine capabilities based on modality and architecture
    supports_streaming = model.get("supports_streaming", False)

    # --- supports_function_calling ---
    # Strategy: explicit field > supported_parameters metadata > name-based fallback
    if model.get("supports_function_calling") is not None:
        # Explicit flag set by provider client (authoritative)
        supports_function_calling = bool(model["supports_function_calling"])
    else:
        supported_params = model.get("supported_parameters") or []
        if isinstance(supported_params, list) and supported_params:
            # Provider API returned a parameter list — check for tool/function support
            supports_function_calling = any(
                p in supported_params
                for p in ("tools", "tool_choice", "function_call", "functions")
            )
        else:
            # Fall back to name-based detection only if metadata is missing.
            # This is approximate and may miss newly released models.
            model_id = (model.get("id") or model.get("slug") or "").lower()
            supports_function_calling = any(
                pattern in model_id
                for pattern in (
                    "gpt-4",
                    "gpt-3.5-turbo",
                    "claude-3",
                    "gemini",
                    "mistral",
                    "llama-3",
                )
            )

    # --- supports_vision ---
    # Strategy: explicit field > input_modalities metadata > name-based fallback
    if model.get("supports_vision") is not None:
        # Explicit flag set by provider client (authoritative)
        supports_vision = bool(model["supports_vision"])
    elif isinstance(architecture, dict) and architecture.get("input_modalities"):
        # Provider API returned input_modalities — use that (authoritative)
        input_modalities = architecture["input_modalities"]
        if isinstance(input_modalities, list):
            supports_vision = "image" in input_modalities
        else:
            supports_vision = False
    else:
        # Fall back to name-based detection only if metadata is missing.
        # This is approximate and may miss newly released vision models.
        model_id = (model.get("id") or model.get("slug") or "").lower()
        supports_vision = "vision" in model_id or "vl" in model_id

    # --- has_json_mode ---
    if model.get("has_json_mode") is not None:
        has_json_mode = bool(model["has_json_mode"])
    else:
        supported_params = model.get("supported_parameters") or []
        has_json_mode = isinstance(supported_params, list) and "response_format" in supported_params

    # --- is_reasoning ---
    model_id_lower = (model.get("id") or model.get("slug") or "").lower()
    raw_features = model.get("features") or []
    is_reasoning = (
        bool(model.get("is_reasoning"))
        or any(x in model_id_lower for x in ("o1-", "o3-", "o4-", "-r1", "reasoner", "-thinking"))
        or "thinking" in raw_features
    )

    # --- is_free ---
    is_free = bool(model.get("is_free")) or model_id_lower.endswith(":free")

    # --- max_output_tokens ---
    max_output_tokens = (
        model.get("max_output_tokens")
        or model.get("context_length_output")
        or (metadata.get("max_output_tokens") if isinstance(metadata, dict) else None)
        or _reported_output_limit(model)
    )
    if max_output_tokens is not None:
        try:
            max_output_tokens = int(max_output_tokens)
        except (TypeError, ValueError):
            max_output_tokens = None
        if max_output_tokens is not None and max_output_tokens <= 0:
            max_output_tokens = None

    # --- latency_tier ---
    # Use provider slug to assign a baseline tier; individual model p50 data
    # will be updated later by the health monitoring system.
    # _PROVIDER_TIERS is defined at module level (not inside this function)
    # to avoid re-allocating the dict for every model during bulk sync.
    raw_provider = model.get("provider_slug") or model.get("source_gateway") or ""
    latency_tier = _PROVIDER_TIERS.get(raw_provider.lower(), 3)

    return {
        "supports_streaming": supports_streaming,
        "supports_function_calling": supports_function_calling,
        "supports_vision": supports_vision,
        "has_json_mode": has_json_mode,
        "is_reasoning": is_reasoning,
        "is_free": is_free,
        "max_output_tokens": max_output_tokens,
        "latency_tier": latency_tier,
    }


def transform_normalized_model_to_db_schema(
    normalized_model: dict[str, Any],
    provider_id: int,
    provider_slug: str,
    *,
    provider_active: bool = True,
) -> dict[str, Any] | None:
    """
    Transform a normalized model (from fetch functions) to database schema

    Args:
        normalized_model: Model data from provider fetch function (already normalized)
        provider_id: Database provider ID
        provider_slug: Provider slug for context
        provider_active: Whether the serving provider is currently active/routable.
            Defaults to True for backward compatibility with existing call sites
            that pre-validate provider status before calling this function.

    Returns:
        Dictionary matching database schema or None if invalid
    """
    try:
        # CRITICAL: Extract provider_model_id FIRST (the provider's actual API identifier)
        # This is what the provider API expects (e.g., "openai/gpt-4", "gemini-1.5-pro-preview")
        provider_model_id = (
            normalized_model.get("provider_model_id")  # Explicit provider ID if set
            or normalized_model.get("id")  # Most providers use "id" field
            or normalized_model.get("slug")  # Some use "slug"
        )

        if not provider_model_id:
            logger.warning(
                f"[{provider_slug.upper()}] Model SKIPPED | "
                f"Reason: Missing provider_model_id | "
                f"Available keys: {list(normalized_model.keys())} | "
                f"Name: {normalized_model.get('name', 'N/A')}"
            )
            return None

        # Extract model_name (common display name - NOT necessarily unique)
        # This is just a human-readable name like "GPT-4", "Claude 3 Opus", etc.
        # Can be duplicate across providers (e.g., multiple providers may have "GPT-4")
        # Prefer name > id as fallback (id is provider-specific, so use as last resort)
        model_name = (
            normalized_model.get("name")  # Best: explicit display name
            or normalized_model.get("model_id")  # Legacy: old model_id field (being phased out)
            or normalized_model.get("id")  # Fallback: use provider ID if no display name
        )

        if not model_name:
            logger.warning(
                f"[{provider_slug.upper()}] Model SKIPPED | "
                f"Reason: Missing model_name | "
                f"Provider Model ID: {provider_model_id} | "
                f"Available keys: {list(normalized_model.keys())}"
            )
            return None

        # Safety validation: ensure name is clean even if normalization missed it
        from src.utils.model_name_validator import clean_model_name

        model_name = clean_model_name(model_name)

        # Extract description
        description = normalized_model.get("description")

        # Extract context length
        context_length = normalized_model.get("context_length")
        if context_length and isinstance(context_length, (int, str)):
            try:
                context_length = int(context_length)
            except (ValueError, TypeError):
                context_length = None

        # Extract modality
        modality = extract_modality(normalized_model)

        # Extract architecture info
        architecture = normalized_model.get("architecture")
        architecture_str = None
        if isinstance(architecture, dict):
            # Store relevant architecture info
            architecture_str = architecture.get("tokenizer") or architecture.get("instruct_type")

        # Extract pricing and normalize to per-token format
        pricing = extract_pricing(normalized_model)

        # Free models (e.g. :free suffix) must have zero pricing
        if normalized_model.get("is_free"):
            for field in ("prompt", "completion", "image", "request"):
                pricing[field] = Decimal("0")

        # Normalize pricing to per-token if the provider uses a different format
        # (e.g., per-1M for NEAR, DeepInfra, etc.)
        # This prevents storing inflated values in metadata.pricing_raw
        #
        # CRITICAL (North Star §4.2 unit-error landmine): pricing produced by
        # enrichment — tier "manual" (get_model_pricing), "database", or
        # "cross_reference" (OpenRouter) — is ALREADY per-token. Only inline
        # provider pricing (e.g. xai's hardcoded per-1M "5"/"15", which sets no
        # pricing_source) still needs normalization here. Re-normalizing enriched
        # pricing divides by the provider factor a SECOND time (per-1M => 1e-12),
        # silently making every closed-provider model ~1e6x too cheap.
        source_gateway = normalized_model.get("source_gateway", provider_slug)
        # Normalise separators before comparing: this guard once read
        # "cross_reference" while the enricher wrote "cross-reference", so it
        # never matched and every cross-referenced price was divided by the
        # provider factor twice — claude-opus-5 listed at 5E-12 instead of
        # 5E-6. Matching on a canonical form makes the check typo-proof.
        _pricing_source = str(normalized_model.get("pricing_source") or "").replace("-", "_")
        already_per_token = _pricing_source in ("manual", "database", "cross_reference")
        provider_format = get_provider_format(source_gateway)
        if not already_per_token and provider_format != PricingFormat.PER_TOKEN:
            for field in ("prompt", "completion", "image", "request"):
                if pricing[field] is not None and pricing[field] != Decimal("0"):
                    normalized_val = normalize_to_per_token(pricing[field], provider_format)
                    pricing[field] = normalized_val if normalized_val is not None else Decimal("0")

        # Sanity-gate the result (North Star §4.2: "sanity-gate every ingested
        # price against cross-provider medians"). A unit error is silent — nothing
        # throws, the gateway simply bills a millionth of cost — so the only
        # defence is refusing to store an implausible number.
        #
        # The floor is three orders of magnitude below the cheapest real model:
        # $0.01 per 1M tokens is 1e-8 per token, so anything non-zero under 1e-11
        # is a conversion artefact, not a price. Storing None instead lets the
        # model be re-priced from a trustworthy tier next sync rather than
        # persisting a corrupt value that tier 1 then reads back forever.
        for _field in ("prompt", "completion", "image", "request"):
            _val = pricing.get(_field)
            if _val is not None and _val != Decimal("0") and _val < Decimal("1e-11"):
                logger.error(
                    "Implausible %s price for %s: %s — refusing to store "
                    "(likely a unit-conversion error)",
                    _field,
                    normalized_model.get("id"),
                    _val,
                )
                pricing[_field] = None

        # Extract capabilities
        capabilities = extract_capabilities(normalized_model)

        # --- Sync-time delisting (North Star §5: "no catalog breadth for its own
        # sake" — every listed model must be priced, health-checked, and routable,
        # or it isn't listed). A model is kept active only when it has a priced
        # offer (free-tier models are exempt — zero pricing is legitimate there,
        # per §4.3's free-tier routing) AND its serving provider is routable.
        # This runs at sync time instead of only gating at inference, so the
        # catalog itself reflects routable+priced reality (no silent inference-time
        # 400s for models that were never going to work).
        is_priced = bool(capabilities["is_free"]) or bool(pricing.get("prompt"))
        is_routable = provider_active
        model_is_active = is_priced and is_routable
        delist_reason = None
        if not model_is_active:
            delist_reason = "no_routable_provider" if not is_routable else "unpriced"

        # Build metadata
        metadata = {
            "synced_at": datetime.now(UTC).isoformat(),
            "source": provider_slug,
            "source_gateway": normalized_model.get("source_gateway", provider_slug),
            "provider_slug": normalized_model.get("provider_slug"),
            "hugging_face_id": normalized_model.get("hugging_face_id"),
        }

        # Add architecture to metadata if available
        if architecture:
            metadata["architecture"] = architecture

        # Add supported parameters if available
        if normalized_model.get("supported_parameters"):
            metadata["supported_parameters"] = normalized_model["supported_parameters"]

        # Add default parameters if available
        if normalized_model.get("default_parameters"):
            metadata["default_parameters"] = normalized_model["default_parameters"]

        # Store architecture string in metadata (no top-level DB column for it)
        if architecture_str:
            metadata["architecture_str"] = architecture_str

        # Record why a model was delisted at sync time (observability — no silent
        # drops; see sync_provider_models' "Delisted" log line and models_delisted
        # count in its result dict).
        if delist_reason:
            metadata["delist_reason"] = delist_reason

        # Persist the normalized per-token pricing into metadata.pricing_raw.
        # Both the billing read path (pricing_lookup Source 2) and
        # _sync_pricing_to_model_pricing (which populates the model_pricing table
        # consulted by billing Source 1) read metadata.pricing_raw. Without this,
        # the `pricing` computed above was discarded — leaving model_pricing
        # unpopulated and billing falling back to manual_pricing.json. Stored as
        # stringified per-token values; unknown (None) fields are omitted so a
        # known price is never overwritten with a guessed zero. (Matches the shape
        # produced by price_refresh._extract_normalized_pricing.)
        pricing_raw = {
            field: str(pricing[field])
            for field in ("prompt", "completion", "image", "request")
            if pricing[field] is not None
        }
        if pricing_raw:
            metadata["pricing_raw"] = pricing_raw

        # The provider's own max output for THIS (provider, model). Kept apart
        # from the max_output_tokens column, which also holds seeded family
        # guesses (20260401000008); only this value is trusted to clamp a
        # request's max_tokens (src/services/output_token_limits.py).
        if capabilities["max_output_tokens"] is not None:
            metadata["max_output_tokens_reported"] = capabilities["max_output_tokens"]

        # NOTE: Both provider_model_id and model_name were extracted at the beginning of this function
        # - provider_model_id (lines 201-209): Provider's UNIQUE API identifier
        #   (e.g., "openai/gpt-4", "gemini-1.5-pro-preview")
        #   Used for making API calls to the provider
        # - model_name (lines 215-219): Common display name (NOT unique, can be duplicate)
        #   (e.g., "GPT-4", "Claude 3 Opus")
        #   Used for display purposes only

        # Build model data - pricing is stored separately in model_pricing table
        model_data: dict[str, Any] = {
            "provider_id": provider_id,
            "model_name": str(model_name),
            "provider_model_id": str(provider_model_id),
            "description": description,
            "context_length": context_length,
            "modality": modality,
            # Core capabilities
            "supports_streaming": capabilities["supports_streaming"],
            "supports_function_calling": capabilities["supports_function_calling"],
            "supports_vision": capabilities["supports_vision"],
            # Extended capabilities (new columns)
            "has_json_mode": capabilities["has_json_mode"],
            "is_reasoning": capabilities["is_reasoning"],
            "is_free": capabilities["is_free"],
            "latency_tier": capabilities["latency_tier"],
            # Status — delisted at sync time when unpriced (non-free) or unroutable.
            "is_active": model_is_active,
            "metadata": metadata,
        }
        # Only set max_output_tokens when the provider returned a value;
        # null means "unknown" and the seed migration value should not be overwritten.
        if capabilities["max_output_tokens"] is not None:
            model_data["max_output_tokens"] = capabilities["max_output_tokens"]

        return model_data

    except Exception as e:
        model_id = normalized_model.get("id", "UNKNOWN")
        model_name = normalized_model.get("name", "UNKNOWN")
        logger.error(
            f"[{provider_slug.upper()}] Transformation EXCEPTION | "
            f"Model ID: {model_id} | "
            f"Model Name: {model_name} | "
            f"Error Type: {type(e).__name__} | "
            f"Error: {str(e)} | "
            f"Available Keys: {list(normalized_model.keys())[:10]} | "
            f"Provider ID: {provider_id}",
            exc_info=False,  # Don't include full traceback for transformation errors
        )
        return None


def ensure_provider_exists(provider_slug: str) -> dict[str, Any] | None:
    """
    Ensure provider exists in database, create if not

    Args:
        provider_slug: Provider slug

    Returns:
        Provider dictionary or None on error
    """
    try:
        # Check if provider already exists
        provider = get_provider_by_slug(provider_slug)
        if provider:
            logger.info(f"Provider '{provider_slug}' already exists (ID: {provider['id']})")
            return provider

        # Provider doesn't exist, create it
        logger.info(f"Creating new provider: {provider_slug}")

        # Map of provider metadata
        provider_metadata = {
            "openrouter": {
                "name": "OpenRouter",
                "description": "Multi-provider AI model router",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_env_var": "OPENROUTER_API_KEY",
                "site_url": "https://openrouter.ai",
                "supports_streaming": True,
            },
            "deepinfra": {
                "name": "DeepInfra",
                "description": "Deep learning infrastructure",
                "base_url": "https://api.deepinfra.com/v1",
                "api_key_env_var": "DEEPINFRA_API_KEY",
                "site_url": "https://deepinfra.com",
                "supports_streaming": True,
            },
            "featherless": {
                "name": "Featherless",
                "description": "Featherless AI provider",
                "base_url": "https://api.featherless.ai/v1",
                "api_key_env_var": "FEATHERLESS_API_KEY",
                "site_url": "https://featherless.ai",
                "supports_streaming": True,
            },
            "fireworks": {
                "name": "Fireworks AI",
                "description": "Fast AI model inference",
                "base_url": "https://api.fireworks.ai/inference/v1",
                "api_key_env_var": "FIREWORKS_API_KEY",
                "site_url": "https://fireworks.ai",
                "supports_streaming": True,
            },
            "together": {
                "name": "Together AI",
                "description": "Together AI platform",
                "base_url": "https://api.together.xyz/v1",
                "api_key_env_var": "TOGETHER_API_KEY",
                "site_url": "https://together.ai",
                "supports_streaming": True,
            },
            "huggingface": {
                "name": "HuggingFace",
                "description": "HuggingFace inference API",
                "base_url": "https://router.huggingface.co",
                "api_key_env_var": "HUGGINGFACE_API_KEY",
                "site_url": "https://huggingface.co",
                "supports_streaming": True,
            },
            "cerebras": {
                "name": "Cerebras",
                "description": "Cerebras AI ultra-fast inference",
                "base_url": "https://api.cerebras.ai/v1",
                "api_key_env_var": "CEREBRAS_API_KEY",
                "site_url": "https://cerebras.ai",
                "supports_streaming": True,
            },
            "google-vertex": {
                "name": "Google Vertex AI",
                "description": "Google Cloud Vertex AI",
                "base_url": None,
                "api_key_env_var": "GOOGLE_APPLICATION_CREDENTIALS",
                "site_url": "https://cloud.google.com/vertex-ai",
                "supports_streaming": True,
            },
            "xai": {
                "name": "XAI",
                "description": "X.AI (Grok) provider",
                "base_url": "https://api.x.ai/v1",
                "api_key_env_var": "XAI_API_KEY",
                "site_url": "https://x.ai",
                "supports_streaming": True,
            },
            "openai": {
                "name": "OpenAI",
                "description": "OpenAI GPT models",
                "base_url": "https://api.openai.com/v1",
                "api_key_env_var": "OPENAI_API_KEY",
                "site_url": "https://openai.com",
                "supports_streaming": True,
                "supports_function_calling": True,
                "supports_vision": True,
            },
            "anthropic": {
                "name": "Anthropic",
                "description": "Anthropic Claude models",
                "base_url": "https://api.anthropic.com/v1",
                "api_key_env_var": "ANTHROPIC_API_KEY",
                "site_url": "https://anthropic.com",
                "supports_streaming": True,
                "supports_function_calling": True,
                "supports_vision": True,
            },
            "novita": {
                "name": "Novita",
                "description": "Novita AI inference",
                "base_url": "https://api.novita.ai/v3/openai",
                "api_key_env_var": "NOVITA_API_KEY",
                "site_url": "https://novita.ai",
                "supports_streaming": True,
            },
        }

        # Get metadata for this provider or use defaults
        metadata = provider_metadata.get(
            provider_slug,
            {
                "name": provider_slug.replace("-", " ").replace("_", " ").title(),
                "description": f"{provider_slug} AI provider",
                "supports_streaming": True,
            },
        )

        provider_data = {
            "name": metadata.get("name"),
            "slug": provider_slug,
            "description": metadata.get("description"),
            "base_url": metadata.get("base_url"),
            "api_key_env_var": metadata.get("api_key_env_var"),
            "site_url": metadata.get("site_url"),
            "is_active": True,
            "supports_streaming": metadata.get("supports_streaming", False),
            "supports_function_calling": metadata.get("supports_function_calling", False),
            "supports_vision": metadata.get("supports_vision", False),
            "supports_image_generation": metadata.get("supports_image_generation", False),
            "metadata": {},
        }

        created_provider = create_provider(provider_data)
        if created_provider:
            logger.info(
                f"Successfully created provider '{provider_slug}' (ID: {created_provider['id']})"
            )
        return created_provider

    except Exception as e:
        logger.error(f"Error ensuring provider exists for {provider_slug}: {e}")
        return None


def _load_unservable_model_ids(provider_id: int) -> set[str]:
    """provider_model_ids an operator has marked unservable on our contract.

    Read fresh each sync so re-listing a model is a database edit (clear the
    flag) rather than a deploy. Fails open: on error the sync proceeds with its
    normal price/routability gate rather than aborting.
    """
    try:
        from src.config.supabase_config import get_client_for_query

        # Deliberately not filtered on is_active: the metadata flag is the
        # operator's intent and has to stand on its own. Requiring the row to be
        # inactive already would mean a flag set on a live row never takes
        # effect — and a row the previous sync re-activated could never be
        # pinned back down.
        response = (
            get_client_for_query(read_only=True)
            .table("models")
            .select("provider_model_id, metadata")
            .eq("provider_id", provider_id)
            .execute()
        )
        return {
            row["provider_model_id"]
            for row in (response.data or [])
            if row.get("provider_model_id")
            and (row.get("metadata") or {}).get("delist_reason") == "unservable"
        }
    except Exception as e:
        logger.warning(
            "Could not load operator-delisted models for provider %s: %s", provider_id, e
        )
        return set()


def pin_unservable_models(db_models: list[dict[str, Any]], unservable: set[str]) -> tuple[int, int]:
    """Hold operator-delisted models down across a sync.

    Re-stamps the marker on EVERY flagged model, not only the ones this pass
    would have left active. Requiring is_active before stamping silently lost the
    flag: a model that is unservable AND unpriced is already inactive by the time
    this runs, so it was skipped, the transform's own delist_reason="unpriced"
    stood, and _load_unservable_model_ids stopped matching it. The next sync able
    to price the model then brought it back — which is how all ten
    operator-delisted models returned to the catalog once their prices were
    repaired.

    Returns (models pinned, models newly flipped inactive).
    """
    if not unservable:
        return 0, 0

    pinned = 0
    newly_delisted = 0
    for db_model in db_models:
        if db_model.get("provider_model_id") not in unservable:
            continue
        if db_model.get("is_active"):
            db_model["is_active"] = False
            newly_delisted += 1
        metadata = db_model.get("metadata") or {}
        metadata["delist_reason"] = "unservable"
        db_model["metadata"] = metadata
        pinned += 1
    return pinned, newly_delisted


def _rate_per_sec(count: int, seconds: float) -> str:
    """Throughput for a log line, or "n/a" when the duration is unusable.

    These rates are cosmetic, but they were computed inline in logging
    f-strings as `count / metrics[...]`, and the durations come from
    `time.time() - start`. A phase fast enough to finish inside one clock tick
    makes that zero, the f-string raises ZeroDivisionError, the caller catches
    it, and a **successful** sync is reported as `success: False`.

    That is the mechanism behind a test long written off as "a flaky delisting
    test": timing-dependent rather than random, and it reproduces more readily
    serially than under xdist, which is why it read as rare. A cosmetic log
    line must not be able to fail an operation that already succeeded.
    """
    if not seconds or seconds <= 0:
        return "n/a"
    return f"{count / seconds:.0f}"


def sync_provider_models(
    provider_slug: str, dry_run: bool = False, batch_mode: bool = False
) -> dict[str, Any]:
    """
    Sync models for a specific provider with comprehensive performance tracking

    Args:
        provider_slug: Provider slug (e.g., 'openrouter', 'deepinfra')
        dry_run: If True, fetch but don't write to database
        batch_mode: If True, only invalidate provider-specific cache (skip
            full catalog / unique / stats invalidation — caller handles those)

    Returns:
        Dictionary with sync results including performance metrics
    """
    import time

    # Performance tracking
    start_time = time.time()
    metrics = {
        "provider_check_duration": 0,
        "fetch_duration": 0,
        "transform_duration": 0,
        "db_sync_duration": 0,
        "cache_invalidation_duration": 0,
    }

    try:
        # Ensure provider exists in database
        provider_check_start = time.time()
        provider = ensure_provider_exists(provider_slug)
        metrics["provider_check_duration"] = time.time() - provider_check_start
        if not provider:
            return {
                "success": False,
                "error": f"Failed to ensure provider '{provider_slug}' exists",
                "models_fetched": 0,
                "models_synced": 0,
            }

        # A price-reference provider keeps syncing while inactive. Its models are
        # written is_active=False so nothing is ever routed to or listed from it
        # (North Star §5 bars an aggregator as supply), but the catalog stays
        # fresh so newly released models can still acquire a price.
        #
        # Without this the reference freezes on the day the provider is delisted:
        # OpenRouter's catalog stopped at 2026-07-20, so Claude Opus 5 — released
        # on the 24th — had no price anywhere and was filtered out of everything
        # we sell. Being unsellable supply and being a useful price book are
        # different things.
        from src.config.config import Config as _SyncConfig

        is_price_reference = provider_slug in _SyncConfig.PRICE_REFERENCE_PROVIDERS

        if not provider.get("is_active") and not is_price_reference:
            # Sync-time delisting: an inactive (unroutable) provider is not
            # skipped as a pure no-op — its previously-synced models are
            # bulk-deactivated so the live catalog reflects routable reality
            # (North Star §5). This is the provider-level counterpart to the
            # per-model "no_routable_provider" delist in
            # transform_normalized_model_to_db_schema, which an inactive
            # provider never reaches (this early return happens first).
            if dry_run:
                logger.info(
                    f"[{provider_slug.upper()}] DRY RUN: provider is inactive — "
                    f"would delist its previously-active models"
                )
                return {
                    "success": True,
                    "provider": provider_slug,
                    "provider_id": provider["id"],
                    "models_fetched": 0,
                    "models_synced": 0,
                    "models_delisted": 0,
                    "reason": "provider_inactive",
                    "dry_run": True,
                }

            delisted_count = deactivate_models_by_provider(provider["id"])
            logger.info(
                f"[{provider_slug.upper()}] Provider inactive | "
                f"Delisted {delisted_count} previously-active model(s)"
            )
            try:
                from src.services.model_catalog_cache import (
                    invalidate_catalog_stats,
                    invalidate_provider_catalog,
                    invalidate_unique_models,
                )

                invalidate_provider_catalog(provider_slug, cascade=not batch_mode)
                if not batch_mode:
                    from src.services.cache.catalog_response_cache import invalidate_catalog_cache

                    invalidate_unique_models()
                    invalidate_catalog_stats()
                    invalidate_catalog_cache(provider_slug)
            except Exception as cache_e:
                logger.warning(
                    f"[{provider_slug.upper()}] Inactive-provider cache invalidation failed: "
                    f"{cache_e}"
                )
            return {
                "success": True,
                "provider": provider_slug,
                "provider_id": provider["id"],
                "models_fetched": 0,
                "models_synced": 0,
                "models_delisted": delisted_count,
                "reason": "provider_inactive",
            }

        # Get fetch function for this provider (DB-first, fallback to hardcoded)
        from src.services.dynamic_provider_loader import get_fetch_models_function

        fetch_func = get_fetch_models_function(provider_slug)
        if not fetch_func:
            return {
                "success": False,
                "error": f"No fetch function configured for '{provider_slug}'",
                "models_fetched": 0,
                "models_synced": 0,
            }

        logger.info(f"[{provider_slug.upper()}] Starting model fetch...")

        # Fetch models from provider API (these are already normalized)
        fetch_start = time.time()
        normalized_models = fetch_func()
        metrics["fetch_duration"] = time.time() - fetch_start

        if not normalized_models:
            total_duration = time.time() - start_time
            logger.warning(
                f"[{provider_slug.upper()}] No models returned | Duration: {total_duration:.2f}s"
            )
            return {
                "success": True,
                "provider": provider_slug,
                "provider_id": provider["id"],
                "models_fetched": 0,
                "models_synced": 0,
                "message": "No models fetched (may be API error or empty catalog)",
                "metrics": metrics,
                "total_duration": total_duration,
            }

        logger.info(
            f"[{provider_slug.upper()}] Fetch completed | "
            f"Models: {len(normalized_models)} | "
            f"Duration: {metrics['fetch_duration']:.2f}s | "
            f"Rate: {_rate_per_sec(len(normalized_models), metrics['fetch_duration'])} models/sec"
        )

        # Transform to database schema
        from src.config.config import Config
        from src.services.model_quality_gate import assess as assess_model_quality

        transform_start = time.time()
        db_models = []
        skipped = 0
        filtered = 0
        delisted = 0
        provider_active = provider.get("is_active", True)
        for model in normalized_models:
            try:
                # Quality gate: drop obvious junk (quant/merge/RP spam) before upsert.
                if Config.MODEL_QUALITY_GATE_ENABLED:
                    verdict = assess_model_quality(model, provider_slug)
                    if not verdict.keep:
                        filtered += 1
                        continue

                db_model = transform_normalized_model_to_db_schema(
                    model, provider["id"], provider_slug, provider_active=provider_active
                )
                if db_model:
                    db_models.append(db_model)
                    # Sync-time delisting: unpriced (non-free) or unroutable models
                    # are synced but marked inactive so the live catalog reflects
                    # routable+priced reality (North Star §5).
                    if not db_model.get("is_active", True):
                        delisted += 1
                else:
                    skipped += 1
            except Exception as e:
                logger.error(
                    f"[{provider_slug.upper()}] Transformation FAILED | "
                    f"Model ID: {model.get('id', 'UNKNOWN')} | "
                    f"Error: {type(e).__name__}: {str(e)}"
                )
                skipped += 1
                continue

        metrics["transform_duration"] = time.time() - transform_start

        # Honour operator delistings. The gate above can only judge price and
        # provider routability; it cannot tell that a model the provider happily
        # lists is unusable on our contract — OpenAI's /models returns gpt-audio,
        # o1-pro and gpt-3.5-turbo-instruct alongside ordinary chat models, but
        # they need the audio, responses and completions endpoints respectively,
        # so a user who picks one gets an error.
        #
        # Marking such a row unservable makes the delisting survive the next sync
        # instead of being recomputed away every hour. Kept in the database rather
        # than a hardcoded list in code (North Star §4.2).
        # Re-stamp EVERY flagged model, not only the ones this pass would have
        # left active. Requiring is_active here silently lost the marker: a model
        # that is unservable AND (say) unpriced is already inactive by the time
        # this runs, so the guard skipped it, the transform's own
        # delist_reason="unpriced" stood, and _load_unservable_model_ids stopped
        # matching it. The next sync that could price the model then brought it
        # back — which is how all ten operator-delisted models returned to the
        # catalog after their prices were repaired.
        unservable = _load_unservable_model_ids(provider["id"])
        pinned, newly_delisted = pin_unservable_models(db_models, unservable)
        delisted += newly_delisted
        if pinned:
            logger.info(
                f"[{provider_slug.upper()}] Kept {pinned} operator-delisted "
                f"model(s) inactive (delist_reason=unservable)"
            )

        if not db_models:
            total_duration = time.time() - start_time
            return {
                "success": False,
                "error": f"Failed to transform any models ({skipped} skipped)",
                "provider": provider_slug,
                "provider_id": provider["id"],
                "models_fetched": len(normalized_models),
                "models_synced": 0,
                "metrics": metrics,
                "total_duration": total_duration,
            }

        logger.info(
            f"[{provider_slug.upper()}] Transformation completed | "
            f"Transformed: {len(db_models)} | "
            f"Skipped: {skipped} | "
            f"Filtered (quality gate): {filtered} | "
            f"Delisted (unpriced/unroutable): {delisted} | "
            f"Duration: {metrics['transform_duration']:.2f}s | "
            f"Rate: {_rate_per_sec(len(db_models), metrics['transform_duration'])} models/sec"
        )

        # Sync to database (unless dry run)
        stale_result: dict[str, Any] = {}
        if not dry_run:
            # Count existing active models BEFORE upsert for accurate stale detection
            pre_sync_active_count = 0
            try:
                existing_active = (
                    get_client_for_query(read_only=False)
                    .table("models")
                    .select("id", count="exact")
                    .eq("provider_id", provider["id"])
                    .eq("is_active", True)
                    .execute()
                )
                pre_sync_active_count = existing_active.count or 0
            except Exception as count_e:
                logger.warning(
                    f"[{provider_slug.upper()}] Failed to count active models: {count_e}"
                )

            logger.info(f"[{provider_slug.upper()}] Starting database sync...")
            db_sync_start = time.time()
            synced_models = bulk_upsert_models(db_models)
            models_synced = len(synced_models) if synced_models else 0
            metrics["db_sync_duration"] = time.time() - db_sync_start

            logger.info(
                f"[{provider_slug.upper()}] Database sync completed | "
                f"Synced: {models_synced} | "
                f"Duration: {metrics['db_sync_duration']:.2f}s | "
                f"Rate: {_rate_per_sec(models_synced, metrics['db_sync_duration'])} models/sec"
            )

            # Pricing is now synced directly during model sync via metadata.pricing_raw
            # The separate pricing sync service has been deprecated

            # ── Stale model tracking ──────────────────────────────────
            # Mark models that disappeared from the provider API.
            # Safety guard: only run if we fetched at least 50% of the
            # pre-sync active models (avoids mass-deactivation on partial
            # API failures or rate-limited responses).
            try:
                from src.db.models_catalog_db import process_stale_models

                seen_ids = {m["provider_model_id"] for m in db_models if m.get("provider_model_id")}

                # Optional hard-purge of long-deactivated rows to keep the
                # models table light. Disabled by default (deletion is
                # irreversible); set MODEL_STALE_PURGE_AFTER_DAYS to enable.
                try:
                    import os

                    purge_after_days = int(os.getenv("MODEL_STALE_PURGE_AFTER_DAYS", "0")) or None
                except ValueError:
                    purge_after_days = None

                if _should_run_stale_detection(len(seen_ids), pre_sync_active_count):
                    stale_result = process_stale_models(
                        provider_id=provider["id"],
                        seen_provider_model_ids=seen_ids,
                        deactivation_threshold=3,
                        purge_after_days=purge_after_days,
                    )
                    if stale_result.get("deactivated", 0) > 0 or stale_result.get("purged", 0) > 0:
                        logger.warning(
                            f"[{provider_slug.upper()}] Stale model cleanup | "
                            f"Reset: {stale_result['reset']} | "
                            f"Incremented: {stale_result['incremented']} | "
                            f"Deactivated: {stale_result['deactivated']} | "
                            f"Purged: {stale_result.get('purged', 0)}"
                        )
                    else:
                        logger.info(
                            f"[{provider_slug.upper()}] Stale tracking | "
                            f"Reset: {stale_result.get('reset', 0)} | "
                            f"Incremented: {stale_result.get('incremented', 0)}"
                        )
                elif pre_sync_active_count > 0:
                    logger.warning(
                        f"[{provider_slug.upper()}] Skipping stale detection: "
                        f"fetched {len(seen_ids)} of {pre_sync_active_count} existing active models"
                    )
            except Exception as stale_e:
                logger.error(f"[{provider_slug.upper()}] Stale model tracking failed: {stale_e}")

            # Invalidate caches to ensure fresh data is served on next request.
            # In batch_mode, only invalidate provider-specific cache (no cascade
            # to full catalog). The caller (sync_all_providers) handles global
            # invalidation ONCE at the end instead of 38+ times per provider.
            cache_invalidation_start = time.time()
            try:
                from src.services.model_catalog_cache import (
                    invalidate_catalog_stats,
                    invalidate_provider_catalog,
                    invalidate_unique_models,
                )

                if batch_mode:
                    # Provider-only: cascade=False prevents invalidating full catalog
                    invalidate_provider_catalog(provider_slug, cascade=False)
                    logger.debug(f"[{provider_slug.upper()}] Cache INVALIDATE (batch, no cascade)")
                else:
                    # Single-provider sync: full cascade
                    from src.services.cache.catalog_response_cache import invalidate_catalog_cache

                    invalidate_provider_catalog(provider_slug, cascade=True)
                    invalidate_unique_models()
                    invalidate_catalog_stats()
                    invalidate_catalog_cache(provider_slug)
                    logger.info(f"[{provider_slug.upper()}] Cache INVALIDATE (full cascade)")

            except Exception as cache_e:
                logger.warning(f"[{provider_slug.upper()}] Cache invalidation failed: {cache_e}")

            # A refreshed price book is useless while the index built from it is
            # still cached — that index has no TTL, so without this the new prices
            # only take effect after a restart. Syncing the book then syncing a
            # provider in the same process would price it from the stale copy,
            # which is how claude-opus-5 came back at 0.0 right after the units
            # were corrected.
            #
            # Kept out of the catalog-cache try above deliberately: a Redis hiccup
            # there must not leave the price index stale, because the consequence
            # is wrong prices rather than a slow request.
            if provider_slug in _SyncConfig.PRICE_REFERENCE_PROVIDERS:
                try:
                    from src.services.pricing.pricing_lookup import (
                        invalidate_openrouter_pricing_index,
                    )

                    invalidate_openrouter_pricing_index()
                    logger.info(
                        f"[{provider_slug.upper()}] Price index invalidated "
                        f"(price-reference sync)"
                    )
                except Exception as price_e:
                    logger.warning(
                        f"[{provider_slug.upper()}] Price index invalidation failed: {price_e}"
                    )

            metrics["cache_invalidation_duration"] = time.time() - cache_invalidation_start
        else:
            models_synced = 0
            logger.info(f"[{provider_slug.upper()}] DRY RUN: Would sync {len(db_models)} models")

        # Calculate total duration and efficiency metrics
        total_duration = time.time() - start_time
        models_per_sec = len(normalized_models) / total_duration if total_duration > 0 else 0

        logger.info(
            f"[{provider_slug.upper()}] SYNC COMPLETE | "
            f"Total Duration: {total_duration:.2f}s | "
            f"Models: {models_synced}/{len(normalized_models)} | "
            f"Overall Rate: {models_per_sec:.0f} models/sec"
        )

        result = {
            "success": True,
            "provider": provider_slug,
            "provider_id": provider["id"],
            "models_fetched": len(normalized_models),
            "models_transformed": len(db_models),
            "models_skipped": skipped,
            "models_filtered": filtered,
            "models_delisted": delisted,
            "models_synced": models_synced,
            "dry_run": dry_run,
            "metrics": metrics,
            "total_duration": total_duration,
            "models_per_sec": round(models_per_sec, 2),
        }
        if stale_result:
            result["stale_tracking"] = stale_result
        return result

    except Exception as e:
        logger.error(f"Error syncing models for {provider_slug}: {e}", exc_info=True)
        return {
            "success": False,
            "error": str(e),
            "provider": provider_slug,
            "models_fetched": 0,
            "models_synced": 0,
        }


def sync_all_providers(
    provider_slugs: list[str] | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """
    Sync models from all providers with comprehensive performance tracking

    Args:
        provider_slugs: Optional list of specific providers to sync
        dry_run: If True, fetch but don't write to database

    Returns:
        Dictionary with overall sync results and performance metrics
    """
    from src.services.cache.catalog_sync_guard import catalog_sync_guard

    # Hold the guard for the whole batch, not per provider: the aggregate catalog
    # spans every provider, so it is only coherent once the last one is written.
    # A dry run mutates nothing and needs no guard.
    if dry_run:
        return _sync_all_providers_inner(provider_slugs, dry_run)

    with catalog_sync_guard():
        return _sync_all_providers_inner(provider_slugs, dry_run)


def _sync_all_providers_inner(
    provider_slugs: list[str] | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Body of :func:`sync_all_providers`, run inside the catalog sync guard."""
    import time

    try:
        from src.config.config import Config

        sync_start_time = time.time()

        # Get providers to sync
        from src.utils.provider_filter import get_enabled_providers, is_provider_enabled

        # Price-reference providers sync alongside the enabled roster. They are
        # never routed to or listed — their rows are written is_active=False —
        # but their catalogs are the only machine-readable source of prices for
        # models whose own provider publishes none.
        price_refs = Config.PRICE_REFERENCE_PROVIDERS

        def _syncable(slug: str) -> bool:
            return is_provider_enabled(slug) or slug in price_refs

        if provider_slugs:
            # Even explicit slugs must pass the enabled filter
            providers_to_sync = [p for p in provider_slugs if _syncable(p)]
        else:
            # ENABLED_PROVIDERS is the routing/catalog source of truth. Starting
            # from it also bootstraps a newly enabled provider whose DB registry
            # row does not exist yet; sync_provider_models creates that row.
            skip_set = Config.MODEL_SYNC_SKIP_PROVIDERS
            enabled_providers = get_enabled_providers()
            if enabled_providers is not None:
                all_providers = sorted(enabled_providers)
            else:
                try:
                    from src.db.providers_db import get_active_provider_slugs
                    from src.services.gateway_registry import get_gateway_registry

                    all_providers = get_active_provider_slugs()
                    registry = get_gateway_registry()
                    all_providers = [
                        s
                        for s in all_providers
                        if registry.get(s, {}).get("has_fetch_function", False)
                    ]
                    if not all_providers:
                        logger.info("DB returned zero fetchable providers; nothing to sync")
                except Exception:
                    logger.warning("Failed to load providers from DB; using hardcoded fallback")
                    all_providers = list(PROVIDER_FETCH_FUNCTIONS.keys())
            all_providers = list(dict.fromkeys(list(all_providers) + sorted(price_refs)))
            providers_to_sync = [p for p in all_providers if p not in skip_set and _syncable(p)]
            if skip_set:
                logger.info(
                    f"Skipping {len(skip_set)} providers from sync: {', '.join(sorted(skip_set))}"
                )

        logger.info(f"\n{'=' * 80}")
        logger.info(f"{'STARTING PROVIDER SYNC':^80}")
        logger.info(f"{'=' * 80}")
        logger.info(f"Providers to sync: {len(providers_to_sync)}")
        logger.info(f"Dry run mode: {dry_run}")
        logger.info(f"{'=' * 80}\n")

        results = []
        total_fetched = 0
        total_transformed = 0
        total_skipped = 0
        total_synced = 0
        total_delisted = 0
        errors = []

        import gc

        for i, provider_slug in enumerate(providers_to_sync, 1):
            logger.info(
                f"\n{'=' * 80}\n[{i}/{len(providers_to_sync)}] Syncing: {provider_slug.upper()}\n{'=' * 80}"
            )
            result = sync_provider_models(provider_slug, dry_run=dry_run, batch_mode=True)
            results.append(result)

            if result["success"]:
                total_fetched += result.get("models_fetched", 0)
                total_transformed += result.get("models_transformed", 0)
                total_skipped += result.get("models_skipped", 0)
                total_synced += result.get("models_synced", 0)
                total_delisted += result.get("models_delisted", 0)
            else:
                errors.append({"provider": provider_slug, "error": result.get("error")})

            # Free memory after each provider to prevent accumulation.
            # Large providers like featherless (17k+ models) can hold ~50MB
            # in fetch/transform buffers that Python's GC won't collect
            # immediately without an explicit nudge.
            gc.collect()

        # Invalidate global caches ONCE after all providers are done
        # (instead of 35+ times per provider in the loop)
        if (total_synced > 0 or total_delisted > 0) and not dry_run:
            try:
                from src.services.cache.catalog_response_cache import invalidate_catalog_cache
                from src.services.model_catalog_cache import (
                    invalidate_catalog_stats,
                    invalidate_full_catalog,
                    invalidate_unique_models,
                )

                invalidate_full_catalog()
                invalidate_unique_models()
                invalidate_catalog_stats()
                invalidate_catalog_cache()
                logger.info(
                    f"Global caches invalidated once after syncing {len(providers_to_sync)} providers"
                )
            except Exception as cache_e:
                logger.warning(f"Post-sync global cache invalidation failed: {cache_e}")

        success = len(errors) == 0
        total_duration = time.time() - sync_start_time

        # Calculate performance metrics
        avg_duration_per_provider = (
            total_duration / len(providers_to_sync) if providers_to_sync else 0
        )
        overall_models_per_sec = total_fetched / total_duration if total_duration > 0 else 0

        # Find slowest and fastest providers
        slowest = max(results, key=lambda r: r.get("total_duration", 0)) if results else None
        fastest = min(results, key=lambda r: r.get("total_duration", 999999)) if results else None

        # Calculate success rate
        success_count = sum(1 for r in results if r.get("success"))
        success_rate = (success_count / len(results) * 100) if results else 0

        # Print comprehensive dashboard
        logger.info(f"\n{'=' * 80}")
        logger.info(f"{'SYNC SUMMARY DASHBOARD':^80}")
        logger.info(f"{'=' * 80}\n")

        # Overall Statistics
        logger.info(f"{'OVERALL STATISTICS':-<80}")
        logger.info(f"{'Total Duration':<40} {total_duration:>19.2f}s")
        logger.info(f"{'Providers Processed':<40} {len(providers_to_sync):>20}")
        logger.info(f"{'Successful Syncs':<40} {success_count:>20} ({success_rate:.1f}%)")
        logger.info(f"{'Failed Syncs':<40} {len(errors):>20}")
        logger.info(f"{'Dry Run Mode':<40} {str(dry_run):>20}\n")

        # Model Statistics
        logger.info(f"{'MODEL STATISTICS':-<80}")
        logger.info(f"{'Total Fetched':<40} {total_fetched:>20}")
        logger.info(
            f"{'Total Transformed':<40} {total_transformed:>20} ({total_transformed / max(total_fetched, 1) * 100:>6.1f}%)"
        )
        logger.info(
            f"{'Total Skipped':<40} {total_skipped:>20} ({total_skipped / max(total_fetched, 1) * 100:>6.1f}%)"
        )
        logger.info(
            f"{'Total Synced':<40} {total_synced:>20} ({total_synced / max(total_transformed, 1) * 100:>6.1f}%)\n"
        )

        # Performance Metrics
        logger.info(f"{'PERFORMANCE METRICS':-<80}")
        logger.info(f"{'Overall Rate':<40} {overall_models_per_sec:>15.0f} models/sec")
        logger.info(f"{'Avg Duration per Provider':<40} {avg_duration_per_provider:>19.2f}s")

        if slowest:
            logger.info(
                f"{'Slowest Provider':<40} {slowest['provider']:>20} ({slowest.get('total_duration', 0):.2f}s)"
            )
        if fastest:
            logger.info(
                f"{'Fastest Provider':<40} {fastest['provider']:>20} ({fastest.get('total_duration', 0):.2f}s)\n"
            )

        # Top 5 Largest Providers (by models synced)
        top_providers = sorted(results, key=lambda r: r.get("models_synced", 0), reverse=True)[:5]
        if top_providers:
            logger.info(f"{'TOP 5 PROVIDERS (by models synced)':-<80}")
            for rank, provider_result in enumerate(top_providers, 1):
                prov_name = provider_result.get("provider", "unknown")
                prov_count = provider_result.get("models_synced", 0)
                prov_duration = provider_result.get("total_duration", 0)
                prov_rate = provider_result.get("models_per_sec", 0)
                logger.info(
                    f"{rank}. {prov_name:<25} {prov_count:>10} models | "
                    f"{prov_duration:>6.2f}s | {prov_rate:>6.0f} m/s"
                )
            logger.info("")

        # Error Details
        if errors:
            logger.info(f"{'ERRORS':-<80}")
            for i, error in enumerate(errors, 1):
                logger.error(f"{i}. {error['provider']:<25} {error['error']}")
            logger.info("")

        logger.info(f"{'=' * 80}\n")

        return {
            "success": success,
            "providers_processed": len(providers_to_sync),
            "successful_syncs": success_count,
            "failed_syncs": len(errors),
            "success_rate_percent": round(success_rate, 2),
            "total_models_fetched": total_fetched,
            "total_models_transformed": total_transformed,
            "total_models_skipped": total_skipped,
            "total_models_synced": total_synced,
            "total_models_delisted": total_delisted,
            "total_duration": round(total_duration, 2),
            "avg_duration_per_provider": round(avg_duration_per_provider, 2),
            "overall_models_per_sec": round(overall_models_per_sec, 2),
            "slowest_provider": slowest["provider"] if slowest else None,
            "fastest_provider": fastest["provider"] if fastest else None,
            "errors": errors,
            "results": results,
            "dry_run": dry_run,
            "synced_at": datetime.now(UTC).isoformat(),
        }

    except Exception as e:
        logger.error(f"Error in sync_all_providers: {e}", exc_info=True)
        return {
            "success": False,
            "error": str(e),
            "providers_processed": 0,
            "total_models_fetched": 0,
            "total_models_synced": 0,
        }
