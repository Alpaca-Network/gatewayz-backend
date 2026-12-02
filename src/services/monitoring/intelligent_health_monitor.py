"""
Intelligent Health Monitoring Service for 10,000+ Models

This service implements a scalable, tiered approach to health monitoring:
- Tier 1 (Critical): Top 5% models by usage - checked every 5 minutes
- Tier 2 (Popular): Next 20% models - checked every 30 minutes
- Tier 3 (Standard): Remaining 75% - checked every 2-4 hours
- Tier 4 (On-Demand): Checked when actually requested by users

Features:
- Database-backed persistence
- Intelligent scheduling with priority queues
- Circuit breaker pattern
- Distributed coordination via Redis
- Historical tracking and analytics
- Incident management
- Automatic failover
"""

import asyncio
import logging
import random
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

import httpx

# NOTE: no __all__ here — src/services/intelligent_health_monitor.py is a
# back-compat alias that does `import *`, which a restrictive __all__ would gut.
from src.db.model_health import UNMEASURED_STATUS_VALUES, is_unmeasured_status  # noqa: F401
from src.security.upstream_guard import UpstreamNotAllowedError, enforce_upstream_allowed

logger = logging.getLogger(__name__)

# Health-alert dedupe: repeat an unchanged alert at most hourly, and only
# re-alert sooner when the health percentage moves by this many points.
HEALTH_ALERT_REPEAT_SECONDS = 3600.0
HEALTH_ALERT_MIN_DELTA_PCT = 5


# A 400 carrying one of these means the model executed and hit the probe's own
# token ceiling — liveness proven, not a failure. Reasoning models trip it
# routinely because reasoning tokens count against the budget.
_OUTPUT_BUDGET_EXHAUSTED_PATTERNS = (
    "max_tokens or model output limit was reached",
    "please try again with higher max_tokens",
)


# Chat endpoints used when the gateway registry has none for a gateway.
_FALLBACK_CHAT_ENDPOINTS: dict[str, str | None] = {
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "featherless": "https://api.featherless.ai/v1/chat/completions",
    "deepinfra": "https://api.deepinfra.com/v1/openai/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "fireworks": "https://api.fireworks.ai/inference/v1/chat/completions",
    "together": "https://api.together.xyz/v1/chat/completions",
    "xai": "https://api.x.ai/v1/chat/completions",
    "novita": "https://api.novita.ai/v3/openai/chat/completions",
    "cerebras": "https://api.cerebras.ai/v1/chat/completions",
    "huggingface": None,  # Different per model
    "portkey": "https://api.portkey.ai/v1/chat/completions",
}


def _has_credential(headers: dict[str, str]) -> bool:
    """True when the probe headers carry a provider credential."""
    auth = (headers.get("Authorization") or "").strip()
    if headers.get("x-api-key"):
        return True
    return auth.lower().startswith("bearer ") and bool(auth[7:].strip())


def _is_output_budget_exhausted(body: str | None) -> bool:
    """True when a 400 body says the model ran out of *our* token budget."""
    text = (body or "").lower()
    return any(p in text for p in _OUTPUT_BUDGET_EXHAUSTED_PATTERNS)


class MonitoringTier(str, Enum):  # noqa: UP042
    """Model monitoring tiers"""

    CRITICAL = "critical"  # Top 5% - every 5 minutes
    POPULAR = "popular"  # Next 20% - every 30 minutes
    STANDARD = "standard"  # Remaining - every 2 hours
    ON_DEMAND = "on_demand"  # Only when requested


class HealthCheckStatus(str, Enum):  # noqa: UP042
    """Health check result status"""

    SUCCESS = "success"
    ERROR = "error"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    UNAUTHORIZED = "unauthorized"
    NOT_FOUND = "not_found"


# Probe outcomes that measure the PROBER's access, not the model's health.
#
# A 429 says our key hit a shared quota; an auth failure says a provider key is
# missing or wrong. Neither is evidence the model is broken, so neither may
# count as an error, move the circuit breaker, open an incident or reach the
# public status page as degraded/offline. They are recorded verbatim in
# last_status so the condition stays visible and diagnosable — the status page
# reports them as UNMEASURED and surfaces the counts separately.
#
# Deliberately NOT here: TIMEOUT, ERROR and NOT_FOUND. Those are real evidence
# about the model, and keeping them as failures is what preserves genuine
# outage detection.
# The vocabulary itself lives in src/db/model_health.py, which owns the
# model_health_tracking table and is the OTHER writer to these counters (the
# 6-hourly sweep). One definition, both writers.
UNMEASURED_STATUSES: frozenset[HealthCheckStatus] = frozenset(
    s for s in HealthCheckStatus if s.value in UNMEASURED_STATUS_VALUES
)


class CircuitBreakerState(str, Enum):  # noqa: UP042
    """Circuit breaker states"""

    CLOSED = "closed"  # Normal operation
    OPEN = "open"  # Failing, block requests
    HALF_OPEN = "half_open"  # Testing recovery


class IncidentSeverity(str, Enum):  # noqa: UP042
    """Incident severity levels"""

    CRITICAL = "critical"  # Complete outage
    HIGH = "high"  # Severe degradation
    MEDIUM = "medium"  # Partial issues
    LOW = "low"  # Minor issues


@dataclass
class HealthCheckResult:
    """Result of a health check"""

    provider: str
    model: str
    gateway: str
    status: HealthCheckStatus
    response_time_ms: float | None
    error_message: str | None
    http_status_code: int | None
    checked_at: datetime
    metadata: dict[str, Any] | None = None


@dataclass
class ModelHealthConfig:
    """Configuration for a model's health monitoring"""

    provider: str
    model: str
    gateway: str
    tier: MonitoringTier
    check_interval_seconds: int
    next_check_at: datetime
    is_enabled: bool
    priority_score: float


# Servable-model cache. Refreshed on a short interval so a newly listed model
# starts being probed without a restart, while the hot path stays in-process.
_servable_ids: set[str] = set()
_servable_loaded_at: float = 0.0
_SERVABLE_TTL_SECONDS = 300.0


def _get_servable_model_ids() -> set[str]:
    """Model ids currently listed in the catalog for an enabled provider.

    Returns an empty set on failure, which the caller treats as "no opinion" and
    skips the filter — better to probe too much than to stop monitoring entirely
    because a query failed.
    """
    global _servable_ids, _servable_loaded_at

    now = time.time()
    if _servable_ids and (now - _servable_loaded_at) < _SERVABLE_TTL_SECONDS:
        return _servable_ids

    try:
        from src.config.supabase_config import get_client_for_query
        from src.utils.provider_filter import is_provider_enabled

        supabase = get_client_for_query(read_only=True)
        providers = supabase.table("providers").select("id, slug").eq("is_active", True).execute()
        enabled_ids = {
            row["id"]
            for row in (providers.data or [])
            if row.get("slug") and is_provider_enabled(row["slug"])
        }
        if not enabled_ids:
            return set()

        ids: set[str] = set()
        for provider_id in enabled_ids:
            response = (
                supabase.table("models")
                .select("provider_model_id")
                .eq("provider_id", provider_id)
                .eq("is_active", True)
                .execute()
            )
            ids.update(
                row["provider_model_id"]
                for row in (response.data or [])
                if row.get("provider_model_id")
            )
    except Exception as e:
        logger.warning("Could not load servable model ids; probing unfiltered: %s", e)
        return set()

    _servable_ids = ids
    _servable_loaded_at = now
    logger.info("Health monitor scope: %d servable models", len(ids))
    return ids


def uptime_from_history(rows: list[dict[str, Any]] | None) -> float:
    """Uptime percentage over history rows, ignoring unmeasured probes.

    Throttled and unauthorized probes are dropped from BOTH numerator and
    denominator. Leaving them in the denominator is how a healthy model that
    happened to share a busy provider quota reported 0.02% uptime while serving
    customer traffic normally.

    Returns 100.0 when nothing was measured — the same "no evidence of failure"
    default the caller already used for an empty history.
    """
    measured = [r for r in (rows or []) if not is_unmeasured_status(r.get("status"))]
    if not measured:
        return 100.0
    successes = sum(1 for r in measured if r.get("status") == HealthCheckStatus.SUCCESS.value)
    return successes / len(measured) * 100


def _is_in_catalog(row: dict[str, Any], catalog_ids: set[str]) -> bool:
    """True when a ``model_health_tracking`` row names a model we still serve.

    Tracking rows and catalog rows disagree about the gateway prefix: one side
    stores "openai/gpt-4.1", the other "gpt-4.1". An exact-match-only filter let
    every mismatched row through, and those rows are exactly the ones that
    answer "Model not found" on every probe — 30 of them in production. Match
    both spellings, the same way ``src/routes/status_page.py`` does when it maps
    tracking rows onto catalog ids.
    """
    model = (row.get("model") or "").strip()
    if not model:
        return False
    if model in catalog_ids:
        return True
    prefix = (row.get("gateway") or row.get("provider") or "").strip()
    if prefix and f"{prefix}/{model}" in catalog_ids:
        return True
    # The reverse spelling: the row is prefixed, the catalog is bare.
    if "/" in model and model.split("/", 1)[1] in catalog_ids:
        return True
    return False


