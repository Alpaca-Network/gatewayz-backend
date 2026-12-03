import asyncio
import logging
import os
import secrets

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import REGISTRY

from src.config import Config

# Initialize structured logging
from src.config.logging_config import configure_logging
from src.constants import (
    FRONTEND_BETA_URL,
    FRONTEND_STAGING_URL,
    TAURI_DESKTOP_PROTOCOL_URL,
    TAURI_DESKTOP_URL,
)
from src.middleware.security_middleware import SecurityMiddleware
from src.middleware.selective_gzip_middleware import SelectiveGZipMiddleware
from src.services.startup import lifespan
from src.utils.validators import ensure_api_key_like, ensure_non_empty_string

configure_logging()
logger = logging.getLogger(__name__)

# Initialize Sentry for error monitoring with adaptive sampling
if Config.SENTRY_ENABLED and Config.SENTRY_DSN:
    import sentry_sdk

    # Options (send_default_pii=False, before_send scrubbing, adaptive
    # sampling) live in src/utils/sentry_init.py so tests can drive the real
    # SDK pipeline with the production configuration (threat model G5).
    from src.utils.sentry_init import build_sentry_init_kwargs

    sentry_sdk.init(**build_sentry_init_kwargs())
    logger.info(
        f"✅ Sentry initialized with adaptive sampling "
        f"(environment: {Config.SENTRY_ENVIRONMENT}, release: {Config.SENTRY_RELEASE})"
    )
else:
    logger.info("⏭️  Sentry disabled (SENTRY_ENABLED=false or SENTRY_DSN not set)")

# Constants
ERROR_INVALID_ADMIN_API_KEY = "Invalid admin API key"

# Cache dictionaries for models and providers
_models_cache = {"data": None, "timestamp": None, "ttl": 3600}  # 1 hour TTL

_huggingface_cache = {"data": {}, "timestamp": None, "ttl": 3600}  # 1 hour TTL

_provider_cache = {"data": None, "timestamp": None, "ttl": 3600}  # 1 hour TTL


# Admin key validation
def get_admin_key(credentials: HTTPAuthorizationCredentials = Depends(HTTPBearer())):
    """Validate admin API key with security improvements"""
    admin_key = credentials.credentials

    # Input validation
    try:
        ensure_non_empty_string(admin_key, "admin API key")
        ensure_api_key_like(admin_key, field_name="admin API key", min_length=10)
    except ValueError:
        # Do not leak details; preserve current response contract
        raise HTTPException(status_code=401, detail=ERROR_INVALID_ADMIN_API_KEY) from None

    # Get expected key from environment
    expected_key = os.environ.get("ADMIN_API_KEY")

    # Ensure admin key is configured
    if not expected_key:
        raise HTTPException(status_code=401, detail=ERROR_INVALID_ADMIN_API_KEY)

    # Use constant-time comparison to prevent timing attacks
    if not secrets.compare_digest(admin_key, expected_key):
        raise HTTPException(status_code=401, detail=ERROR_INVALID_ADMIN_API_KEY)

    return admin_key


