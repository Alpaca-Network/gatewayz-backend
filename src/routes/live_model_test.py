"""
Live Model Test endpoint — admin-only inference sweep across all catalog models.

Sends a minimal chat completion to each model (or a filtered subset),
bypassing billing, and returns per-provider/per-model pass/fail stats.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.security.deps import require_admin_or_env_key

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/live-test", tags=["admin", "live-test"])

# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

SKIP_MODEL_PREFIXES = (
    "dall-e",
    "stable-diffusion",
    "sdxl",
    "flux",
    "midjourney",
    "text-embedding",
    "whisper",
    "tts-",
    "jina-embeddings",
    "nomic-embed",
    "bge-",
    "text-moderation",
)

SKIP_MODALITIES = {"image", "audio", "embedding", "tts", "stt", "moderation"}

TEST_MESSAGES = [{"role": "user", "content": "Say OK"}]
TEST_MAX_TOKENS = 5


class ModelTestResult(BaseModel):
    model_id: str
    gateway: str
    provider: str
    status: str = Field(description="pass, fail, skip, timeout, error")
    status_code: int | None = None
    latency_ms: float = 0.0
    error: str | None = None
    response_preview: str | None = None


class ProviderSummary(BaseModel):
    provider: str
    total: int = 0
    passed: int = 0
    failed: int = 0
    timed_out: int = 0
    errored: int = 0
    skipped: int = 0
    avg_latency_ms: float = 0.0


class LiveTestReport(BaseModel):
    timestamp: str
    duration_s: float = 0.0
    total_models: int = 0
    tested: int = 0
    passed: int = 0
    failed: int = 0
    timed_out: int = 0
    errored: int = 0
    skipped: int = 0
    pass_rate: float = 0.0
    by_provider: list[ProviderSummary] = []
    failures: list[ModelTestResult] = []
    results: list[ModelTestResult] = []
    persistence: dict | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_model_id(model: dict) -> str:
    """Get the model ID to send to the chat endpoint.

    Uses the same ID the catalog displays to users — the chat endpoint
    resolves it internally via model_transformations.
    """
    return model.get("id", model.get("provider_model_id", "unknown"))


def _should_skip(model: dict, skip_unhealthy: bool = True) -> str | None:
    # Skip known-down models before any network call (cheapest check first)
    if skip_unhealthy and model.get("health_status", "").lower() == "down":
        return "health_status: down"

    model_id = _get_model_id(model).lower()
    modality = model.get("modality", "").lower()
    if modality and modality in SKIP_MODALITIES:
        return f"non-chat modality: {modality}"
    for prefix in SKIP_MODEL_PREFIXES:
        if model_id.startswith(prefix) or f"/{prefix}" in model_id:
            return f"non-chat prefix: {prefix}"
    return None


async def _fetch_catalog(
    gateway: str | None,
    provider: str | None,
) -> list[dict]:
    """Fetch models from the DB (source of truth with provider_model_id)."""
    models: list[dict] = []

    # Use the same source as the /models API endpoint
    try:
        from src.services.models import get_cached_models

        gw = gateway or "all"
        result = get_cached_models(gw)
        if asyncio.iscoroutine(result):
            result = await result
        models = result or []
    except Exception as exc:
        logger.warning("Failed to fetch catalog: %s", exc)

    if provider:
        p = provider.lower()
        models = [
            m
            for m in models
            if m.get("provider_slug", "").lower() == p or m.get("source_gateway", "").lower() == p
        ]

    return models


async def _test_single_model(
    client: httpx.AsyncClient,
    model: dict,
    timeout_s: float,
    semaphore: asyncio.Semaphore,
    skip_unhealthy: bool = True,
) -> ModelTestResult:
    """Send a minimal chat completion to one model via the gateway."""
    model_id = _get_model_id(model)
    gateway = model.get("source_gateway", model.get("provider_slug", "unknown"))
    provider = model.get("provider_slug", gateway)

    skip_reason = _should_skip(model, skip_unhealthy)
    if skip_reason:
        return ModelTestResult(
            model_id=model_id,
            gateway=gateway,
            provider=provider,
            status="skip",
            error=skip_reason,
        )

    payload = {
        "model": model_id,
        "messages": TEST_MESSAGES,
        "max_tokens": TEST_MAX_TOKENS,
        "temperature": 0,
    }

    # Cap connect phase independently; read/write/pool all get timeout_s.
    # httpx.Timeout takes a positional default for all phases, then keyword overrides.
    per_phase_timeout = httpx.Timeout(timeout_s, connect=min(10.0, timeout_s))

    async with semaphore:
        start = time.monotonic()
        try:
            resp = await client.post(
                "/v1/chat/completions",
                json=payload,
                timeout=per_phase_timeout,
            )
            latency = (time.monotonic() - start) * 1000

            if resp.status_code == 200:
                body = resp.json()
                content = body.get("choices", [{}])[0].get("message", {}).get("content", "")
                return ModelTestResult(
                    model_id=model_id,
                    gateway=gateway,
                    provider=provider,
                    status="pass",
                    status_code=200,
                    latency_ms=round(latency, 1),
                    response_preview=content[:80] if content else "(empty)",
                )
            else:
                err = ""
                try:
                    eb = resp.json()
                    err = eb.get("error", {}).get("message", eb.get("detail", ""))
                except Exception:
                    err = resp.text[:200]
                return ModelTestResult(
                    model_id=model_id,
                    gateway=gateway,
                    provider=provider,
                    status="fail",
                    status_code=resp.status_code,
                    latency_ms=round(latency, 1),
                    error=f"HTTP {resp.status_code}: {err[:150]}",
                )

        except (httpx.TimeoutException, TimeoutError):
            latency = (time.monotonic() - start) * 1000
            return ModelTestResult(
                model_id=model_id,
                gateway=gateway,
                provider=provider,
                status="timeout",
                latency_ms=round(latency, 1),
                error=f"Timed out after {timeout_s}s",
            )
        except Exception as exc:
            latency = (time.monotonic() - start) * 1000
            return ModelTestResult(
                model_id=model_id,
                gateway=gateway,
                provider=provider,
                status="error",
                latency_ms=round(latency, 1),
                error=str(exc)[:200],
            )


def _build_provider_summaries(results: list[ModelTestResult]) -> list[ProviderSummary]:
    stats: dict[str, dict[str, Any]] = {}
    for r in results:
        p = r.provider
        if p not in stats:
            stats[p] = {
                "provider": p,
                "total": 0,
                "passed": 0,
                "failed": 0,
                "timed_out": 0,
                "errored": 0,
                "skipped": 0,
                "latencies": [],
            }
        s = stats[p]
        s["total"] += 1
        if r.status == "pass":
            s["passed"] += 1
            s["latencies"].append(r.latency_ms)
        elif r.status == "fail":
            s["failed"] += 1
        elif r.status == "timeout":
            s["timed_out"] += 1
        elif r.status == "error":
            s["errored"] += 1
        elif r.status == "skip":
            s["skipped"] += 1

    summaries = []
    for s in sorted(stats.values(), key=lambda x: x["passed"], reverse=True):
        lats = s.pop("latencies")
        s["avg_latency_ms"] = round(sum(lats) / len(lats), 1) if lats else 0.0
        summaries.append(ProviderSummary(**s))
    return summaries


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


def _sweep_api_key(admin_user: dict) -> str:
    """The key the sweep's test calls are made (and billed) with.

    A signed-in admin runs the sweep on their own key. The scheduled job signs
    in with the ADMIN_API_KEY env key, which is not a user key and cannot make
    inference calls, so in that case the sweep uses LIVE_TEST_API_KEY: an
    ordinary, capped user key kept in the server environment only.
    """
    import os

    if admin_user.get("auth") == "env_key":
        sweep_key = (os.environ.get("LIVE_TEST_API_KEY") or "").strip()
        if not sweep_key:
            raise HTTPException(
                status_code=503,
                detail="LIVE_TEST_API_KEY is not configured; the sweep has no key to test with",
            )
        return sweep_key

    own_key = admin_user.get("api_key", "")
    if not own_key:
        raise HTTPException(status_code=400, detail="Admin user has no API key")
    return own_key


@router.post("/run", response_model=LiveTestReport)
async def run_live_model_test(
    gateway: str | None = Query(None, description="Filter by gateway"),
    provider: str | None = Query(None, description="Filter by provider slug"),
    limit: int = Query(50, ge=0, le=5000, description="Max models to test (default 50, max 5000)"),
    concurrency: int = Query(10, ge=1, le=20, description="Parallel requests"),
    timeout: float = Query(60.0, ge=5, le=120, description="Per-model timeout (s)"),
    skip_unhealthy: bool = Query(True, description="Skip models with health_status=down"),
    persist: bool = Query(
        False,
        description=(
            "Persist FRESH per-model health verdicts from this sweep. When true, "
            "records precise call outcomes and marks consistently hard-failing "
            "(dead/404/5xx) models 'down'. 429/timeout/auth never hide a model. "
            "Default false (existing behavior unchanged)."
        ),
    ),
    admin_user: dict = Depends(require_admin_or_env_key),
) -> LiveTestReport:
    """
    Run a live inference test against all (or filtered) catalog models.

    Sends a minimal 5-token chat completion to each model through the gateway,
    using the admin user's API key (or LIVE_TEST_API_KEY for the scheduled job). Returns per-provider stats and failure details.

    **Warning**: This makes real inference calls. With 1000+ models at concurrency=5,
    expect ~10-30 minutes and a small credit cost (~$0.01-0.05).
    """
    import os

    admin_api_key = _sweep_api_key(admin_user)

    # Determine base URL for self-calls.
    # IMPORTANT: Do NOT use BASE_URL here — that is the external public URL which routes
    # through Cloudflare, causing circular 502 errors. Self-calls must stay internal.
    # LIVE_TEST_BASE_URL can be set to a Railway private URL if needed; otherwise
    # localhost:{PORT} is used, which is always reachable within the same container.
    port = os.environ.get("PORT", "8000")
    base_url = os.environ.get("LIVE_TEST_BASE_URL") or f"http://localhost:{port}"

    logger.info(
        "Admin %s triggered live model test (gateway=%s, provider=%s, limit=%s)",
        admin_user.get("email", "?"),
        gateway,
        provider,
        limit,
    )

    # 1. Fetch catalog
    models = await _fetch_catalog(gateway, provider)
    if limit and limit > 0:
        models = models[:limit]

    if not models:
        return LiveTestReport(
            timestamp=datetime.now(UTC).isoformat(),
            total_models=0,
        )

    # 2. Run tests
    semaphore = asyncio.Semaphore(concurrency)
    headers = {"Authorization": f"Bearer {admin_api_key}"}

    start_time = time.monotonic()

    # Tag self-calls so the security middleware skips velocity-mode recording for them.
    # The header is validated in the middleware by comparing the Bearer token against
    # ADMIN_API_KEY, so it cannot be forged by external clients.
    headers["X-Internal-Source"] = "live-test"

    async with httpx.AsyncClient(base_url=base_url, headers=headers) as client:
        tasks = [_test_single_model(client, m, timeout, semaphore, skip_unhealthy) for m in models]
        raw = await asyncio.gather(*tasks, return_exceptions=True)

    # Convert any unexpected exceptions into error results so one bad model cannot
    # crash the entire endpoint (return_exceptions=True prevents gather from propagating).
    results: list[ModelTestResult] = []
    for item in raw:
        if isinstance(item, BaseException):
            logger.error("Unexpected exception in _test_single_model: %s", item)
            results.append(
                ModelTestResult(
                    model_id="unknown",
                    gateway="unknown",
                    provider="unknown",
                    status="error",
                    error=str(item)[:200],
                )
            )
        else:
            results.append(item)

    duration = round(time.monotonic() - start_time, 1)

    # 3. Build report
    passed = sum(1 for r in results if r.status == "pass")
    failed = sum(1 for r in results if r.status == "fail")
    timed_out = sum(1 for r in results if r.status == "timeout")
    errored = sum(1 for r in results if r.status == "error")
    skipped = sum(1 for r in results if r.status == "skip")
    tested = passed + failed + timed_out + errored

    # Log status distribution for debugging
    status_dist = {}
    for r in results:
        status_dist[r.status] = status_dist.get(r.status, 0) + 1
    logger.info("Live test status distribution: %s", status_dist)

    failures = [r for r in results if r.status in ("fail", "timeout", "error")]

    report = LiveTestReport(
        timestamp=datetime.now(UTC).isoformat(),
        duration_s=duration,
        total_models=len(models),
        tested=tested,
        passed=passed,
        failed=failed,
        timed_out=timed_out,
        errored=errored,
        skipped=skipped,
        pass_rate=round(passed / tested * 100, 1) if tested else 0.0,
        by_provider=_build_provider_summaries(results),
        failures=failures[:200],  # Cap to avoid huge payloads
        results=list(results)[:500],  # Cap detailed results
    )

    logger.info(
        "Live test complete: %d/%d passed (%.1f%%) in %.1fs",
        passed,
        tested,
        report.pass_rate,
        duration,
    )

    # Optionally persist FRESH per-model health verdicts from this sweep.
    # Defensive: persistence must never fail the endpoint.
    if persist:
        try:
            from src.services.monitoring.model_health_sweep import persist_sweep_results

            report.persistence = await persist_sweep_results(results)
            logger.info("Live test persistence summary: %s", report.persistence)
        except Exception as exc:
            logger.error("Live test persistence failed: %s", exc)
            report.persistence = {"error": str(exc)[:200]}

    return report


@router.get("/status")
async def get_live_test_status(
    admin_user: dict = Depends(require_admin_or_env_key),
) -> dict:
    """Check if the live test endpoint is available."""
    return {
        "status": "available",
        "message": "POST /admin/live-test/run to start a test sweep",
        "timestamp": datetime.now(UTC).isoformat(),
    }