class IntelligentHealthMonitor:
    """
    Scalable health monitoring service for 10,000+ models

    Uses intelligent scheduling, tiered monitoring, and database persistence
    to efficiently monitor large numbers of models.
    """

    def __init__(
        self,
        batch_size: int = 50,
        max_concurrent_checks: int = 20,
        redis_coordination: bool = True,
    ):
        self.batch_size = batch_size
        self.max_concurrent_checks = max_concurrent_checks
        self.redis_coordination = redis_coordination
        self.monitoring_active = False
        self._worker_id = None
        self._semaphore = asyncio.Semaphore(max_concurrent_checks)
        self._monitoring_tasks: list[asyncio.Task] = []

        # ---- Probe budget state (in-process) -------------------------------
        # next_check_at in the database is the durable schedule; these are the
        # guardrails that make a scheduling bug cheap instead of catastrophic.
        # Losing them on restart is safe: the worst case is one extra probe per
        # model, after which they refill from live outcomes.
        #
        # provider slug -> monotonic deadline before which no model on that
        # provider is probed. A 429 is a statement about a shared quota, so it
        # has to pause the whole provider, not one model.
        self._provider_cooldown_until: dict[str, float] = {}
        # provider slug -> consecutive throttling strikes, for exponential growth.
        self._provider_strikes: dict[str, int] = {}
        # (provider, model) -> consecutive non-success strikes, for per-model backoff.
        self._model_strikes: dict[tuple[str, str], int] = {}
        # (provider, model) -> monotonic timestamps of recent probes, for the
        # per-model hourly cap.
        self._probe_times: dict[tuple[str, str], deque[float]] = {}
        # Last health alert sent: (severity, rounded health %, monotonic time).
        # The publish cycle runs every few minutes; without this the same
        # unchanged alert fired 542 times in 17 hours.
        self._last_health_alert: tuple[str, int, float] | None = None

        # Configuration for each tier
        # HEALTH FIX #1094: Increased timeouts to reduce false timeout failures
        # Some models have cold start delays (serverless) and network latency
        self.tier_config = {
            MonitoringTier.CRITICAL: {
                "interval_seconds": 300,  # 5 minutes
                "timeout_seconds": 30,  # CHANGED: 15 → 30 seconds
                "max_tokens": 10,
            },
            MonitoringTier.POPULAR: {
                "interval_seconds": 1800,  # 30 minutes
                "timeout_seconds": 45,  # CHANGED: 20 → 45 seconds
                "max_tokens": 10,
            },
            MonitoringTier.STANDARD: {
                "interval_seconds": 7200,  # 2 hours
                "timeout_seconds": 60,  # CHANGED: 30 → 60 seconds
                "max_tokens": 5,
            },
            MonitoringTier.ON_DEMAND: {
                "interval_seconds": 14400,  # 4 hours
                "timeout_seconds": 60,  # CHANGED: 30 → 60 seconds
                "max_tokens": 5,
            },
        }

    async def start_monitoring(self):
        """Start the intelligent health monitoring service"""
        if self.monitoring_active:
            logger.warning("Intelligent health monitoring is already active")
            return

        self.monitoring_active = True
        self._worker_id = f"worker-{id(self)}-{int(time.time())}"

        logger.info(f"Starting intelligent health monitoring service (worker: {self._worker_id})")

        # Start background tasks and store references for cleanup
        self._monitoring_tasks = [
            asyncio.create_task(self._monitoring_loop()),
            asyncio.create_task(self._tier_update_loop()),
            asyncio.create_task(self._aggregate_metrics_loop()),
            asyncio.create_task(self._incident_resolution_loop()),
        ]

    async def stop_monitoring(self):
        """Stop the health monitoring service and wait for all background tasks to complete"""
        self.monitoring_active = False
        logger.info(
            f"Stopping intelligent health monitoring service (worker: {self._worker_id})..."
        )

        # Cancel and await all monitoring tasks to ensure clean shutdown
        for task in self._monitoring_tasks:
            task.cancel()

        # Wait for all tasks to complete cancellation
        if self._monitoring_tasks:
            await asyncio.gather(*self._monitoring_tasks, return_exceptions=True)
            self._monitoring_tasks = []

        logger.info(f"Intelligent health monitoring service stopped (worker: {self._worker_id})")

    async def _monitoring_loop(self):
        """Main monitoring loop with intelligent scheduling"""
        while self.monitoring_active:
            try:
                # Get models that need checking
                models_to_check = await self._get_models_for_checking()

                if not models_to_check:
                    logger.debug("No models need checking at this time")
                    # Still publish cached health data to keep cache fresh
                    await self._publish_health_to_cache()
                    await asyncio.sleep(60)
                    continue

                logger.info(f"Found {len(models_to_check)} models to check")

                # Process in batches
                for i in range(0, len(models_to_check), self.batch_size):
                    batch = models_to_check[i : i + self.batch_size]

                    # Check if we should continue
                    if not self.monitoring_active:
                        break

                    # Perform health checks concurrently with semaphore limiting
                    results = await asyncio.gather(
                        *[self._check_model_health_with_limit(model) for model in batch],
                        return_exceptions=True,
                    )

                    # Process results
                    for model, result in zip(batch, results, strict=False):
                        if isinstance(result, Exception):
                            logger.error(f"Health check failed for {model['model']}: {result}")
                            continue

                        if result:
                            await self._process_health_check_result(result)

                    # Small delay between batches to avoid overwhelming the system
                    await asyncio.sleep(1)

                # Publish health data to Redis cache for main API consumption
                await self._publish_health_to_cache()

                # Sleep before next iteration
                await asyncio.sleep(30)

            except Exception as e:
                logger.error(f"Error in monitoring loop: {e}", exc_info=True)
                await asyncio.sleep(60)

    async def _check_model_health_with_limit(
        self, model: dict[str, Any]
    ) -> HealthCheckResult | None:
        """Check model health with concurrency limiting"""
        async with self._semaphore:
            return await self._check_model_health(model)

    # ------------------------------------------------------------------
    # Probe budget
    # ------------------------------------------------------------------

    @staticmethod
    def _probe_budget() -> Any:
        """The live Config object, read at call time so tests can monkeypatch it."""
        from src.config.config import Config

        return Config

    def _jittered(self, seconds: float) -> float:
        """Add up to HEALTH_PROBE_JITTER_FRACTION of positive jitter.

        Only ever lengthens the interval. Without jitter every model behind one
        provider quota comes back at the same instant and reproduces the burst
        that got us throttled in the first place.
        """
        fraction = max(0.0, float(self._probe_budget().HEALTH_PROBE_JITTER_FRACTION))
        return seconds * (1.0 + random.random() * fraction)  # noqa: S311 - scheduling, not crypto

    def _backoff_seconds(self, strikes: int) -> float:
        """Exponential backoff for ``strikes`` consecutive bad probes.

        Capped by HEALTH_PROBE_BACKOFF_MAX_SECONDS, which is deliberately far
        below the status page's 24h measurement window so a backed-off model
        still produces several measurements per window.
        """
        cfg = self._probe_budget()
        base = float(cfg.HEALTH_PROBE_BACKOFF_BASE_SECONDS)
        ceiling = float(cfg.HEALTH_PROBE_BACKOFF_MAX_SECONDS)
        if strikes <= 0:
            return 0.0
        # 2 ** 20 already dwarfs any sane ceiling; clamp the exponent so a long
        # outage cannot overflow into an absurd float.
        grown = base * (2 ** min(strikes - 1, 20))
        return min(grown, ceiling)

    def _provider_is_cooling_down(self, provider: str) -> bool:
        """True while a provider-wide throttling cooldown is still in effect."""
        until = self._provider_cooldown_until.get(provider or "")
        if until is None:
            return False
        if time.monotonic() >= until:
            self._provider_cooldown_until.pop(provider or "", None)
            return False
        return True

    def _note_provider_throttled(self, provider: str) -> float:
        """Record a 429 from ``provider`` and start/extend its cooldown.

        Returns the cooldown length in seconds.
        """
        key = provider or ""
        strikes = self._provider_strikes.get(key, 0) + 1
        self._provider_strikes[key] = strikes
        cfg = self._probe_budget()
        cooldown = self._jittered(
            min(
                float(cfg.HEALTH_PROBE_PROVIDER_COOLDOWN_SECONDS) * (2 ** min(strikes - 1, 20)),
                float(cfg.HEALTH_PROBE_BACKOFF_MAX_SECONDS),
            )
        )
        self._provider_cooldown_until[key] = time.monotonic() + cooldown
        return cooldown

    def _note_provider_ok(self, provider: str) -> None:
        """A successful probe clears the provider's throttling state."""
        key = provider or ""
        self._provider_strikes.pop(key, None)
        self._provider_cooldown_until.pop(key, None)

    def _hourly_budget_exhausted(self, provider: str, model: str) -> bool:
        """True when this model already used its probes for the rolling hour."""
        cap = int(self._probe_budget().HEALTH_PROBE_MAX_PER_MODEL_PER_HOUR)
        if cap <= 0:
            return False
        stamps = self._probe_times.get((provider, model))
        if not stamps:
            return False
        cutoff = time.monotonic() - 3600.0
        while stamps and stamps[0] < cutoff:
            stamps.popleft()
        return len(stamps) >= cap

    def _record_probe_issued(self, provider: str, model: str) -> None:
        """Count a probe against the model's hourly budget."""
        stamps = self._probe_times.setdefault((provider, model), deque())
        stamps.append(time.monotonic())
        cutoff = time.monotonic() - 3600.0
        while stamps and stamps[0] < cutoff:
            stamps.popleft()

    def _next_check_interval(self, tier: MonitoringTier, result: HealthCheckResult) -> float:
        """Seconds until this model's next probe.

        The old rule was ``if failing: interval = min(interval, 300)`` — probe a
        struggling model MORE often. Applied to 429s that is a feedback loop: it
        pushed every throttled model to a 5-minute cadence, which produced more
        429s. Failure now only ever LENGTHENS the interval.
        """
        cfg = self._probe_budget()
        base = max(
            float(self.tier_config[tier]["interval_seconds"]),
            float(cfg.HEALTH_PROBE_MIN_INTERVAL_SECONDS),
        )

        key = (result.provider, result.model)
        if result.status == HealthCheckStatus.SUCCESS:
            self._model_strikes.pop(key, None)
            return self._jittered(base)

        strikes = self._model_strikes.get(key, 0) + 1
        self._model_strikes[key] = strikes
        return self._jittered(max(base, self._backoff_seconds(strikes)))

    async def _get_models_for_checking(self) -> list[dict[str, Any]]:
        """
        Get list of models that need health checking

        Uses priority-based scheduling with Redis coordination to avoid
        duplicate checks in distributed deployments.
        """
        try:
            from src.config.supabase_config import supabase

            # Query models that are due for checking, ordered by priority.
            # The Supabase client is synchronous: every call in this monitor
            # runs in a thread so it never stalls the API's event loop.
            response = await asyncio.to_thread(
                lambda: supabase.table("model_health_tracking")
                .select("*")
                .eq("is_enabled", True)
                .lte("next_check_at", datetime.now(UTC).isoformat())
                .order("priority_score", desc=True)
                .order("next_check_at", desc=False)
                .limit(self.batch_size * 2)  # Get more than we need for filtering
                .execute()
            )

            models = response.data or []

            # model_health_tracking outlives the roster: rows persist after a
            # provider is switched off, and nothing prunes them. Probing those
            # burns requests on providers we cannot route to and republishes
            # their failures on the public status page.
            from src.utils.provider_filter import is_provider_enabled

            before = len(models)
            models = [m for m in models if is_provider_enabled(m.get("provider") or "")]
            if before != len(models):
                logger.info(
                    "Health monitor skipped %d model(s) on providers outside ENABLED_PROVIDERS",
                    before - len(models),
                )

            # Probe only what we actually sell. The provider filter above is not
            # enough: 79 of 110 tracked rows were models delisted from the
            # catalog — old Claude 3 and GPT-4 entries — and each one fails every
            # probe by design. That dragged the PUBLIC status page down to 6%
            # success while every served model was healthy, which is a worse lie
            # than the "0%" it replaced.
            servable = await asyncio.to_thread(_get_servable_model_ids)
            if servable:
                before = len(models)
                models = [m for m in models if _is_in_catalog(m, servable)]
                if before != len(models):
                    logger.info(
                        "Health monitor skipped %d model(s) no longer in the served catalog",
                        before - len(models),
                    )

            # Provider-wide throttling cooldown. A 429 is about a shared quota,
            # so probing a sibling model on the same provider just spends
            # another slice of the same exhausted budget.
            before = len(models)
            models = [
                m for m in models if not self._provider_is_cooling_down(m.get("provider") or "")
            ]
            if before != len(models):
                logger.info(
                    "Health monitor deferred %d model(s) on rate-limited providers: %s",
                    before - len(models),
                    sorted(self._provider_cooldown_until),
                )

            # Per-model hourly cap — a backstop independent of next_check_at.
            before = len(models)
            models = [
                m
                for m in models
                if not self._hourly_budget_exhausted(m.get("provider") or "", m.get("model") or "")
            ]
            if before != len(models):
                logger.info(
                    "Health monitor skipped %d model(s) over the hourly probe budget",
                    before - len(models),
                )

            if self.redis_coordination:
                # Filter out models being checked by other workers
                models = await self._filter_with_redis_locks(models)

            return models[: self.batch_size]

        except Exception as e:
            logger.error(f"Failed to get models for checking: {e}")
            return []

    async def _filter_with_redis_locks(self, models: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Filter models using Redis locks to coordinate across workers

        Each worker tries to acquire a lock before checking a model.
        This prevents duplicate checks in distributed deployments.
        """
        try:
            from src.config.redis_config import get_redis_client

            redis_client = get_redis_client()
            if not redis_client:
                return models

            filtered_models = []
            for model in models:
                lock_key = (
                    f"health_check_lock:{model['provider']}:{model['model']}:{model['gateway']}"
                )

                # Try to acquire lock (60 second expiry)
                # Note: redis_client is synchronous, so we use asyncio.to_thread
                acquired = await asyncio.to_thread(
                    redis_client.set, lock_key, self._worker_id, ex=60, nx=True
                )

                if acquired:
                    filtered_models.append(model)

                if len(filtered_models) >= self.batch_size:
                    break

            return filtered_models

        except Exception as e:
            logger.warning(f"Redis coordination failed, proceeding without locks: {e}")
            return models

    async def _check_model_health(self, model: dict[str, Any]) -> HealthCheckResult | None:
        """
        Perform health check for a specific model

        Sends a minimal test request to the model and records the result.
        """
        provider = model["provider"]
        model_id = model["model"]
        gateway = model["gateway"]
        # Handle None values from database - use "standard" as fallback
        tier_value = model.get("monitoring_tier") or "standard"
        tier = MonitoringTier(tier_value)

        tier_settings = self.tier_config[tier]
        timeout = tier_settings["timeout_seconds"]
        max_tokens = tier_settings["max_tokens"]

        # Count the probe against the hourly budget BEFORE issuing it. Counting
        # on the way out would let a burst of concurrent probes all pass the cap
        # check, which is how a "cap" quietly becomes a suggestion.
        self._record_probe_issued(provider, model_id)

        start_time = time.time()
        status = HealthCheckStatus.ERROR
        error_message = None
        http_status_code = None
        response_time_ms = None

        try:
            # model_health_tracking stores the gateway-prefixed catalog id
            # ("openai/gpt-5.5-pro"), but provider APIs want the native id
            # ("gpt-5.5-pro") — OpenAI answers "invalid model ID", Anthropic and
            # Moonshot answer 404. Resolve it the same way the inference path
            # does, so a probe tests exactly what the router would dispatch.
            probe_model_id = model_id
            try:
                from src.services.model_transformations import transform_model_id

                probe_model_id = transform_model_id(model_id, gateway) or model_id
            except Exception as e:
                logger.debug("Model id transform failed for %s: %s", model_id, e)

            # Some gateways have no mapping table, so the prefix survives the
            # transform. Strip only an exact "<gateway>/" head: a native id that
            # genuinely contains a slash (openrouter's "openai/gpt-4") is left
            # alone because its gateway is openrouter, not openai.
            if probe_model_id.startswith(f"{gateway}/"):
                probe_model_id = probe_model_id[len(gateway) + 1 :]

            # Smallest body every provider accepts. Deliberately no temperature:
            # it tells a liveness probe nothing, and providers disagree about it
            # per model — Moonshot rejects 0.1 on kimi-k2.6 with
            # "only 1 is allowed for this model", which would have marked a
            # perfectly healthy model failed on every single check.
            test_payload = {
                "model": probe_model_id,
                "messages": [{"role": "user", "content": "test"}],
            }
            # OpenAI's reasoning generations reject max_tokens outright
            # ("Unsupported parameter: 'max_tokens' is not supported") — gpt-5*,
            # o1, o3 all 400 on it. max_completion_tokens is accepted by every
            # OpenAI model tested, old and new (gpt-3.5-turbo and gpt-4o-mini
            # included), so it is the safe choice for the whole gateway.
            if gateway == "openai":
                test_payload["max_completion_tokens"] = max_tokens
            else:
                test_payload["max_tokens"] = max_tokens

            # Get endpoint URL for gateway
            endpoint_url = self._get_gateway_endpoint(gateway)
            if not endpoint_url:
                return None

            # Get authentication headers
            headers = await self._get_auth_headers(gateway)
            if not _has_credential(headers):
                # No key for this gateway in THIS process. Sending the probe
                # anyway guarantees a 401 that is then recorded as
                # "unauthorized" -- a statement about the provider's answer
                # when the provider was never given a key to judge. Skip it
                # (nothing is recorded) and say so once per gateway.
                self._warn_missing_credential(gateway)
                return None

            # The endpoint may come from the providers table: the key only goes
            # to a host on this gateway's code allowlist. Refused: nothing is
            # sent and nothing is recorded for the model (the guard logs and
            # alerts).
            try:
                enforce_upstream_allowed(
                    gateway, endpoint_url, source="intelligent_health_monitor.probe"
                )
            except UpstreamNotAllowedError:
                return None

            headers["Content-Type"] = "application/json"
            headers["User-Agent"] = "GatewayzHealthMonitor/2.0"

            # Perform the request. Redirects are not followed: the key must not
            # be replayed to wherever a response points.
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                response = await client.post(endpoint_url, headers=headers, json=test_payload)

                response_time_ms = (time.time() - start_time) * 1000
                http_status_code = response.status_code

                if response.status_code == 200:
                    status = HealthCheckStatus.SUCCESS
                elif response.status_code == 429:
                    status = HealthCheckStatus.RATE_LIMITED
                    error_message = "Rate limit exceeded"
                elif response.status_code == 401 or response.status_code == 403:
                    status = HealthCheckStatus.UNAUTHORIZED
                    error_message = "Authentication failed"
                elif response.status_code == 404:
                    status = HealthCheckStatus.NOT_FOUND
                    error_message = "Model not found"
                elif response.status_code == 400 and _is_output_budget_exhausted(response.text):
                    # The model ran and spent our (deliberately tiny) token budget
                    # before finishing. Reasoning models do this routinely because
                    # reasoning tokens count against the limit. It proves liveness
                    # just as well as a 200 — the opposite reading would mark every
                    # reasoning model permanently down.
                    status = HealthCheckStatus.SUCCESS
                else:
                    status = HealthCheckStatus.ERROR
                    error_message = f"HTTP {response.status_code}: {response.text[:200]}"

        except httpx.TimeoutException:
            # TRANSIENT FAILURE FIX: Classify timeout errors more granularly
            status = HealthCheckStatus.TIMEOUT
            error_message = f"Request timeout after {timeout}s"
            response_time_ms = timeout * 1000
            # Note: Timeouts are often transient (cold starts, network congestion)
            # Don't immediately mark model as unhealthy on first timeout
        except httpx.ConnectError as e:
            # TRANSIENT FAILURE FIX: Connection errors are usually transient
            status = HealthCheckStatus.ERROR
            error_message = f"Connection error (transient): {str(e)[:100]}"
            response_time_ms = (time.time() - start_time) * 1000
            logger.debug(f"Transient connection error for {model_id}: {e}")
        except httpx.RequestError as e:
            # TRANSIENT FAILURE FIX: Distinguish between transient and persistent errors
            error_str = str(e).lower()
            is_transient = any(
                pattern in error_str
                for pattern in [
                    "connection",
                    "timeout",
                    "network",
                    "reset",
                    "broken pipe",
                    "503",
                    "502",
                    "504",
                ]
            )

            status = HealthCheckStatus.ERROR
            error_type = "transient" if is_transient else "persistent"
            error_message = f"Request error ({error_type}): {str(e)[:100]}"
            response_time_ms = (time.time() - start_time) * 1000

            if is_transient:
                logger.debug(f"Transient request error for {model_id}: {e}")
            else:
                logger.warning(f"Persistent request error for {model_id}: {e}")
        except Exception as e:
            # TRANSIENT FAILURE FIX: Handle unexpected errors gracefully
            status = HealthCheckStatus.ERROR
            error_message = f"Unexpected error: {str(e)[:100]}"
            response_time_ms = (time.time() - start_time) * 1000
            logger.error(f"Unexpected error checking {model_id}: {type(e).__name__}: {e}")

        return HealthCheckResult(
            provider=provider,
            model=model_id,
            gateway=gateway,
            status=status,
            response_time_ms=response_time_ms,
            error_message=error_message,
            http_status_code=http_status_code,
            checked_at=datetime.now(UTC),
        )

    def _get_gateway_endpoint(self, gateway: str) -> str | None:
        """Get the API endpoint URL for a gateway (DB-driven, with fallback)."""
        # DB-first: check gateway registry for chat_completions_endpoint
        try:
            from src.services.gateway_registry import get_gateway_registry

            registry = get_gateway_registry()
            entry = registry.get(gateway)
            if entry:
                endpoint = entry.get("chat_completions_endpoint")
                if endpoint:
                    return endpoint
        except Exception:
            pass

        # Derive from the registry's base_url before reaching for hardcoded values.
        # Only xai carries an explicit chat_completions_endpoint today, so without
        # this every other provider on the roster — openai, anthropic, moonshot —
        # resolves to None, the probe is skipped, and the status page reports
        # nothing for three quarters of production.
        try:
            from src.services.gateway_registry import get_gateway_registry

            base_url = (get_gateway_registry().get(gateway) or {}).get("base_url")
            if base_url:
                base = base_url.rstrip("/")
                if gateway == "anthropic":
                    # Anthropic speaks /v1/messages, not the OpenAI chat shape.
                    return base + ("/messages" if base.endswith("/v1") else "/v1/messages")
                return f"{base}/chat/completions"
        except Exception as e:
            # Registry unavailable (DB down, cache cold). Fall through to the
            # hardcoded map rather than skipping the probe entirely.
            logger.debug("Could not derive endpoint for %s from registry: %s", gateway, e)

        # Fallback to hardcoded endpoints
        return _FALLBACK_CHAT_ENDPOINTS.get(gateway)

    async def _get_auth_headers(self, gateway: str) -> dict[str, str]:
        """Get authentication headers for a gateway (DB-driven, with fallback)."""
        headers = {}

        # DB-first: resolve API key from registry
        try:
            from src.services.gateway_registry import get_provider_api_key

            api_key = get_provider_api_key(gateway)
            if api_key:
                if gateway == "anthropic":
                    # Anthropic authenticates with x-api-key and requires a version
                    # header; a Bearer token is rejected with 401, which would look
                    # like a broken key rather than a broken probe.
                    headers["x-api-key"] = api_key
                    headers["anthropic-version"] = "2023-06-01"
                else:
                    headers["Authorization"] = f"Bearer {api_key}"
                return headers
        except Exception:
            pass

        # Fallback to hardcoded key mapping
        from src.config import Config

        # Every gateway on the production roster must be here. openai, anthropic
        # and moonshot were missing, so whenever the registry could not name
        # their key (no api_key_env_var on the providers row, registry
        # unavailable) their probes went out with no credentials at all.
        _fallback_key_mapping = {
            "openai": getattr(Config, "OPENAI_API_KEY", None),
            "anthropic": getattr(Config, "ANTHROPIC_API_KEY", None),
            "moonshot": getattr(Config, "MOONSHOT_API_KEY", None),
            "openrouter": getattr(Config, "OPENROUTER_API_KEY", None),
            "featherless": getattr(Config, "FEATHERLESS_API_KEY", None),
            "deepinfra": getattr(Config, "DEEPINFRA_API_KEY", None),
            "groq": getattr(Config, "GROQ_API_KEY", None),
            "fireworks": getattr(Config, "FIREWORKS_API_KEY", None),
            "together": getattr(Config, "TOGETHER_API_KEY", None),
            "xai": getattr(Config, "XAI_API_KEY", None),
            "cerebras": getattr(Config, "CEREBRAS_API_KEY", None),
        }

        api_key = _fallback_key_mapping.get(gateway)
        if api_key:
            if gateway == "anthropic":
                headers["x-api-key"] = api_key
                headers["anthropic-version"] = "2023-06-01"
            else:
                headers["Authorization"] = f"Bearer {api_key}"

        return headers

    def _warn_missing_credential(self, gateway: str) -> None:
        """Log once per gateway per process that probes are skipped for lack of a key."""
        warned = self.__dict__.setdefault("_missing_credential_warned", set())
        if gateway in warned:
            return
        warned.add(gateway)
        logger.warning(
            "Health probes for gateway '%s' skipped: no API key resolved in this "
            "process (registry api_key_env_var and fallback both empty). Nothing is "
            "recorded for these models until a key is configured.",
            gateway,
        )

    async def _process_health_check_result(self, result: HealthCheckResult):
        """
        Process health check result and update database

        Updates:
        - model_health_tracking table
        - model_health_history table
        - Creates/updates incidents
        - Updates circuit breaker state
        - Schedules next check
        """
        try:
            from src.config.supabase_config import supabase

            is_success = result.status == HealthCheckStatus.SUCCESS
            # A throttled or unauthorized probe measured OUR access, not the
            # model. It must not count as an error, must not move the circuit
            # breaker, and must not open an incident. See UNMEASURED_STATUSES.
            is_unmeasured = result.status in UNMEASURED_STATUSES

            if result.status == HealthCheckStatus.RATE_LIMITED:
                cooldown = self._note_provider_throttled(result.provider)
                logger.info(
                    "Health probe throttled by %s on %s — pausing that provider's probes "
                    "for %.0fs. Recorded as unmeasured, not as a model failure.",
                    result.provider,
                    result.model,
                    cooldown,
                )
            elif result.status == HealthCheckStatus.UNAUTHORIZED:
                # Almost always a missing or wrong provider key on OUR side.
                # Loud, distinct, and actionable — never a silent model outage.
                logger.warning(
                    "Health probe UNAUTHORIZED for %s/%s (gateway=%s, http=%s). This is a "
                    "gateway credential problem, not a model outage — check the provider "
                    "key for '%s'. Recorded as unmeasured.",
                    result.provider,
                    result.model,
                    result.gateway,
                    result.http_status_code,
                    result.gateway or result.provider,
                )
            elif is_success:
                self._note_provider_ok(result.provider)

            # TRANSIENT FAILURE FIX: Get current health data with improved retry logic
            current = None
            max_retries = 3  # Increased from 2 to 3
            retry_delays = [0.5, 1.0, 2.0]  # Exponential backoff

            for attempt in range(max_retries):
                try:
                    current = await asyncio.to_thread(
                        lambda: supabase.table("model_health_tracking")
                        .select("*")
                        .eq("provider", result.provider)
                        .eq("model", result.model)
                        .maybe_single()
                        .execute()
                    )
                    break  # Success, exit retry loop
                except Exception as query_error:
                    # TRANSIENT FAILURE FIX: Check if error is transient before retrying
                    error_str = str(query_error).lower()
                    is_transient = any(
                        pattern in error_str
                        for pattern in [
                            "timeout",
                            "connection",
                            "network",
                            "503",
                            "502",
                            "unavailable",
                        ]
                    )

                    if is_transient and attempt < max_retries - 1:
                        delay = retry_delays[attempt] if attempt < len(retry_delays) else 2.0
                        logger.debug(
                            f"Transient error querying health tracking for {result.model} "
                            f"(attempt {attempt + 1}/{max_retries}), retrying in {delay}s..."
                        )
                        await asyncio.sleep(delay)
                        continue

                    # Non-transient error or final retry
                    if attempt == max_retries - 1:
                        logger.debug(
                            f"Health tracking query failed for {result.model} after {max_retries} attempts: "
                            f"{type(query_error).__name__}: {str(query_error)[:100]}"
                        )
                    return

            # Handle case where response is None (e.g., Supabase client not initialized or table doesn't exist)
            if current is None:
                # Log at debug level - this happens frequently during initial setup
                # or when model_health_tracking table is not configured
                logger.debug(
                    f"Supabase query returned None for health tracking on {result.model}. "
                    "This may indicate the model_health_tracking table is not configured."
                )
                return

            current_data = current.data if current.data else {}

            # Calculate new values.
            #
            # call_count counts probes ISSUED (unmeasured ones included) so the
            # real request volume stays visible. success_count + error_count are
            # the MEASURED outcomes and deliberately no longer sum to
            # call_count: the difference is exactly how often the prober could
            # not get an answer. Counting 419,542 throttled probes as errors is
            # what produced a 95% "error rate" for models serving live traffic.
            call_count = current_data.get("call_count", 0) + 1
            success_count = (
                current_data.get("success_count", 0) + 1
                if is_success
                else current_data.get("success_count", 0)
            )
            if is_success or is_unmeasured:
                error_count = current_data.get("error_count", 0)
            else:
                error_count = current_data.get("error_count", 0) + 1

            # An unmeasured probe leaves both streaks untouched. It is neither
            # evidence of health nor of failure, so it can neither open the
            # circuit breaker nor heal one that is already open.
            if is_unmeasured:
                consecutive_failures = current_data.get("consecutive_failures", 0) or 0
                consecutive_successes = current_data.get("consecutive_successes", 0) or 0
            else:
                consecutive_failures = (
                    0 if is_success else current_data.get("consecutive_failures", 0) + 1
                )
                consecutive_successes = (
                    current_data.get("consecutive_successes", 0) + 1 if is_success else 0
                )

            # Update average response time
            current_avg = current_data.get("average_response_time_ms", 0) or 0
            if result.response_time_ms:
                new_avg = ((current_avg * (call_count - 1)) + result.response_time_ms) / call_count
            else:
                new_avg = current_avg

            # Calculate circuit breaker state. Unmeasured probes are inert: the
            # state carries over verbatim rather than being recomputed, so a
            # long throttling window cannot walk an OPEN breaker to HALF_OPEN
            # (or trip a CLOSED one) on evidence about our quota.
            if is_unmeasured:
                circuit_breaker_state = CircuitBreakerState(
                    current_data.get("circuit_breaker_state") or "closed"
                )
            else:
                circuit_breaker_state = self._calculate_circuit_breaker_state(
                    current_data.get("circuit_breaker_state", "closed"),
                    consecutive_failures,
                    consecutive_successes,
                )

            # Calculate next check time. Failure only ever LENGTHENS the
            # interval now — see _next_check_interval for why the old
            # "check failing models more often" rule was a feedback loop.
            tier = MonitoringTier(current_data.get("monitoring_tier") or "standard")
            interval = self._next_check_interval(tier, result)

            next_check_at = datetime.now(UTC) + timedelta(seconds=interval)

            # Preserve existing uptime percentages - they are calculated from actual history
            # by the _aggregate_hourly_metrics background task. Only set initial defaults
            # for new models that don't have values yet.
            existing_uptime_24h = current_data.get("uptime_percentage_24h")
            existing_uptime_7d = current_data.get("uptime_percentage_7d")
            existing_uptime_30d = current_data.get("uptime_percentage_30d")

            # Update model_health_tracking
            update_data = {
                "provider": result.provider,
                "model": result.model,
                "gateway": result.gateway,
                "last_status": result.status.value,
                "last_response_time_ms": result.response_time_ms,
                "last_called_at": result.checked_at.isoformat(),
                "call_count": call_count,
                "success_count": success_count,
                "error_count": error_count,
                "average_response_time_ms": new_avg,
                "consecutive_failures": consecutive_failures,
                "consecutive_successes": consecutive_successes,
                "circuit_breaker_state": circuit_breaker_state.value,
                "last_error_message": result.error_message if not is_success else None,
                "last_success_at": (
                    result.checked_at.isoformat()
                    if is_success
                    else current_data.get("last_success_at")
                ),
                # An unmeasured probe is not a failure, so it must not move
                # last_failure_at — that timestamp is what an operator reads to
                # answer "when did this model last actually break?".
                "last_failure_at": (
                    result.checked_at.isoformat()
                    if not (is_success or is_unmeasured)
                    else current_data.get("last_failure_at")
                ),
                "next_check_at": next_check_at.isoformat(),
                # Preserve existing uptime percentages (calculated by aggregate task)
                # Default to 100.0 for new models - they will be updated by the aggregate task
                "uptime_percentage_24h": (
                    existing_uptime_24h if existing_uptime_24h is not None else 100.0
                ),
                "uptime_percentage_7d": (
                    existing_uptime_7d if existing_uptime_7d is not None else 100.0
                ),
                "uptime_percentage_30d": (
                    existing_uptime_30d if existing_uptime_30d is not None else 100.0
                ),
                "updated_at": datetime.now(UTC).isoformat(),
            }

            # Upsert to database
            await asyncio.to_thread(
                lambda: supabase.table("model_health_tracking").upsert(update_data).execute()
            )

            # Insert into health history
            history_data = {
                "provider": result.provider,
                "model": result.model,
                "gateway": result.gateway,
                "checked_at": result.checked_at.isoformat(),
                "status": result.status.value,
                "response_time_ms": result.response_time_ms,
                "error_message": result.error_message,
                "http_status_code": result.http_status_code,
                "circuit_breaker_state": circuit_breaker_state.value,
            }
            await asyncio.to_thread(
                lambda: supabase.table("model_health_history").insert(history_data).execute()
            )

            # Handle incidents. An unmeasured probe opens nothing and resolves
            # nothing: paging on "our key hit a quota" is how a monitoring
            # system trains its operators to ignore it.
            if is_unmeasured:
                pass
            elif not is_success:
                await self._create_or_update_incident(result, consecutive_failures)
            elif consecutive_successes >= 3:
                await self._resolve_incidents(result)

            logger.debug(
                f"Processed health check for {result.model}: {result.status.value} "
                f"({result.response_time_ms:.0f}ms)"
                if result.response_time_ms
                else f"Processed health check for {result.model}: {result.status.value}"
            )

        except Exception as e:
            logger.error(
                f"Failed to process health check result for {result.model}: {e}", exc_info=True
            )

    def _calculate_circuit_breaker_state(
        self,
        current_state: str,
        consecutive_failures: int,
        consecutive_successes: int,
    ) -> CircuitBreakerState:
        """
        Calculate circuit breaker state based on failure patterns.

        TRANSIENT FAILURE FIX: More lenient thresholds to avoid false positives
        from transient network issues and cold starts.

        Circuit breaker logic:
        - CLOSED: Normal operation, failures < 8
        - OPEN: Too many failures (≥8), block requests temporarily
        - HALF_OPEN: Testing recovery, allow limited traffic

        Args:
            current_state: Current circuit breaker state
            consecutive_failures: Number of consecutive failures
            consecutive_successes: Number of consecutive successes

        Returns:
            New circuit breaker state
        """
        current = CircuitBreakerState(current_state)

        # TRANSIENT FAILURE FIX: Increased threshold from 5 to 8 consecutive failures
        # Many models have occasional timeouts due to cold starts or network issues
        # We don't want to trip the circuit breaker on transient failures
        FAILURE_THRESHOLD = 8  # Increased from 5
        SUCCESS_THRESHOLD = 3  # Keep at 3 for quick recovery

        if current == CircuitBreakerState.CLOSED:
            if consecutive_failures >= FAILURE_THRESHOLD:
                logger.warning(
                    f"Circuit breaker opening after {consecutive_failures} consecutive failures "
                    f"(threshold: {FAILURE_THRESHOLD})"
                )
                return CircuitBreakerState.OPEN
            return CircuitBreakerState.CLOSED

        elif current == CircuitBreakerState.OPEN:
            # TRANSIENT FAILURE FIX: Auto-transition to HALF_OPEN after being OPEN
            # This allows the system to test recovery automatically
            # In a production system, this would be time-based (e.g., after 60s)
            logger.info("Circuit breaker transitioning from OPEN to HALF_OPEN for recovery test")
            return CircuitBreakerState.HALF_OPEN

        elif current == CircuitBreakerState.HALF_OPEN:
            if consecutive_successes >= SUCCESS_THRESHOLD:
                logger.info(
                    f"Circuit breaker closing after {consecutive_successes} consecutive successes "
                    f"(threshold: {SUCCESS_THRESHOLD})"
                )
                return CircuitBreakerState.CLOSED
            if consecutive_failures >= 1:
                logger.warning("Circuit breaker reopening after failure in HALF_OPEN state")
                return CircuitBreakerState.OPEN
            return CircuitBreakerState.HALF_OPEN

        return CircuitBreakerState.CLOSED

    async def _create_or_update_incident(
        self, result: HealthCheckResult, consecutive_failures: int
    ):
        """Create or update incident for failing model"""
        try:
            from src.config.supabase_config import supabase

            # TRANSIENT FAILURE FIX: Check for active incident with improved retry logic
            active = None
            max_retries = 3  # Increased from 2 to 3
            retry_delays = [0.5, 1.0, 2.0]  # Exponential backoff

            for attempt in range(max_retries):
                try:
                    active = await asyncio.to_thread(
                        lambda: supabase.table("model_health_incidents")
                        .select("*")
                        .eq("provider", result.provider)
                        .eq("model", result.model)
                        .eq("gateway", result.gateway)
                        .eq("status", "active")
                        .order("started_at", desc=True)
                        .limit(1)
                        .maybe_single()
                        .execute()
                    )
                    break  # Success, exit retry loop
                except Exception as query_error:
                    # TRANSIENT FAILURE FIX: Check if error is transient before retrying
                    error_str = str(query_error).lower()
                    is_transient = any(
                        pattern in error_str
                        for pattern in [
                            "timeout",
                            "connection",
                            "network",
                            "503",
                            "502",
                            "unavailable",
                        ]
                    )

                    if is_transient and attempt < max_retries - 1:
                        delay = retry_delays[attempt] if attempt < len(retry_delays) else 2.0
                        logger.debug(
                            f"Transient error querying incidents for {result.model} "
                            f"(attempt {attempt + 1}/{max_retries}), retrying in {delay}s..."
                        )
                        await asyncio.sleep(delay)
                        continue

                    # Non-transient error or final retry
                    if attempt == max_retries - 1:
                        logger.debug(
                            f"Incident query failed for {result.model} after {max_retries} attempts: "
                            f"{type(query_error).__name__}: {str(query_error)[:100]}"
                        )
                    return

            # Handle case where response is None (e.g., Supabase client not initialized or table doesn't exist)
            if active is None:
                # Log at debug level - this happens frequently and is usually due to
                # the model_health_incidents table not existing or RLS policy issues
                logger.debug(
                    f"Supabase query returned None for incident check on {result.model}. "
                    "This may indicate the model_health_incidents table is not configured."
                )
                return

            if active.data:
                # Update existing incident
                incident_id = active.data["id"]
                await asyncio.to_thread(
                    lambda: supabase.table("model_health_incidents")
                    .update(
                        {
                            "error_count": active.data["error_count"] + 1,
                            "error_message": result.error_message,
                            "updated_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    .eq("id", incident_id)
                    .execute()
                )
            else:
                # Create new incident
                severity = self._determine_incident_severity(consecutive_failures)
                incident_type = self._map_status_to_incident_type(result.status)

                await asyncio.to_thread(
                    lambda: supabase.table("model_health_incidents")
                    .insert(
                        {
                            "provider": result.provider,
                            "model": result.model,
                            "gateway": result.gateway,
                            "incident_type": incident_type,
                            "severity": severity.value,
                            "started_at": result.checked_at.isoformat(),
                            "error_message": result.error_message,
                            "status": "active",
                        }
                    )
                    .execute()
                )

        except Exception as e:
            logger.error(f"Failed to create/update incident: {e}")

    async def _resolve_incidents(self, result: HealthCheckResult):
        """Resolve active incidents for a now-healthy model"""
        try:
            from src.config.supabase_config import supabase

            now = datetime.now(UTC)

            await asyncio.to_thread(
                lambda: supabase.table("model_health_incidents")
                .update(
                    {
                        "resolved_at": now.isoformat(),
                        "status": "resolved",
                        "resolution_notes": "Model recovered and passed health checks",
                        "updated_at": now.isoformat(),
                    }
                )
                .eq("provider", result.provider)
                .eq("model", result.model)
                .eq("gateway", result.gateway)
                .eq("status", "active")
                .execute()
            )

        except Exception as e:
            logger.error(f"Failed to resolve incidents: {e}")

    def _determine_incident_severity(self, consecutive_failures: int) -> IncidentSeverity:
        """Determine incident severity based on failure count"""
        if consecutive_failures >= 10:
            return IncidentSeverity.CRITICAL
        elif consecutive_failures >= 5:
            return IncidentSeverity.HIGH
        elif consecutive_failures >= 3:
            return IncidentSeverity.MEDIUM
        else:
            return IncidentSeverity.LOW

    def _map_status_to_incident_type(self, status: HealthCheckStatus) -> str:
        """Map health check status to incident type"""
        mapping = {
            HealthCheckStatus.ERROR: "outage",
            HealthCheckStatus.TIMEOUT: "timeout",
            HealthCheckStatus.RATE_LIMITED: "rate_limit",
            HealthCheckStatus.UNAUTHORIZED: "authentication",
            HealthCheckStatus.NOT_FOUND: "unavailable",
        }
        return mapping.get(status, "unknown")

    async def _publish_health_to_cache(self):
        """Publish aggregated health data to Redis cache for main API consumption"""
        try:
            from src.config.redis_config import get_redis_config
            from src.config.supabase_config import supabase
            from src.services.simple_health_cache import simple_health_cache

            # Debug log to check Redis connection
            redis_config = get_redis_config()
            redis_host = redis_config.redis_host
            logger.info(f"Attempting to publish health data to Redis (host: {redis_host})")

            # Query aggregated health data from database
            # Get model health data
            models_response = await asyncio.to_thread(
                lambda: supabase.table("model_health_tracking")
                .select(
                    "provider, model, gateway, last_status, last_response_time_ms, uptime_percentage_24h, error_count, call_count, last_called_at"
                )
                .eq("is_enabled", True)
                .order("last_called_at", desc=True)
                .limit(500)  # Limit for cache size
                .execute()
            )

            models_data = []
            for m in models_response.data or []:
                # The 'provider' column in model_health_tracking actually stores the gateway name
                # (e.g., openrouter, featherless, fireworks) due to how record_model_call works.
                # Use 'provider' as fallback for 'gateway' when gateway is not set.
                stored_provider = m.get("provider") or "unknown"
                stored_gateway = m.get("gateway")
                # If gateway is not set, use provider as gateway since that's what's stored
                effective_gateway = stored_gateway if stored_gateway else stored_provider
                models_data.append(
                    {
                        "model_id": m.get("model") or "unknown",
                        "provider": stored_provider,
                        "gateway": effective_gateway,
                        "status": "healthy" if m.get("last_status") == "success" else "unhealthy",
                        "response_time_ms": m.get("last_response_time_ms"),
                        "avg_response_time_ms": m.get("last_response_time_ms"),
                        "uptime_percentage": m.get("uptime_percentage_24h", 0.0),
                        "error_count": m.get("error_count", 0),
                        "total_requests": m.get("call_count", 0),
                        "last_checked": m.get("last_called_at"),
                    }
                )

            if models_data:
                await asyncio.to_thread(simple_health_cache.cache_models_health, models_data)
                logger.debug(f"Published {len(models_data)} models health to Redis cache")

            # Aggregate provider data
            providers_map = {}
            for m in models_data:
                provider = m.get("provider", "unknown")
                gateway = m.get("gateway", "unknown")
                key = f"{gateway}:{provider}"
                if key not in providers_map:
                    providers_map[key] = {
                        "provider": provider,
                        "gateway": gateway,
                        "status": "online",
                        "total_models": 0,
                        "healthy_models": 0,
                        "degraded_models": 0,
                        "unhealthy_models": 0,
                        "avg_response_time_ms": 0,
                        "overall_uptime": 0,
                        "response_times": [],
                    }
                p = providers_map[key]
                p["total_models"] += 1
                if m.get("status") == "healthy":
                    p["healthy_models"] += 1
                else:
                    p["unhealthy_models"] += 1
                if m.get("response_time_ms"):
                    p["response_times"].append(m["response_time_ms"])

            # Calculate averages and status
            providers_data = []
            for p in providers_map.values():
                if p["response_times"]:
                    p["avg_response_time_ms"] = sum(p["response_times"]) / len(p["response_times"])
                if p["total_models"] > 0:
                    p["overall_uptime"] = (p["healthy_models"] / p["total_models"]) * 100
                if p["unhealthy_models"] > p["total_models"] * 0.5:
                    p["status"] = "offline"
                elif p["unhealthy_models"] > 0:
                    p["status"] = "degraded"
                del p["response_times"]  # Remove temp data
                providers_data.append(p)

            if providers_data:
                await asyncio.to_thread(simple_health_cache.cache_providers_health, providers_data)
                logger.debug(f"Published {len(providers_data)} providers health to Redis cache")

            # Get total counts from openrouter_models table (not just tracked)
            # NOTE: We get total counts FIRST so we can properly calculate healthy/unhealthy
            try:
                catalog_models_response = await asyncio.to_thread(
                    lambda: supabase.table("openrouter_models")
                    .select("id", count="exact", head=True)
                    .execute()
                )
                total_models = (
                    catalog_models_response.count
                    if catalog_models_response.count is not None
                    else 0
                )
                logger.info(f"Got {total_models} total models from openrouter_models table")
            except Exception as e:
                logger.warning(
                    f"Failed to get models from 'openrouter_models' table: {e}, trying models table"
                )
                try:
                    catalog_models_response = await asyncio.to_thread(
                        lambda: supabase.table("models")
                        .select("id", count="exact", head=True)
                        .execute()
                    )
                    total_models = (
                        catalog_models_response.count
                        if catalog_models_response.count is not None
                        else 0
                    )
                    logger.info(f"Got {total_models} total models from models table")
                except Exception as e2:
                    logger.warning(f"Failed to get models catalog count: {e2}")
                    total_models = 0

            try:
                # Get all providers from providers table
                providers_response = await asyncio.to_thread(
                    lambda: supabase.table("providers")
                    .select("id", count="exact", head=True)
                    .execute()
                )
                total_providers = (
                    providers_response.count if providers_response.count is not None else 0
                )
                logger.info(f"Got {total_providers} total providers from providers table")
            except Exception as e:
                logger.warning(f"Failed to get providers catalog count: {e}")
                total_providers = 0

            # Get gateway count from GATEWAY_CONFIG (not a database table)
            try:
                from src.services.monitoring.gateway_health_service import GATEWAY_CONFIG

                total_gateways = len(GATEWAY_CONFIG)
            except Exception:
                total_gateways = 0

            # Calculate system health from tracked models
            # NOTE: tracked counts are from models we actually checked health for
            tracked_models = len(models_data)
            tracked_healthy_models = sum(1 for m in models_data if m.get("status") == "healthy")
            tracked_unhealthy_models = tracked_models - tracked_healthy_models
            tracked_providers = len(providers_data)
            healthy_providers = sum(1 for p in providers_data if p.get("status") == "online")
            degraded_providers = sum(1 for p in providers_data if p.get("status") == "degraded")
            unhealthy_providers = sum(1 for p in providers_data if p.get("status") == "offline")

            # IMPORTANT: healthy_models and unhealthy_models must be based on total_models
            # Report only what we actually know from tracked data
            # Otherwise, report 0 healthy until we have actual health data
            if tracked_models > 0 and total_models > 0:
                # For models we haven't tracked, we don't know their status
                # Report only what we actually know: healthy = tracked healthy, unhealthy = tracked unhealthy
                # Untracked models are in "unknown" state (not counted as healthy or unhealthy)
                healthy_models = tracked_healthy_models
                unhealthy_models = tracked_unhealthy_models
                # Ensure healthy_models never exceeds total_models (data consistency)
                healthy_models = min(healthy_models, total_models)
                unhealthy_models = min(unhealthy_models, total_models - healthy_models)
            else:
                # No tracking data available
                healthy_models = 0
                unhealthy_models = 0

            # Determine overall status based on tracked data
            if tracked_models == 0:
                overall_status = "unknown"
            elif (
                unhealthy_providers == 0
                and degraded_providers == 0
                and tracked_healthy_models == tracked_models
            ):
                overall_status = "healthy"
            elif tracked_providers > 0 and unhealthy_providers >= tracked_providers * 0.5:
                overall_status = "unhealthy"
            elif unhealthy_providers > 0 or degraded_providers > 0 or tracked_unhealthy_models > 0:
                overall_status = "degraded"
            else:
                overall_status = "healthy"

            # Calculate system uptime from tracked models
            system_uptime = (
                (tracked_healthy_models / tracked_models * 100) if tracked_models > 0 else 0.0
            )

            # Calculate healthy gateways based on provider health data
            # A gateway is considered healthy if at least one of its providers is online
            gateway_health = {}
            for p in providers_data:
                gw = p.get("gateway", "unknown")
                if gw not in gateway_health:
                    gateway_health[gw] = {
                        "healthy": False,
                        "status": "offline",
                        "latency_ms": 0,
                        "available": False,
                        "last_check": None,
                        "error": None,
                    }
                if p.get("status") == "online":
                    gateway_health[gw]["healthy"] = True
                    gateway_health[gw]["status"] = "online"
                    gateway_health[gw]["available"] = True
                    gateway_health[gw]["latency_ms"] = p.get("avg_response_time_ms", 0)
                    gateway_health[gw]["last_check"] = p.get("last_checked")
                elif p.get("status") == "degraded" and gateway_health[gw]["status"] == "offline":
                    gateway_health[gw]["status"] = "degraded"

            # Add all gateways from GATEWAY_CONFIG that aren't tracked yet
            # Check cache and API key status to determine appropriate status
            try:
                from src.services.monitoring.gateway_health_service import GATEWAY_CONFIG

                for gateway_name, gateway_config in GATEWAY_CONFIG.items():
                    if gateway_name not in gateway_health:
                        # Check if API key is configured (static_catalog is valid for some gateways)
                        api_key = gateway_config.get("api_key")
                        url = gateway_config.get("url")
                        # Gateway is considered configured if it has an API key OR doesn't need one (url is None)
                        has_api_key = api_key is not None and api_key != ""
                        needs_api_key = (
                            url is not None
                        )  # Gateways with url=None use static catalogs

                        # Check if cache has models
                        cache = gateway_config.get("cache", {})
                        cache_data = cache.get("data") if cache else None
                        has_cached_models = (
                            cache_data is not None and len(cache_data) > 0 if cache_data else False
                        )
                        model_count = len(cache_data) if has_cached_models else 0

                        # Determine status and error based on configuration state
                        if needs_api_key and not has_api_key:
                            status = "unconfigured"
                            error_msg = f"API key not configured. Set {gateway_config.get('api_key_env', 'API_KEY')} environment variable."
                            is_healthy = False
                        elif has_cached_models:
                            # Has models in cache - gateway is available
                            status = "healthy"
                            error_msg = None
                            is_healthy = True
                        elif not needs_api_key:
                            # Static catalog gateway without cached models yet
                            status = "pending"
                            error_msg = "Static catalog not yet loaded. Models will appear on first request."
                            is_healthy = False
                        else:
                            # Has API key but no models in cache - needs sync
                            status = "pending"
                            error_msg = (
                                "Models not yet synced. They will appear when first accessed."
                            )
                            is_healthy = False

                        gateway_health[gateway_name] = {
                            "healthy": is_healthy,
                            "status": status,
                            "latency_ms": None,
                            "available": is_healthy,
                            "last_check": datetime.now(UTC).isoformat(),
                            "error": error_msg,
                            "total_models": model_count,
                            "configured": has_api_key or not needs_api_key,
                        }
            except Exception as e:
                logger.warning(f"Failed to add unconfigured gateways: {e}")

            healthy_gateways = sum(1 for g in gateway_health.values() if g.get("healthy", False))

            system_data = {
                "overall_status": overall_status,
                "total_providers": total_providers,
                "healthy_providers": healthy_providers,
                "degraded_providers": degraded_providers,
                "unhealthy_providers": unhealthy_providers,
                "total_models": total_models,
                "healthy_models": healthy_models,
                "degraded_models": 0,  # Not tracked - models are either healthy or unhealthy
                "unhealthy_models": unhealthy_models,
                "total_gateways": total_gateways,
                "healthy_gateways": healthy_gateways,
                "tracked_models": tracked_models,
                "tracked_providers": tracked_providers,
                "system_uptime": system_uptime,
                "last_updated": datetime.now(UTC).isoformat(),
            }

            await asyncio.to_thread(simple_health_cache.cache_system_health, system_data)
            await asyncio.to_thread(simple_health_cache.cache_gateways_health, gateway_health)
            # Clarify tracked vs catalog counts: the catalog total includes rows for
            # providers we do not serve, so it is never a health denominator.
            logger.info(
                f"Published health data to Redis cache: "
                f"{total_models} models in catalog ({healthy_models} healthy, {unhealthy_models} unhealthy), "
                f"{total_providers} providers, {total_gateways} gateways ({healthy_gateways} healthy / {len(gateway_health)} cached), "
                f"tracked: {tracked_models} models "
                f"(Note: tracked count includes models from all {total_gateways} gateways + historical models, not just catalog)"
            )

            # Alert on the models we actually measured. Dividing by total_models
            # (the legacy openrouter_models row count, 451 rows across every
            # provider ever synced) reported "12.4% healthy" while 56 of 87
            # measured models were fine.
            await self._check_health_threshold_and_alert(
                total_models=tracked_models,
                healthy_models=tracked_healthy_models,
                unhealthy_models=tracked_unhealthy_models,
                system_uptime=system_uptime,
            )

        except Exception as e:
            # TRANSIENT FAILURE FIX: Better error handling for Redis cache failures
            error_str = str(e).lower()
            is_redis_transient = any(
                pattern in error_str
                for pattern in [
                    "timeout",
                    "connection",
                    "redis",
                    "upstash",
                    "network",
                    "unavailable",
                ]
            )

            if is_redis_transient:
                logger.warning(
                    f"Transient Redis cache publish failure (will retry next cycle): "
                    f"{type(e).__name__}: {str(e)[:100]}"
                )
            else:
                logger.error(
                    f"Failed to publish health data to Redis cache: "
                    f"{type(e).__name__}: {str(e)[:200]}"
                )
            # Don't fail the monitoring if cache publish fails - graceful degradation

    async def _check_health_threshold_and_alert(
        self,
        total_models: int,
        healthy_models: int,
        unhealthy_models: int,
        system_uptime: float,
    ):
        """
        Check if health has degraded below threshold and send Sentry alerts.

        Alerts when:
        - Overall health drops below 90%
        - Critical degradation below 85%

        An alert is sent only when it carries news: the severity changed, the
        health percentage moved by at least HEALTH_ALERT_MIN_DELTA_PCT points,
        or HEALTH_ALERT_REPEAT_SECONDS passed since the last one. Recovering
        above the threshold resets the state, so the next degradation alerts.

        Args:
            total_models: Number of models measured (the denominator)
            healthy_models: Number of healthy models
            unhealthy_models: Number of unhealthy models
            system_uptime: System uptime percentage
        """
        try:
            # Calculate health percentage
            if total_models == 0:
                return

            health_pct = (healthy_models / total_models) * 100

            # Check threshold - alert if below 90%
            HEALTH_THRESHOLD = 90.0

            if health_pct >= HEALTH_THRESHOLD:
                self._last_health_alert = None
                return

            if health_pct < HEALTH_THRESHOLD:
                # Determine severity
                if health_pct < 85.0:
                    severity = "critical"
                    emoji = "\U0001f6a8"
                elif health_pct < 90.0:
                    severity = "error"
                    emoji = "\u26a0\ufe0f"
                else:
                    severity = "warning"
                    emoji = "\u26a0\ufe0f"

                now = time.monotonic()
                rounded_pct = round(health_pct)
                last = self._last_health_alert
                if (
                    last is not None
                    and last[0] == severity
                    and abs(last[1] - rounded_pct) < HEALTH_ALERT_MIN_DELTA_PCT
                    and now - last[2] < HEALTH_ALERT_REPEAT_SECONDS
                ):
                    logger.debug(
                        "Health still degraded at %.1f%% (%s); alert already sent",
                        health_pct,
                        severity,
                    )
                    return
                self._last_health_alert = (severity, rounded_pct, now)

                error_message = (
                    f"{emoji} HEALTH ALERT: Model health degraded to {health_pct:.1f}% "
                    f"(threshold: {HEALTH_THRESHOLD}%)\n"
                    f"Healthy: {healthy_models}/{total_models} measured models\n"
                    f"Unhealthy: {unhealthy_models} models\n"
                    f"System Uptime: {system_uptime:.1f}%"
                )

                logger.error(error_message)

                # Send to Sentry
                try:
                    import sentry_sdk

                    sentry_sdk.capture_message(
                        error_message,
                        level=severity,
                        extras={
                            "health_percentage": health_pct,
                            "healthy_models": healthy_models,
                            "unhealthy_models": unhealthy_models,
                            "total_models": total_models,
                            "system_uptime": system_uptime,
                            "threshold": HEALTH_THRESHOLD,
                        },
                        tags={
                            "health_alert": "true",
                            "severity": severity,
                        },
                    )
                    logger.info(f"Sent health degradation alert to Sentry (severity: {severity})")
                except Exception as sentry_error:
                    logger.warning(f"Failed to send Sentry alert: {sentry_error}")

        except Exception as e:
            logger.error(f"Error checking health threshold: {e}")

    async def prune_orphaned_tracking_rows(self, dry_run: bool = False) -> dict[str, Any]:
        """Disable ``model_health_tracking`` rows that name no catalog model.

        The table outlives the catalog and nothing prunes it: 123 tracked rows
        against 66 served models, and 30 of them answered "Model not found" on
        every probe — burning requests to manufacture failures for models we do
        not sell. Rows are marked ``is_enabled = false`` rather than deleted, so
        their history stays auditable and a model that returns to the catalog is
        re-enabled by the normal tracking path.

        Never raises. Returns a summary dict.
        """
        summary: dict[str, Any] = {"scanned": 0, "orphaned": 0, "disabled": 0, "dry_run": dry_run}
        try:
            catalog_ids = await asyncio.to_thread(_get_servable_model_ids)
            if not catalog_ids:
                # An empty scope means the lookup failed, not that we sell
                # nothing. Disabling every row on that reading would silently
                # stop all monitoring.
                logger.warning("Orphan prune skipped: catalog scope unavailable")
                summary["skipped_reason"] = "catalog_scope_unavailable"
                return summary

            from src.config.supabase_config import supabase

            response = await asyncio.to_thread(
                lambda: supabase.table("model_health_tracking")
                .select("provider, model, gateway")
                .eq("is_enabled", True)
                .execute()
            )
            rows = response.data or []
            summary["scanned"] = len(rows)

            orphans = [r for r in rows if not _is_in_catalog(r, catalog_ids)]
            summary["orphaned"] = len(orphans)
            if not orphans:
                return summary

            logger.info(
                "Orphan prune: %d of %d tracked rows match no catalog model (e.g. %s)",
                len(orphans),
                len(rows),
                [r.get("model") for r in orphans[:5]],
            )
            if dry_run:
                return summary

            for row in orphans:
                try:
                    await asyncio.to_thread(
                        lambda row=row: supabase.table("model_health_tracking")
                        .update({"is_enabled": False})
                        .eq("provider", row.get("provider"))
                        .eq("model", row.get("model"))
                        .execute()
                    )
                    summary["disabled"] += 1
                except Exception as exc:
                    logger.warning(
                        "Orphan prune: failed to disable %s/%s: %s",
                        row.get("provider"),
                        row.get("model"),
                        exc,
                    )
            logger.info("Orphan prune: disabled %d stale tracking row(s)", summary["disabled"])
        except Exception as exc:
            logger.error("Orphan prune failed: %s", exc, exc_info=True)
            summary["error"] = str(exc)[:200]
        return summary

    async def _tier_update_loop(self):
        """Periodically update model tiers based on usage patterns"""
        while self.monitoring_active:
            try:
                await asyncio.sleep(3600)  # Every hour

                if self._probe_budget().HEALTH_PROBE_PRUNE_ORPHANS:
                    await self.prune_orphaned_tracking_rows()

                from src.config.supabase_config import supabase

                # Call the database function to update tiers
                try:
                    await asyncio.to_thread(lambda: supabase.rpc("update_model_tier").execute())
                    logger.info("Updated model monitoring tiers based on usage")
                except Exception as rpc_error:
                    # Handle database function not found or schema cache issues
                    error_msg = str(rpc_error)
                    if "PGRST202" in error_msg or "Could not find the function" in error_msg:
                        logger.warning(
                            f"Database function 'update_model_tier' not found in schema cache. "
                            f"This may indicate the migration hasn't been applied or PostgREST needs a schema reload. "
                            f"Error: {error_msg}"
                        )
                        # Skip this iteration and try again next hour
                        continue
                    else:
                        # Re-raise other errors for proper logging
                        raise

            except Exception as e:
                logger.error(f"Error in tier update loop: {e}", exc_info=True)
                await asyncio.sleep(3600)

    async def _aggregate_metrics_loop(self):
        """Periodically aggregate metrics for performance"""
        while self.monitoring_active:
            try:
                await asyncio.sleep(300)  # Every 5 minutes

                # Aggregate hourly metrics
                await self._aggregate_hourly_metrics()

                logger.debug("Aggregated health metrics")

            except Exception as e:
                logger.error(f"Error in aggregate metrics loop: {e}", exc_info=True)
                await asyncio.sleep(300)

    async def _aggregate_hourly_metrics(self):
        """Aggregate hourly health metrics and update uptime percentages from actual history data"""
        try:
            from src.config.supabase_config import supabase

            # Calculate 24h uptime from model_health_history for all models
            # This uses actual success/failure counts from the last 24 hours
            now = datetime.now(UTC)
            twenty_four_hours_ago = now - timedelta(hours=24)
            seven_days_ago = now - timedelta(days=7)
            thirty_days_ago = now - timedelta(days=30)

            # Get all tracked models
            tracked_models = await asyncio.to_thread(
                lambda: supabase.table("model_health_tracking")
                .select("provider, model, gateway")
                .eq("is_enabled", True)
                .execute()
            )

            if not tracked_models.data:
                logger.debug("No tracked models found for uptime aggregation")
                return

            # Process models in batches to avoid overwhelming the database
            batch_size = 50
            updated_count = 0

            for i in range(0, len(tracked_models.data), batch_size):
                batch = tracked_models.data[i : i + batch_size]

                for model_data in batch:
                    try:
                        # Four synchronous queries per model: run them in a
                        # thread so a ~90-model sweep never holds the loop.
                        await asyncio.to_thread(
                            self._aggregate_model_uptime_sync,
                            supabase,
                            model_data["provider"],
                            model_data["model"],
                            now,
                            twenty_four_hours_ago,
                            seven_days_ago,
                            thirty_days_ago,
                        )
                        updated_count += 1

                    except Exception as e:
                        logger.warning(
                            f"Failed to aggregate metrics for {model_data.get('provider')}/{model_data.get('model')}: {e}"
                        )
                        continue

                # Small delay between batches to avoid rate limiting
                await asyncio.sleep(0.1)

            logger.info(f"Aggregated uptime metrics for {updated_count} models")

        except Exception as e:
            logger.error(f"Failed to aggregate hourly metrics: {e}", exc_info=True)

    @staticmethod
    def _aggregate_model_uptime_sync(
        supabase: Any,
        provider: str,
        model: str,
        now: datetime,
        twenty_four_hours_ago: datetime,
        seven_days_ago: datetime,
        thirty_days_ago: datetime,
    ) -> None:
        """Recompute one model's 24h/7d/30d uptime from history. Blocking; run in a thread."""

        def history_since(since: datetime) -> list[dict[str, Any]] | None:
            return (
                supabase.table("model_health_history")
                .select("status")
                .eq("provider", provider)
                .eq("model", model)
                .gte("checked_at", since.isoformat())
                .execute()
            ).data

        # Unmeasured probes (429 / auth) are excluded from both sides of the
        # ratio — see uptime_from_history.
        uptime_24h = uptime_from_history(history_since(twenty_four_hours_ago))
        uptime_7d = uptime_from_history(history_since(seven_days_ago))
        uptime_30d = uptime_from_history(history_since(thirty_days_ago))

        # Update the model_health_tracking table with calculated uptime
        supabase.table("model_health_tracking").update(
            {
                "uptime_percentage_24h": round(uptime_24h, 2),
                "uptime_percentage_7d": round(uptime_7d, 2),
                "uptime_percentage_30d": round(uptime_30d, 2),
                "updated_at": now.isoformat(),
            }
        ).eq("provider", provider).eq("model", model).execute()

    async def _incident_resolution_loop(self):
        """Check for auto-resolvable incidents"""
        while self.monitoring_active:
            try:
                await asyncio.sleep(600)  # Every 10 minutes

                # Check for incidents that should be auto-resolved
                # (e.g., active for > 24h with no recent failures)

            except Exception as e:
                logger.error(f"Error in incident resolution loop: {e}", exc_info=True)
                await asyncio.sleep(600)

    async def check_model_on_demand(
        self, provider: str, model: str, gateway: str
    ) -> HealthCheckResult | None:
        """
        Perform an immediate health check for a specific model

        Used for on-demand checking when a user requests a model.
        """
        model_data = {
            "provider": provider,
            "model": model,
            "gateway": gateway,
            "monitoring_tier": "on_demand",
        }

        result = await self._check_model_health(model_data)

        if result:
            await self._process_health_check_result(result)

        return result


# Global instance
intelligent_health_monitor = IntelligentHealthMonitor()