def create_app() -> FastAPI:
    app = FastAPI(
        title="Gatewayz Universal Inference API",
        description="Gateway for AI model access powered by Gatewayz",
        version="2.0.3",  # Multi-sort strategy for 1204 HuggingFace models + auto :hf-inference suffix
        lifespan=lifespan,
        # /docs and /redoc are served by src.utils.api_docs with pinned, SRI-checked assets.
        docs_url=None,
        redoc_url=None,
    )

    # Create v1 router for OpenAI-compatible endpoints.
    # OpenAI SDK clients should use base_url="https://api.gatewayz.ai/v1" (the
    # SDK appends only "/chat/completions"). A bare base_url still works for
    # chat/completions/embeddings via OpenAIPathAliasMiddleware, and for /models
    # via the root mount below. The Anthropic SDK appends "/v1/messages" itself.
    v1_router = APIRouter(prefix="/v1")

    # Add CORS middleware
    # Note: When allow_credentials=True, allow_origins cannot be ["*"]
    # Must specify exact origins for security

    # Environment-aware CORS origins
    # Always include beta.gatewayz.ai for frontend access
    base_origins = [
        FRONTEND_BETA_URL,
        FRONTEND_STAGING_URL,
        TAURI_DESKTOP_URL,  # Tauri desktop app origin (http://tauri.localhost)
        TAURI_DESKTOP_PROTOCOL_URL,  # Tauri desktop app origin (tauri://localhost)
        "https://api.gatewayz.ai",  # Added for chat API access from frontend
        "https://docs.gatewayz.ai",  # Added for documentation site access
    ]

    if Config.IS_PRODUCTION:
        allowed_origins = [
            "https://gatewayz.ai",
            "https://www.gatewayz.ai",
        ] + base_origins
    elif Config.IS_STAGING:
        allowed_origins = [
            "http://localhost:3000",  # For testing against staging
            "http://localhost:3001",
        ] + base_origins
    else:  # development
        allowed_origins = [
            "http://localhost:3000",
            "http://localhost:3001",
            "http://127.0.0.1:3000",
            "http://127.0.0.1:3001",
        ] + base_origins

    # Explicitly allow modern tracing/debug headers to prevent CORS failures on mobile
    # Non-production only: extra exact origins (comma-separated), e.g. a Vercel
    # preview pointed at a demo backend. Production ignores it.
    if not Config.IS_PRODUCTION:
        allowed_origins += [
            o.strip().rstrip("/")
            for o in os.environ.get("CORS_EXTRA_ORIGINS", "").split(",")
            if o.strip()
        ]

    allowed_headers = [
        "Content-Type",
        "Authorization",
        "Accept",
        "Origin",
        "X-Requested-With",
        "X-Client-Version",
        "X-CSRF-Token",
        "X-Supabase-Key",
        "X-Supabase-Project",
        "sentry-trace",
        "baggage",
    ]

    logger.info(f"   Allowed Headers: {allowed_headers}")

    # ---------------------------------------------------------------------------
    # Middleware registration
    #
    # IMPORTANT: In FastAPI/Starlette, middleware added LAST is executed FIRST
    # (it becomes the outermost wrapper around the application).  To reason
    # about the stack in natural "request enters here first" order, register
    # middleware from innermost → outermost, i.e. innermost first, outermost
    # last.
    #
    # Desired execution order (outermost → innermost, i.e. first-to-last):
    #   [1] Security        — IP rate limiting, bot blocking; must run first
    #   [2] Timeout         — enforces 55 s hard deadline around everything below
    #   [3] Concurrency     — global admission gate (queue / shed load)
    #   [4] RequestID       — assigns X-Request-ID for correlation
    #   [6] AutoSentry      — captures unhandled errors before CORS/GZip strip them
    #   [7] CORS            — handles OPTIONS pre-flight and injects CORS headers
    #   [8] Observability   — records Prometheus metrics / latency after routing
    #   [9] GZip            — compresses response bodies (innermost, last to touch body)
    #  [10] StagingSecurity — staging-env access gate (no-op in production)
    #
    # (Step [5] TraceContext was removed with the OTel/Tempo teardown — see
    #  refactor(mvp) task 11. Numbering left as-is to minimize diff noise.)
    #
    # Registration order below is therefore [10] → [1] (innermost first).
    # ---------------------------------------------------------------------------

    # [10] StagingSecurity — gates access to the staging environment
    from src.middleware.staging_security import StagingSecurityMiddleware

    app.add_middleware(StagingSecurityMiddleware)
    logger.info("  🔒 [10] Staging security middleware enabled")

    # [9] GZip — compresses response bodies; skips streaming (SSE/ndjson)
    # GZip compression: threshold is 1 KB by default (configurable via GZIP_MINIMUM_SIZE env var).
    # Responses smaller than the threshold are sent uncompressed — gzip header overhead
    # (~20 bytes) and CPU cost make compression counterproductive for tiny payloads.
    # SelectiveGZipMiddleware skips compression entirely for streaming responses
    # (SSE / ndjson) to avoid buffering issues that would break chunk delivery.
    app.add_middleware(SelectiveGZipMiddleware, minimum_size=Config.GZIP_MINIMUM_SIZE)
    logger.info(
        f"  🗜  [9] Selective GZip compression middleware enabled "
        f"(threshold: {Config.GZIP_MINIMUM_SIZE} bytes, skips SSE/streaming)"
    )

    # [8] Observability — records Prometheus metrics and request latency
    from src.middleware.observability_middleware import ObservabilityMiddleware

    app.add_middleware(ObservabilityMiddleware)
    logger.info("  📊 [8] Observability middleware enabled (automatic metrics tracking)")

    # [7] CORS — handles OPTIONS pre-flight and injects Access-Control-* headers
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=allowed_headers,
    )
    logger.info("  🌐 [7] CORS middleware enabled")

    # [6] AutoSentry — captures unhandled exceptions for Sentry before they are
    #     swallowed or transformed by CORS / GZip layers above
    if Config.SENTRY_ENABLED and Config.SENTRY_DSN:
        from src.middleware.auto_sentry_middleware import AutoSentryMiddleware

        app.add_middleware(AutoSentryMiddleware)
        logger.info(
            "  🎯 [6] Auto-Sentry middleware enabled (automatic error capture for all routes)"
        )

    # [4b] JobLease — frees a job key's in-flight slot when its response finishes
    from src.middleware.job_lease_middleware import JobLeaseMiddleware

    app.add_middleware(JobLeaseMiddleware)

    # [4] RequestID — assigns a unique X-Request-ID to every request
    from src.middleware.request_id_middleware import RequestIDMiddleware

    app.add_middleware(RequestIDMiddleware)
    logger.info("  🆔 [4] Request ID middleware enabled (unique ID for all requests)")

    # [3] Concurrency — global admission gate; queues or sheds excess requests
    from src.middleware.concurrency_middleware import ConcurrencyMiddleware

    app.add_middleware(
        ConcurrencyMiddleware,
        limit=Config.CONCURRENCY_LIMIT,
        queue_size=Config.CONCURRENCY_QUEUE_SIZE,
        queue_timeout=Config.CONCURRENCY_QUEUE_TIMEOUT,
    )
    logger.info(
        f"  🚦 [3] Concurrency middleware enabled "
        f"(limit={Config.CONCURRENCY_LIMIT}, queue={Config.CONCURRENCY_QUEUE_SIZE})"
    )

    # [2] Timeout — enforces a 55 s hard deadline; wraps concurrency + inner layers
    from src.middleware.request_timeout_middleware import RequestTimeoutMiddleware

    app.add_middleware(RequestTimeoutMiddleware, timeout_seconds=55.0)
    logger.info("  ⏱️  [2] Request timeout middleware enabled (55s timeout to prevent 504 errors)")

    # [1] Security — outermost layer; IP rate limiting and bot blocking run first
    from src.config.redis_config import get_redis_client

    try:
        redis_client = get_redis_client()
        if redis_client:
            app.add_middleware(SecurityMiddleware, redis_client=redis_client)
            logger.info("  🛡️  [1] Security middleware enabled (IP tiering & fingerprinting)")
        else:
            app.add_middleware(SecurityMiddleware)
            logger.warning(
                "  🛡️  [1] Security middleware enabled with LOCAL fallback (Redis not available)"
            )
    except Exception as e:
        # Fallback to in-memory limiting if redis is unavailable
        app.add_middleware(SecurityMiddleware)
        logger.warning(
            f"  🛡️  [1] Security middleware enabled with LOCAL fallback (Redis error: {e})"
        )

    # Outermost: per-step timing for inference routes (Server-Timing header and a
    # WARNING line for slow requests). Pure ASGI, so streaming is untouched.
    from src.utils.request_timing import RequestTimingMiddleware

    app.add_middleware(RequestTimingMiddleware)

    # [0] Path alias — rewrites root /chat/completions, /completions and
    #     /embeddings to their /v1 form before any other layer runs, so every
    #     middleware above sees the canonical path.
    from src.middleware.openai_path_alias_middleware import OpenAIPathAliasMiddleware

    app.add_middleware(OpenAIPathAliasMiddleware)
    logger.info("  🔀 [0] OpenAI root-path alias middleware enabled")

    # [-1] Security headers — outermost, so every response gets HSTS, nosniff,
    #      X-Frame-Options and frame-ancestors, including responses produced by
    #      the layers above (rate-limit 429s, CORS pre-flight, timeouts). Pure
    #      ASGI and headers-only, so streaming bodies are untouched.
    from src.middleware.security_headers_middleware import SecurityHeadersMiddleware

    app.add_middleware(SecurityHeadersMiddleware)
    logger.info("  🔐 [-1] Security headers middleware enabled (HSTS, nosniff, XFO)")

    # Security
    HTTPBearer()

    # ==================== Prometheus Metrics ====================
    logger.info("Setting up Prometheus metrics...")

    # Import metrics module to initialize all metrics
    from fastapi.responses import Response

    # Add Prometheus metrics endpoint
    from prometheus_client import generate_latest

    from src.services import prometheus_metrics  # noqa: F401

    def _require_metrics_auth(request: Request) -> None:
        """
        Gate the metrics surfaces behind a bearer token.

        /metrics served ~18k lines to anyone: exact request volume per route,
        credits_used_total per model and provider, error counts, and the paths
        scanners probe. No credentials or personal data, but it is the business's
        traffic and spend, published.

        Accepts METRICS_TOKEN or ADMIN_API_KEY, so an existing scraper keeps one
        token of its own and admin tooling needs no second secret. With neither
        configured this fails closed in production (404, the same answer an
        unrouted path gets — an authentication challenge would confirm the
        endpoint exists) and stays open outside it, where `curl localhost:8000/
        metrics` during development is the point.
        """
        expected = [t for t in (Config.METRICS_TOKEN, os.environ.get("ADMIN_API_KEY")) if t]
        if not expected:
            if Config.IS_PRODUCTION:
                raise HTTPException(status_code=404, detail="Not Found")
            return

        header = request.headers.get("authorization", "")
        scheme, _, presented = header.partition(" ")
        if scheme.lower() != "bearer" or not presented:
            raise HTTPException(status_code=401, detail="Unauthorized")
        # compare_digest against every configured token: constant-time, and no
        # early return that would leak which token matched.
        if not any(secrets.compare_digest(presented, token) for token in expected):
            raise HTTPException(status_code=401, detail="Unauthorized")

    @app.get("/metrics", tags=["monitoring"], include_in_schema=False)
    async def metrics(request: Request):
        """
        Prometheus metrics endpoint for monitoring.

        Supports both Prometheus text format and OpenMetrics format.
        OpenMetrics format is required for serving exemplars (trace_id links
        that let you click from a metric datapoint to the trace in Tempo).
        Prometheus requests OpenMetrics when --enable-feature=exemplar-storage is set.

        Requires a METRICS_TOKEN / ADMIN_API_KEY bearer token — see
        _require_metrics_auth. A scraper sends it as a normal Authorization header.
        """
        _require_metrics_auth(request)
        # Refresh Redis INFO gauges on each scrape (run in threadpool to avoid blocking).
        # Hard cap at 5 s so a slow Upstash round-trip never causes the Prometheus scrape
        # to time out (scrape_timeout=10s in prometheus.yml → up{job="gatewayz_production"}=0).

        try:
            await asyncio.wait_for(
                asyncio.to_thread(prometheus_metrics.collect_redis_info),
                timeout=5.0,
            )
        except TimeoutError:
            pass  # Serve stale Redis gauges rather than miss the scrape window

        # Content negotiation: serve OpenMetrics when requested (carries exemplars),
        # fall back to Prometheus text format for backward compatibility
        accept = request.headers.get("accept", "")
        if "application/openmetrics-text" in accept:
            from prometheus_client.openmetrics.exposition import (
                CONTENT_TYPE_LATEST as OPENMETRICS_CT,
            )
            from prometheus_client.openmetrics.exposition import (
                generate_latest as generate_openmetrics,
            )

            return Response(generate_openmetrics(REGISTRY), media_type=OPENMETRICS_CT)

        return Response(generate_latest(REGISTRY), media_type="text/plain; charset=utf-8")

    logger.info("  [OK] Prometheus metrics endpoint at /metrics")

    # Add structured metrics endpoint (parses Prometheus metrics)
    @app.get("/api/metrics/parsed", tags=["monitoring"], include_in_schema=False)
    async def get_parsed_metrics(request: Request):
        """
        Get parsed Prometheus metrics in structured JSON format.

        Returns metrics in the following structure:
        {
            "latency": {
                "/endpoint": {
                    "avg": 0.123,
                    "p50": 0.1,
                    "p95": 0.25,
                    "p99": 0.5
                }
            },
            "requests": {
                "/endpoint": {
                    "GET": 123,
                    "POST": 10
                }
            },
            "errors": {
                "/endpoint": {
                    "GET": 2,
                    "POST": 0
                }
            }
        }

        This endpoint reads from the /metrics endpoint and extracts:
        - Latency metrics (p50, p95, p99, average) from http_request_latency_seconds_*
        - Request counts by endpoint/method from http_requests_total
        - Error counts by endpoint/method from http_request_errors_total
        """
        _require_metrics_auth(request)

        from src.services.metrics_parser import get_metrics_parser

        # Read the registry directly rather than fetching our own /metrics over
        # localhost: that round trip now needs a bearer token (so the app would
        # have to authenticate to itself), and it depended on the server actually
        # listening on port 8000 — not true under a different port or in tests.
        parser = get_metrics_parser()
        return parser.parse_metrics(generate_latest(REGISTRY).decode("utf-8"))

    logger.info("  [OK] Parsed metrics endpoint at /api/metrics/parsed")

    # ==================== Sentry Debug Endpoint ====================
    # Never registered in production: it raises on demand and floods Sentry.
    # The handler re-checks at request time and answers 404 there as well.
    if Config.SENTRY_ENABLED and Config.SENTRY_DSN and not Config.IS_PRODUCTION:

        @app.get("/sentry-debug", tags=["monitoring"], include_in_schema=False)
        async def trigger_sentry_error(raise_exception: bool = False):
            """
            Test endpoint to verify Sentry error tracking is working.
            When raise_exception is False (default) it will capture the error with Sentry but return HTTP 200.
            Pass raise_exception=true to surface the exception for full end-to-end testing.
            """
            if Config.IS_PRODUCTION:
                raise HTTPException(status_code=404, detail="Not Found")

            import sentry_sdk

            # Send test logs to Sentry
            sentry_sdk.logger.info("Testing Sentry logging integration")
            sentry_sdk.logger.warning("This is a test warning message")
            sentry_sdk.logger.error("This is a test error message")

            def _trigger_zero_division() -> None:
                # Helper to ensure we get a real stack trace for Sentry
                _ = 1 / 0

            if raise_exception:
                # Preserve legacy behaviour for explicit testing
                _trigger_zero_division()

            try:
                _trigger_zero_division()
            except ZeroDivisionError as exc:
                sentry_sdk.capture_exception(exc)
                event_id = sentry_sdk.last_event_id()
                return {
                    "status": "Sentry exception captured",
                    "event_id": event_id,
                    "raised_exception": False,
                }

        logger.info("  [OK] Sentry debug endpoint at /sentry-debug")

    # ==================== Load All Routes ====================
    logger.info("Loading application routes...")

    # Write to file for debugging in CI (development/CI only)
    if not Config.IS_PRODUCTION:
        try:
            with open(
                "/tmp/route_loading_debug.txt", "w"
            ) as f:  # nosec B108 - CI debug file, gated behind IS_PRODUCTION
                f.write("Starting route loading...\n")
                f.flush()
        except Exception as e:
            logger.debug("CI debug file write skipped: %s", e)

    # Define v1 routes (OpenAI-compatible API endpoints)
    # These routes are mounted under /v1 prefix via v1_router
    # Single canonical inference endpoint: POST /v1/chat/completions
    v1_routes_to_load = [
        ("chat", "Chat Completions"),
        # Anthropic Messages API compatibility — lets Claude Code point at the
        # gateway via ANTHROPIC_BASE_URL with no translation proxy.
        ("messages", "Anthropic Messages API"),
        # Legacy text-completions shim for tools that have not migrated.
        ("completions", "Legacy Completions"),
        # Embeddings proxy — Continue and other agents need one for codebase
        # indexing; without it the "one key" promise breaks for those features.
        ("embeddings", "Embeddings"),
        ("audio", "Audio Transcription"),  # Whisper audio transcription endpoints
        ("tools", "Server-Side Tools"),  # TTS, calculator, code executor, etc.
        ("catalog", "Model Catalog"),
        ("model_health", "Model Health Tracking"),  # Model health monitoring and metrics
        ("status_page", "Public Status Page"),  # Public status page (no auth required)
        # Inference escrow: job-scoped keys + sealed usage records (GenLayer cohort).
        ("jobs", "Inference Jobs"),
        # Content-addressed rate sheets that job usage lines are charged against.
        ("price_sheets", "Price Sheets"),
        # Opt-in, encrypted, 72 h dispute content vault for job usage lines.
        ("dispute_content", "Dispute Content Vault"),
        # Customer cost disputes on job usage lines, judged by CostDispute on GenLayer.
        ("job_disputes", "Job Cost Disputes"),
        ("verify", "Gatewayz Verify (GenLayer)"),
        ("webhooks", "Outbound Webhooks"),
        # Stablecoin top-up (USDC/USDT): GET /v1/credits/crypto/config, POST
        # /v1/credits/crypto/claim, GET /v1/credits/crypto/claims. Behind
        # CRYPTO_TOPUP_ENABLED (src/services/billing/crypto_topup.py).
        ("crypto_topup", "Stablecoin Top-Up"),
        # Public contact / lead form for gatewayz.ai: POST /v1/contact. Replaces
        # the beta-landing send-contact-email edge function (src/routes/contact.py).
        ("contact", "Public Contact Form"),
        # POST /v1/support/topup-request: a user asks the team to top up a provider
        # account that is out of credit (src/routes/support.py).
        ("support", "Support Requests"),
    ]

    # Define non-v1 routes (loaded directly on app without prefix)
    non_v1_routes_to_load = [
        ("api_models", "API Models Detail"),  # /api/models/detail endpoint for frontend
        ("health", "Health Check"),
        ("availability", "Model Availability"),
        ("monitoring", "Monitoring API"),  # Real-time metrics, health, analytics API
        # Payer-cohort metrics for the weekly scorecard and investor sheet.
        # Kept separate from monitoring: that answers "is the gateway healthy",
        # this answers "is the business growing".
        ("payer_analytics", "Payer Analytics"),
        ("providers_management", "Providers Management"),  # Provider CRUD operations
        ("models_catalog_management", "Models Catalog Management"),  # Model CRUD operations
        ("model_sync", "Model Sync Service"),  # Dynamic model catalog synchronization
        ("system", "System & Health"),  # Cache management and health monitoring
        ("root", "Root/Home"),
        ("auth", "Authentication"),
        # One-time codes for www -> beta sign-in handoff (no credentials in URLs).
        ("session_transfer", "Session Transfer Codes"),
        ("users", "User Management"),
        ("api_keys", "API Key Management"),
        ("admin", "Admin Operations"),
        ("admin_wayz", "Admin WAYZ Ops"),
        ("admin_status", "Admin Status"),  # Unified status: jobs + integrations + secrets presence
        # Spend guard: provider spend reconciliation + unbacked-usage accounts.
        ("admin_spend_guard", "Admin Spend Guard"),
        ("admin_abuse_guard", "Admin Key Abuse Guard"),  # temporary key blocks
        ("admin_signup_guard", "Admin Sign-up Guard"),  # free-grant eligibility at sign-up
        # Provider accounts out of credit: list + clear after a top-up.
        ("admin_provider_outages", "Admin Provider Outages"),
        (
            "admin_staff",
            "Admin Staff Management",
        ),  # Phase A2 -- superadmin-gated staff CRUD + invites
        ("admin_audit", "Admin Audit Log"),  # Phase A3 -- GET /admin/audit
        # Superadmin user actions for the panel (edit, soft-delete, paid credits,
        # status, tier, plan, trial) plus the system rate-limit config and the
        # Hugging Face cache refresh.
        ("admin_user_actions", "Admin User Actions"),
        (
            "admin_coupons",
            "Admin Coupons Management",
        ),  # Backend for the panel's long-orphaned Coupons page
        # Exposes the pre-existing src/db/downtime_incidents.py data layer that
        # had no routes; the panel's Downtime page was 404ing against it.
        ("admin_downtime", "Admin Downtime Incidents"),
        ("live_model_test", "Live Model Test"),  # Admin live inference sweep
        # ("admin_pricing_analytics", "Admin Pricing Analytics"),  # REMOVED - Phase 2 deprecation
        ("api_key_monitoring", "API Key Tracking Monitoring"),  # API key tracking quality metrics
        ("credits", "Credits Management"),  # Credit operations (add, adjust, bulk-add, refund)
        ("audit", "Audit Logs"),
        ("plans", "Subscription Plans"),
        ("rate_limits", "Rate Limiting"),
        ("ip_whitelist", "IP Whitelist Management"),  # Admin IP whitelist management
        ("payments", "Stripe Payments"),
        ("billing_card", "Saved Card and Auto Top-Up"),  # behind CARD_AUTO_TOPUP_ENABLED
        ("chat_history", "Chat History"),
        ("share", "Chat Share Links"),  # Shareable chat links
        (
            "ranking",
            "Model Ranking",
        ),  # Re-enabled — frontend model dropdowns depend on /ranking/models
        ("activity", "Activity Tracking"),
        # referral removed - MVP non-goal (growth-mechanics cut). Coupons came
        # back: #2341 shipped the admin CRUD surface, and this is the user-facing
        # half that makes a coupon redeemable at all.
        ("coupons", "Coupon Redemption"),
        ("roles", "Role Management"),
        ("transaction_analytics", "Transaction Analytics"),
        # analytics (Statsig/PostHog events proxy) removed - MVP observability teardown
        # (task 11): its only job was forwarding to statsig_service/posthog_service,
        # both deleted, so the route had nothing left to do.
        # Pricing audit/sync routes removed - deprecated 2026-02 (Phase 3, Issue #1063)
        # trial_analytics / partner_trials removed - MVP non-goal (trials subsystem cut)
        # prometheus_data (Grafana stack telemetry endpoints) removed - MVP observability teardown
        ("provider_credits", "Provider Credit Monitoring"),  # Monitor provider account balances
        # code_router / general_router removed - MVP Task 13 (duplicate prompt-router engine cut)
        # user_memory removed - North Star gap-closure decision: CUT (frontend PR to follow)
        (
            "user_provider_keys",
            "BYOK Provider Keys",
        ),  # Bring-your-own-key management (pivot Phase 5)
        (
            "faucet",
            "WAYZ Testnet Faucet",
        ),  # Testnet WAYZ claim (gatewayz-backend#2245)
        (
            "wallet_auth",
            "Wallet Auth",
        ),  # SIWE wallet sign-in/sign-up + linking (gatewayz-backend#2249-#2252)
        (
            "wallet_auth_cardano",
            "Cardano Wallet Link",
        ),  # CIP-30 signData stake-address linking + POST /wallet/eligibility
        (
            "discount_credits",
            "Discount Credits",
        ),  # GET /discount-credits: the caller's discount credits balance
        (
            "gpu",
            "GPU Marketplace",
        ),  # Provider/node registry, node auth, heartbeats (gatewayz-backend#2262)
        (
            "gpu_public",
            "GPU Public Transparency",
        ),  # Public, no-auth GPU utilization feed (gatewayz-backend#2263 #2264)
        (
            "gpu_earnings",
            "GPU Earnings",
        ),  # Community GPU provider earnings/settlements (gatewayz-backend#2265-#2266)
        (
            "admin_emission",
            "Admin Emission Rewards",
        ),  # Chutes-style WAYZ emission rewards admin API (gatewayz-backend tokenomics)
    ]

    loaded_count = 0
    failed_count = 0

    def load_route(module_name: str, display_name: str, target_router):
        """Load a route module and attach it to the target router."""
        nonlocal loaded_count, failed_count
        try:
            # Import the route module
            logger.debug(f"  [LOADING] Importing src.routes.{module_name}...")
            module = __import__(f"src.routes.{module_name}", fromlist=["router"])

            if not hasattr(module, "router"):
                raise AttributeError(f"Module 'src.routes.{module_name}' has no 'router' attribute")

            router = module.router
            logger.debug(f"  [LOADING] Router found for {module_name}")

            # Include the router
            target_router.include_router(router)
            logger.debug(f"  [LOADING] Router included for {module_name}")

            # Log success
            success_msg = f"  [OK] {display_name} ({module_name})"
            logger.info(success_msg)
            loaded_count += 1

        except ImportError as e:
            error_msg = f"  [FAIL] {display_name} ({module_name}) - Import failed"
            logger.error(error_msg)
            logger.error(f"       Error: {str(e)}")
            logger.error(f"       Type: {type(e).__name__}")
            import traceback

            tb = traceback.format_exc()
            logger.error(f"       Traceback:\n{tb}")
            failed_count += 1

            # For critical routes, log more details
            if module_name in ["chat", "catalog", "health"]:
                logger.error(f"       [CRITICAL] Failed to load critical route: {module_name}")

        except AttributeError as e:
            error_msg = f"  [FAIL] {display_name} ({module_name}) - No router found"
            logger.error(error_msg)
            logger.error(f"       Error: {str(e)}")
            import traceback

            logger.error(f"       Traceback:\n{traceback.format_exc()}")
            failed_count += 1

        except Exception as e:
            error_msg = f"  [FAIL] {display_name} ({module_name}) - Unexpected error"
            logger.error(error_msg)
            logger.error(f"       Error: {str(e)}")
            logger.error(f"       Type: {type(e).__name__}")
            import traceback

            logger.error(f"       Traceback:\n{traceback.format_exc()}")
            failed_count += 1

    # Load v1 routes (mounted under /v1 prefix)
    logger.info("Loading v1 API routes (OpenAI-compatible)...")
    for module_name, display_name in v1_routes_to_load:
        load_route(module_name, display_name, v1_router)

    # Mount v1 router on app
    app.include_router(v1_router)
    logger.info("  [OK] v1 router mounted at /v1")

    # Add /models route at root for backwards compatibility
    # Only mount the specific /models endpoint, not the entire catalog router
    try:
        from src.routes.catalog import get_all_models

        app.get("/models", tags=["models"])(get_all_models)
        logger.info("  [OK] /models route added at root (backwards compatibility)")
    except ImportError as e:
        logger.warning(f"  [WARN] Could not add /models route for backwards compatibility: {e}")

    # Load non-v1 routes (mounted directly on app)
    logger.info("Loading non-v1 routes...")
    for module_name, display_name in non_v1_routes_to_load:
        load_route(module_name, display_name, app)

    # Log summary
    logger.info("\nRoute Loading Summary:")
    logger.info(f"   [OK] Loaded: {loaded_count}")
    if failed_count > 0:
        logger.warning(f"   [FAIL] Failed: {failed_count}")
    logger.info(f"   Total: {loaded_count + failed_count}")

    # ==================== Sentry Tunnel Router ====================
    # Load Sentry tunnel router separately (at root /monitoring path)
    try:
        from src.routes.monitoring import sentry_tunnel_router

        app.include_router(sentry_tunnel_router)
        logger.info("  [OK] Sentry Tunnel (POST /monitoring)")
    except ImportError as e:
        logger.warning(f"  [SKIP] Sentry tunnel router not loaded: {e}")

    # ==================== Circuit Breaker Status Router ====================
    # Load circuit breaker monitoring and management endpoints
    try:
        from src.routes.circuit_breaker_status import router as circuit_breaker_router

        app.include_router(circuit_breaker_router)
        logger.info("  [OK] Circuit Breaker Status API (/circuit-breakers/*)")
    except ImportError as e:
        logger.warning(f"  [SKIP] Circuit breaker status router not loaded: {e}")

    # ==================== Public API Reference ====================
    # /docs and /openapi.json stay public for API users; admin and internal
    # operations routes are left out of the published schema (they keep their
    # own auth checks either way).
    from src.utils.public_openapi import install_public_openapi

    install_public_openapi(app)

    from src.utils.api_docs import install_api_docs

    install_api_docs(app)

    # ==================== Exception Handlers ====================

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        """
        Handle HTTPException with detailed error responses.

        Converts basic HTTPExceptions to detailed error responses with
        suggestions, context, and documentation links.
        """
        from src.utils.error_handlers import detailed_http_exception_handler

        return await detailed_http_exception_handler(request, exc)

    # Request validation (422) and framework errors (unknown route 404, 405)
    # use the same {"error": {...}} envelope as every other error.
    from fastapi.exceptions import RequestValidationError
    from starlette.exceptions import HTTPException as StarletteHTTPException

    from src.utils.error_handlers import (
        framework_http_exception_handler,
        request_validation_exception_handler,
    )

    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    app.add_exception_handler(StarletteHTTPException, framework_http_exception_handler)

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        """
        Handle unexpected exceptions with detailed error responses.

        Sentry capture for unhandled exceptions is handled by AutoSentryMiddleware
        (the single error-capture mechanism). This handler is just responsible for
        returning a detailed internal error response to the client.
        """
        logger.error(f"Unhandled exception: {exc}", exc_info=True)

        # Get request ID from request state
        request_id = getattr(request.state, "request_id", None)

        # Return detailed internal error response
        from src.utils.errors import DetailedErrorFactory

        error_response = DetailedErrorFactory.internal_error(
            operation="request_processing",
            error=exc,
            request_id=request_id,
        )

        return JSONResponse(
            status_code=500,
            content=error_response.dict(exclude_none=True),
            headers={"X-Request-ID": request_id} if request_id else None,
        )

    # Startup and shutdown lifecycle is managed by src/services/startup.py:lifespan,
    # which is registered via FastAPI(lifespan=lifespan) above.

    return app


# Export a default app instance for environments that import `app`
app = create_app()

# Vercel/CLI entry point
if __name__ == "__main__":
    import uvicorn

    logger.info(" Starting Gatewayz API server...")
    uvicorn.run("src.main:app", host="0.0.0.0", port=8000, reload=True)
