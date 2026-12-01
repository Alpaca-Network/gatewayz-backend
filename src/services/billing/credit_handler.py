"""
Unified Credit Handling Service

This module provides centralized credit deduction and trial tracking logic
used by all chat completion endpoints (OpenAI, Anthropic, AI SDK).

Consolidating credit handling in one place ensures consistent billing behavior
across all API endpoints and makes auditing easier.

Key features:
- Retry logic for transient failures (database, network)
- Comprehensive Sentry alerts for billing failures
- Prometheus metrics for monitoring credit deduction reliability
- Background task wrapper for streaming requests with guaranteed delivery
"""

import asyncio
import logging
import time
import uuid
from typing import Any

logger = logging.getLogger(__name__)

# Refunds are recorded in credit_transactions under a request_id derived from
# the original request's id (uuid5 in this namespace), so the unique index on
# credit_transactions.request_id lets each request be refunded at most once.
_REFUND_KEY_NAMESPACE = uuid.UUID("5d0f3c8e-6a39-4b8e-9d0a-2f7c1e4b6a90")


def refund_key_for(original_request_id: str) -> str:
    """The credit_transactions.request_id a refund of this request is
    recorded under: the same for every refund of one request, and never the
    id of the original charge."""
    return str(uuid.uuid5(_REFUND_KEY_NAMESPACE, f"refund:{original_request_id}"))


# Retry configuration for credit deduction
CREDIT_DEDUCTION_MAX_RETRIES = 3
CREDIT_DEDUCTION_RETRY_DELAYS = [0.5, 1.0, 2.0]  # Exponential backoff in seconds


def _record_credit_metrics(
    status: str,
    cost: float,
    endpoint: str,
    is_streaming: bool,
    latency_seconds: float | None = None,
    attempt_number: int | None = None,
) -> None:
    """Record Prometheus metrics for credit deduction operations."""
    try:
        from src.services.prometheus_metrics import (
            credit_deduction_amount_usd,
            credit_deduction_latency,
            credit_deduction_retry_count,
            credit_deduction_total,
        )

        streaming_str = "true" if is_streaming else "false"

        # Record deduction attempt
        credit_deduction_total.labels(
            status=status,
            endpoint=endpoint,
            is_streaming=streaming_str,
        ).inc()

        # Record amount
        if cost > 0:
            credit_deduction_amount_usd.labels(
                status=status,
                endpoint=endpoint,
            ).inc(cost)

        # Record latency
        if latency_seconds is not None:
            credit_deduction_latency.labels(
                endpoint=endpoint,
                is_streaming=streaming_str,
            ).observe(latency_seconds)

        # Record retry attempt
        if attempt_number is not None and attempt_number > 1:
            credit_deduction_retry_count.labels(
                attempt_number=str(attempt_number),
                endpoint=endpoint,
            ).inc()

    except Exception as e:
        logger.debug(f"Failed to record credit metrics: {e}")


def _record_missed_deduction(cost: float, reason: str) -> None:
    """Record metrics for missed credit deductions."""
    try:
        from src.services.prometheus_metrics import missed_credit_deductions_usd

        if cost > 0:
            missed_credit_deductions_usd.labels(reason=reason).inc(cost)
    except Exception as e:
        logger.debug(f"Failed to record missed deduction metric: {e}")


def _record_refund_metrics(reason: str, amount: float) -> None:
    """Record Prometheus metrics for credit refund operations."""
    try:
        from src.services.prometheus_metrics import (
            credit_refunds_amount_usd,
            credit_refunds_total,
        )

        credit_refunds_total.labels(reason=reason).inc()
        if amount > 0:
            credit_refunds_amount_usd.labels(reason=reason).inc(amount)
    except Exception as e:
        logger.debug(f"Failed to record refund metrics: {e}")


# Refund error types that qualify for automatic refund (conservative list)
# Only clear provider-side failures qualify; user errors (4xx) do not.
REFUNDABLE_ERROR_TYPES = frozenset(
    {
        "provider_error",  # 502, 503, upstream errors
        "timeout_error",  # Request timed out
        "empty_stream",  # Provider returned empty stream
    }
)


def _record_background_task_failure(failure_type: str, endpoint: str) -> None:
    """Record metrics for streaming background task failures."""
    try:
        from src.services.prometheus_metrics import streaming_background_task_failures

        streaming_background_task_failures.labels(
            failure_type=failure_type,
            endpoint=endpoint,
        ).inc()
    except Exception as e:
        logger.debug(f"Failed to record background task failure metric: {e}")


def _send_critical_billing_alert(
    error: Exception,
    user_id: int | None,
    cost: float,
    model: str,
    endpoint: str,
    attempt_number: int,
    is_streaming: bool,
    additional_context: dict[str, Any] | None = None,
) -> None:
    """
    Send critical Sentry alert for billing failures.

    This function is called when credit deduction fails after all retries,
    which could result in lost revenue.
    """
    try:
        import sentry_sdk

        from src.utils.sentry_context import capture_payment_error

        context = {
            "model": model,
            "cost_usd": cost,
            "endpoint": endpoint,
            "attempt_number": attempt_number,
            "max_retries": CREDIT_DEDUCTION_MAX_RETRIES,
            "is_streaming": is_streaming,
            "error_type": type(error).__name__,
            "error_message": str(error)[:500],
        }
        if additional_context:
            context.update(additional_context)

        # Add breadcrumb for context before capturing the error
        sentry_sdk.add_breadcrumb(
            category="billing",
            message=f"Credit deduction failed for user {user_id}",
            level="error",
            data={
                "model": model,
                "cost_usd": cost,
                "endpoint": endpoint,
                "user_id": user_id,
                "attempt_number": attempt_number,
                "is_streaming": is_streaming,
            },
        )

        # Capture with payment error context (includes alerting for significant costs)
        capture_payment_error(
            error,
            operation="credit_deduction_failed",
            user_id=str(user_id) if user_id else None,
            amount=cost,
            details=context,
        )

    except Exception as e:
        logger.error(f"Failed to send Sentry alert for billing failure: {e}")


async def handle_credits_and_usage(
    api_key: str,
    user: dict,
    model: str,
    trial: dict,
    total_tokens: int,
    prompt_tokens: int,
    completion_tokens: int,
    elapsed_ms: int,
    endpoint: str = "/v1/chat/completions",
    is_streaming: bool = False,
    request_id: str | None = None,
    already_charged: bool = False,
) -> float:
    """
    Centralized credit/trial handling logic for all chat endpoints.

    This function handles:
    1. Cost calculation based on model pricing
    2. Trial override detection (prevents stale trial flags from causing free usage)
    3. Trial usage tracking
    4. Credit deduction for paid users (with retry logic)
    5. Usage recording for analytics
    6. Rate limit usage updates

    Args:
        api_key: User's API key
        user: User data dict containing id, tier, subscription info
        model: Model ID used for the request
        trial: Trial status dict with is_trial, is_expired flags
        total_tokens: Total tokens used (prompt + completion)
        prompt_tokens: Number of input tokens
        completion_tokens: Number of output tokens
        elapsed_ms: Request processing time in milliseconds
        endpoint: API endpoint for logging (default: /v1/chat/completions)
        is_streaming: Whether this is a streaming request (affects retry behavior)
        request_id: Optional UUID idempotency key to prevent duplicate deductions on retries
        already_charged: When True, the caller (the unified ChatInferenceHandler)
            has ALREADY deducted credits and recorded usage for this request, so
            this function skips the paid-user deduction + usage record to avoid a
            double charge. It still performs the route-owned bookkeeping the
            handler does not do (rate-limit usage update, shadow-ledger write).

    Returns:
        float: Calculated cost in USD

    Raises:
        ValueError: If credit deduction fails due to insufficient credits
        Exception: On other billing errors (re-raised after logging)
    """
    # Import dependencies here to avoid circular imports
    from src.db.rate_limits import update_rate_limit_usage
    from src.db.users import deduct_credits, log_api_usage_transaction, record_usage
    from src.services.pricing import calculate_cost_async
    from src.utils.sentry_context import capture_payment_error

    start_time = time.monotonic()

    # Helper to run sync functions in thread pool
    async def _to_thread(func, *args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)

    # Calculate cost using async pricing lookup (supports live API fetch)
    cost = await calculate_cost_async(model, prompt_tokens, completion_tokens)
    is_trial = trial.get("is_trial", False)

    # Defense-in-depth: Override is_trial flag if user has any subscription indicators
    # This protects against webhook delays or failures that leave is_trial=TRUE
    # DEFENSIVE APPROACH: Assume trial is stale if ANY subscription indicator is present
    if is_trial and user:
        # Check for multiple subscription indicators (defensive approach)
        has_stripe_subscription_id = user.get("stripe_subscription_id") is not None
        has_stripe_customer_id = user.get("stripe_customer_id") is not None
        has_paid_tier = user.get("tier") in ("pro", "max", "admin")
        has_subscription_allowance = (user.get("subscription_allowance") or 0) > 0
        has_active_status = user.get("subscription_status") == "active"  # noqa: F841

        # Count how many indicators suggest the user is NOT on trial
        subscription_indicators = [
            has_stripe_subscription_id,
            has_stripe_customer_id,
            has_paid_tier,
            has_subscription_allowance,
        ]
        indicator_count = sum(subscription_indicators)

        # If ANY subscription indicator is present, assume trial flag is stale
        # This is defensive to prevent paid users from getting free service
        has_subscription_indicators = indicator_count > 0

        if has_subscription_indicators:
            logger.warning(
                "BILLING_OVERRIDE: User %s has is_trial=TRUE but shows subscription indicators (%d/4). "
                "Forcing paid path to prevent free service for paid subscribers. "
                "Details: tier=%s, sub_status=%s, stripe_sub_id=%s, stripe_customer_id=%s, "
                "allowance=$%.2f, endpoint=%s",
                user.get("id"),
                indicator_count,
                user.get("tier"),
                user.get("subscription_status"),
                user.get("stripe_subscription_id"),
                user.get("stripe_customer_id"),
                user.get("subscription_allowance", 0),
                endpoint,
            )
            is_trial = False  # Override to paid path

            # Send Sentry alert for high indicator count (likely webhook failure)
            if indicator_count >= 3:
                try:
                    import sentry_sdk

                    sentry_sdk.capture_message(
                        f"Trial flag override for user {user.get('id')} with {indicator_count}/4 subscription indicators",
                        level="warning",
                        extras={
                            "user_id": user.get("id"),
                            "tier": user.get("tier"),
                            "subscription_status": user.get("subscription_status"),
                            "has_stripe_subscription_id": has_stripe_subscription_id,
                            "has_stripe_customer_id": has_stripe_customer_id,
                            "has_paid_tier": has_paid_tier,
                            "has_subscription_allowance": has_subscription_allowance,
                            "endpoint": endpoint,
                        },
                    )
                except Exception:
                    pass

    # Log transaction and deduct credits
    if is_trial:
        try:
            await _to_thread(
                log_api_usage_transaction,
                api_key,
                0.0,
                f"API usage - {model} (Trial)",
                {
                    "model": model,
                    "total_tokens": total_tokens,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cost_usd": 0.0,
                    "is_trial": True,
                    "endpoint": endpoint,
                    "request_id": request_id,
                },
                True,
            )
            # Record successful trial transaction
            latency = time.monotonic() - start_time
            _record_credit_metrics("success", 0.0, endpoint, is_streaming, latency)
        except Exception as e:
            logger.error(f"Failed to log trial API usage transaction: {e}", exc_info=True)
            capture_payment_error(
                e,
                operation="trial_usage_logging",
                user_id=user.get("id"),
                details={
                    "model": model,
                    "tokens": total_tokens,
                    "is_trial": True,
                    "endpoint": endpoint,
                },
            )
    elif already_charged:
        # The unified handler already deducted credits and recorded usage for this
        # request (authenticated non-streaming path). Skip the duplicate deduction
        # and usage record here — doing them again double-charges the user — but
        # still run the route-owned bookkeeping below (rate-limit + shadow ledger).
        latency = time.monotonic() - start_time
        _record_credit_metrics("success", cost, endpoint, is_streaming, latency)

        try:
            await _to_thread(update_rate_limit_usage, api_key, total_tokens)
        except Exception as e:
            logger.warning(
                f"Failed to update rate limit usage (already-charged path) for user {user.get('id')}: {e}"
            )

        try:
            from src.config import Config

            if (
                Config.CREDIT_LEDGER_SHADOW_ENABLED
                and user
                and float(cost or 0) >= 0.000001
                and user.get("tier") != "admin"
            ):
                from src.services.billing.credit_ledger_store import record_shadow_settlement

                await record_shadow_settlement(
                    ref=request_id,
                    user_id=user.get("id"),
                    cost=cost,
                    allowance=user.get("subscription_allowance") or 0,
                    purchased=user.get("purchased_credits") or 0,
                )
        except Exception as e:
            logger.warning("credit_ledger shadow dual-write failed (non-fatal): %s", e)

    else:
        # Paid user - deduct credits with retry logic
        last_error = None
        deduction_successful = False

        if cost <= 0 and request_id:
            # Nothing to charge (deduct_credits returns at once for 0), so
            # this request's discount hold, if any, is never settled: free it.
            from src.services.billing.credit_holds import release_hold_async
            from src.services.discount_credits.billing import release_for_request_async

            await release_for_request_async((user or {}).get("id"), request_id)
            # Likewise its credit hold (no DB call while CREDIT_HOLDS_ENABLED is off).
            await release_hold_async((user or {}).get("id"), request_id)

        # Every attempt passes the SAME request_id: deduct_credits skips a
        # request already charged, and the discount draw is idempotent on it,
        # so a retry after a transient failure gets the first attempt's draw
        # back and charges the same (cost - discount) once.
        for attempt in range(1, CREDIT_DEDUCTION_MAX_RETRIES + 1):
            try:
                await _to_thread(
                    deduct_credits,
                    api_key,
                    cost,
                    f"API usage - {model}",
                    {
                        "model": model,
                        "total_tokens": total_tokens,
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "cost_usd": cost,
                        "endpoint": endpoint,
                        "is_streaming": is_streaming,
                        "attempt_number": attempt,
                        "request_id": request_id,
                    },
                    request_id,
                    # Charged after the response was produced: never left
                    # unbilled for a short balance (see deduct_credits).
                    allow_debt=True,
                )

                # CRITICAL: Once deduct_credits succeeds, mark as successful immediately
                # to prevent duplicate deductions if subsequent operations fail.
                # The deduction is the critical billing operation - usage logging and
                # rate limit updates are secondary and should not trigger a retry.
                deduction_successful = True

                # Record success metrics
                latency = time.monotonic() - start_time
                status = "success" if attempt == 1 else "retried"
                _record_credit_metrics(status, cost, endpoint, is_streaming, latency, attempt)

                if attempt > 1:
                    logger.info(
                        f"Credit deduction succeeded on attempt {attempt} for user {user.get('id')}, "
                        f"cost=${cost:.6f}, model={model}"
                    )
                break

            except ValueError as e:
                # Insufficient credits or validation error - don't retry, raise immediately
                latency = time.monotonic() - start_time
                _record_credit_metrics("failed", cost, endpoint, is_streaming, latency, attempt)
                logger.error(f"Credit deduction validation error: {e}")
                capture_payment_error(
                    e,
                    operation="credit_deduction",
                    user_id=user.get("id"),
                    amount=cost,
                    details={
                        "model": model,
                        "tokens": total_tokens,
                        "cost_usd": cost,
                        "api_key": api_key[:10] + "..." if api_key else None,
                        "endpoint": endpoint,
                        "error_type": "validation",
                    },
                )
                raise

            except Exception as e:
                last_error = e
                logger.warning(
                    f"Credit deduction attempt {attempt}/{CREDIT_DEDUCTION_MAX_RETRIES} failed: {e}"
                )

                # Record retry metric
                _record_credit_metrics("retried", cost, endpoint, is_streaming, None, attempt)

                if attempt < CREDIT_DEDUCTION_MAX_RETRIES:
                    # Wait before retry with exponential backoff
                    delay = CREDIT_DEDUCTION_RETRY_DELAYS[attempt - 1]
                    logger.info(f"Retrying credit deduction in {delay}s...")
                    await asyncio.sleep(delay)

        # If all retries failed, handle the failure
        if not deduction_successful:
            latency = time.monotonic() - start_time
            _record_credit_metrics(
                "failed", cost, endpoint, is_streaming, latency, CREDIT_DEDUCTION_MAX_RETRIES
            )
            _record_missed_deduction(cost, "retry_exhausted")

            # Send critical alert
            _send_critical_billing_alert(
                error=last_error or Exception("Unknown error"),
                user_id=user.get("id"),
                cost=cost,
                model=model,
                endpoint=endpoint,
                attempt_number=CREDIT_DEDUCTION_MAX_RETRIES,
                is_streaming=is_streaming,
                additional_context={
                    "api_key_prefix": api_key[:10] + "..." if api_key else None,
                    "total_tokens": total_tokens,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                },
            )

            logger.error(
                f"CRITICAL: Credit deduction failed after {CREDIT_DEDUCTION_MAX_RETRIES} attempts. "
                f"User {user.get('id')} owes ${cost:.6f} for {model}. Error: {last_error}"
            )

            # Re-raise to ensure billing errors are not silently ignored
            raise RuntimeError(
                f"Credit deduction failed after {CREDIT_DEDUCTION_MAX_RETRIES} attempts: {last_error}"
            ) from last_error

        # Secondary operations: record usage and update rate limits
        # These are done AFTER the retry loop to prevent duplicate deductions.
        # Failures here are logged but don't affect the billing outcome.
        try:
            await _to_thread(
                record_usage,
                user["id"],
                api_key,
                model,
                total_tokens,
                cost,
                elapsed_ms,
            )
        except Exception as e:
            logger.warning(
                f"Failed to record usage after successful deduction for user {user.get('id')}: {e}"
            )

        try:
            await _to_thread(update_rate_limit_usage, api_key, total_tokens)
        except Exception as e:
            logger.warning(
                f"Failed to update rate limit usage after successful deduction for user {user.get('id')}: {e}"
            )

        # Phase 3 (Gatewayz One §6.D) SHADOW dual-write: mirror this completed
        # deduction as a settled double-entry in the credit ledger so it can be
        # reconciled against the live system before any cutover. Flag-gated (off by
        # default). The store call never raises and runs its Supabase I/O off-thread;
        # on the non-streaming path it is awaited, so when enabled it adds the ledger
        # write to request latency (acceptable for the shadow phase — streaming
        # backgrounds it via the _with_fallback task).
        #
        # Skip exactly the cases deduct_credits itself bypasses (admin tier, and
        # sub-$0.000001 amounts) — otherwise the shadow would record revenue for money
        # that was never actually deducted, diverging from the live system.
        # TODO(cutover): derive the allowance/purchased split from the amount
        # deduct_credits actually spent (it re-reads fresh balances) instead of this
        # request's in-memory snapshot, which can be stale under concurrency. The
        # REVENUE total stays correct (= cost); only the debit split can drift.
        try:
            from src.config import Config

            if (
                Config.CREDIT_LEDGER_SHADOW_ENABLED
                and user
                and float(cost or 0) >= 0.000001
                and user.get("tier") != "admin"
            ):
                from src.services.billing.credit_ledger_store import record_shadow_settlement

                await record_shadow_settlement(
                    ref=request_id,
                    user_id=user.get("id"),
                    cost=cost,
                    allowance=user.get("subscription_allowance") or 0,
                    purchased=user.get("purchased_credits") or 0,
                )
        except Exception as e:
            logger.warning("credit_ledger shadow dual-write failed (non-fatal): %s", e)

    return cost


async def handle_credits_and_usage_with_fallback(
    api_key: str,
    user: dict,
    model: str,
    trial: dict,
    total_tokens: int,
    prompt_tokens: int,
    completion_tokens: int,
    elapsed_ms: int,
    endpoint: str = "/v1/chat/completions",
    is_streaming: bool = True,
    request_id: str | None = None,
) -> tuple[float, bool]:
    """
    Wrapper for streaming background tasks that handles failures gracefully.

    This function is specifically designed for streaming requests where:
    1. The response has already been sent to the client
    2. We MUST attempt credit deduction but cannot block/fail the request
    3. Failures must be tracked for manual reconciliation
    4. Additional retries beyond the standard retry mechanism to catch edge cases

    Args:
        (same as handle_credits_and_usage)

    Returns:
        tuple[float, bool]: (cost, success) - cost calculated, whether deduction succeeded
    """
    # ENHANCED: Add extra retry layer for streaming background tasks
    # Standard handle_credits_and_usage already retries 3 times, but we add
    # one more layer here since streaming failures mean complete revenue loss
    MAX_BACKGROUND_RETRIES = 2  # Try twice at this level
    last_exception = None

    for attempt in range(1, MAX_BACKGROUND_RETRIES + 1):
        try:
            cost = await handle_credits_and_usage(
                api_key=api_key,
                user=user,
                model=model,
                trial=trial,
                total_tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                elapsed_ms=elapsed_ms,
                endpoint=endpoint,
                is_streaming=is_streaming,
                request_id=request_id,
            )

            if attempt > 1:
                logger.info(
                    f"Streaming credit deduction succeeded on background retry {attempt}/{MAX_BACKGROUND_RETRIES} "
                    f"for user {user.get('id')}, cost=${cost:.6f}"
                )

            return cost, True

        except Exception as e:
            last_exception = e
            logger.warning(
                f"Streaming background credit deduction attempt {attempt}/{MAX_BACKGROUND_RETRIES} failed: {e}"
            )

            # Wait before retry (exponential backoff)
            if attempt < MAX_BACKGROUND_RETRIES:
                retry_delay = 1.0 * attempt  # 1s, 2s
                await asyncio.sleep(retry_delay)

    # All retries exhausted - handle failure
    e = last_exception

    # Calculate cost for tracking even if deduction failed
    try:
        from src.services.pricing import calculate_cost_async

        cost = await calculate_cost_async(model, prompt_tokens, completion_tokens)
    except Exception:
        # Fallback cost estimation
        cost = (prompt_tokens + completion_tokens) * 0.00002

    # Record the failure
    _record_background_task_failure("credit_deduction", endpoint)
    _record_missed_deduction(cost, "background_task_failure")

    # Log for manual reconciliation
    logger.error(
        f"BILLING_RECONCILIATION_NEEDED: Streaming credit deduction failed after {MAX_BACKGROUND_RETRIES} background retries. "
        f"User: {user.get('id')}, API Key: {api_key[:10]}..., "
        f"Model: {model}, Cost: ${cost:.6f}, "
        f"Tokens: {total_tokens} (prompt: {prompt_tokens}, completion: {completion_tokens}), "
        f"Endpoint: {endpoint}, Error: {e}"
    )

    # Send critical Sentry alert for streaming failures
    try:
        import sentry_sdk

        sentry_sdk.capture_message(
            f"CRITICAL: Streaming credit deduction failed completely for user {user.get('id')}",
            level="error",
            extras={
                "user_id": user.get("id"),
                "api_key_prefix": api_key[:10] + "..." if api_key else None,
                "model": model,
                "cost_usd": cost,
                "total_tokens": total_tokens,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "endpoint": endpoint,
                "error": str(e),
                "background_retries": MAX_BACKGROUND_RETRIES,
            },
        )
    except Exception:
        pass

    # Try to log to a reconciliation table for later processing
    try:
        await _log_failed_deduction_for_reconciliation(
            user_id=user.get("id"),
            api_key=api_key,
            model=model,
            cost=cost,
            total_tokens=total_tokens,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            endpoint=endpoint,
            error=str(e),
        )
    except Exception as log_error:
        logger.error(f"Failed to log deduction for reconciliation: {log_error}")

    return cost, False


async def _log_failed_deduction_for_reconciliation(
    user_id: int | None,
    api_key: str,
    model: str,
    cost: float,
    total_tokens: int,
    prompt_tokens: int,
    completion_tokens: int,
    endpoint: str,
    error: str,
) -> None:
    """
    Log failed credit deductions to database for later reconciliation.

    This creates an audit trail of missed deductions that can be processed
    manually or by a background job.
    """
    try:
        from src.config.supabase_config import get_supabase_client

        client = get_supabase_client()

        # Try to insert into a reconciliation table
        # If the table doesn't exist, this will fail silently
        await asyncio.to_thread(
            lambda: client.table("credit_deduction_failures")
            .insert(
                {
                    "user_id": user_id,
                    "api_key_prefix": api_key[:10] + "..." if api_key else None,
                    "model": model,
                    "cost_usd": cost,
                    "total_tokens": total_tokens,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "endpoint": endpoint,
                    "error_message": error[:1000],
                    "status": "pending",
                }
            )
            .execute()
        )
        logger.info(f"Logged failed deduction for reconciliation: user={user_id}, cost=${cost:.6f}")

    except Exception as e:
        # Log at warning level so failures to record reconciliation data are visible
        logger.warning(f"Could not log to reconciliation table: {e}")


async def refund_credits(
    user_id: int,
    api_key: str,
    amount: float,
    reason: str,
    original_request_id: str = None,
    metadata: dict = None,
) -> bool:
    """
    Refund credits to a user's purchased_credits balance after a provider failure.

    This function is used for automatic credit refunds when a provider call fails
    after credits have already been deducted. It is intentionally conservative:
    only clear provider-side failures (5xx, timeout, empty stream) should trigger
    a refund. User errors (4xx) should NOT be refunded.

    The refund is added to purchased_credits (not subscription_allowance) to
    avoid inflating subscription quotas.

    Idempotent per ``original_request_id``: the refund is recorded under
    :func:`refund_key_for` (unique in credit_transactions), and a refund
    already recorded under it is not paid again. The atomic path
    (atomic_add_credits) enforces this in one transaction. Remaining race:
    if that RPC is unavailable, the legacy fallback updates the balance
    before it writes the ledger row, so two concurrent refunds of the same
    request could both pay before the unique index rejects the second row.

    Discount credits: whether the request drew a discount is read from the
    discount ledger, not from config. If it did, the draw is put back on the
    discount credits balance and the paid refund is capped at what the
    request was actually charged in paid credits, so a refund never turns
    discount credits into paid credits.

    Args:
        user_id: The user's database ID.
        api_key: The user's API key (used for lookup if needed).
        amount: The credit amount to refund (must be positive).
        reason: Short reason code for the refund (e.g., "provider_error", "timeout").
        original_request_id: Correlation ID linking to the original failed request.
        metadata: Additional context about the refund (model, tokens, error details).

    Returns:
        True if the refund was applied successfully, False otherwise.
    """
    if amount <= 0:
        logger.warning(f"Skipping refund for non-positive amount: ${amount:.6f}, user={user_id}")
        return False

    # Conservative guard: only allow known refundable reasons
    if reason not in REFUNDABLE_ERROR_TYPES:
        logger.warning(
            f"Skipping refund for non-refundable reason '{reason}', "
            f"user={user_id}, amount=${amount:.6f}"
        )
        return False

    try:
        from src.db.credit_transactions import TransactionType, get_transaction_by_request_id
        from src.db.users import add_credits_to_user

        refund_key = refund_key_for(original_request_id) if original_request_id else None
        if refund_key:
            existing = await asyncio.to_thread(get_transaction_by_request_id, refund_key)
            if existing:
                logger.info(
                    "CREDIT_REFUND: request %s was already refunded (transaction %s)",
                    original_request_id,
                    existing.get("id"),
                )
                return True

        # Build refund metadata with correlation info
        refund_metadata = {
            "refund_reason": reason,
            "auto_refund": True,
        }
        if original_request_id:
            refund_metadata["original_request_id"] = original_request_id
        if metadata:
            refund_metadata.update(metadata)

        # Discount credits (src/services/discount_credits/billing.py): a
        # discounted request paid only (cost - discount) from the paid
        # balance. Whether it drew a discount is read from the discount
        # ledger -- not from the switch or the pilot list, which may have
        # changed since the request was billed. If it did, put the discount
        # back on the discount credits balance and refund at most what the
        # request was actually charged (its own credit row), so a refund can
        # never turn discount credits into paid credits -- not even when the
        # reversal itself fails.
        if original_request_id:
            from src.services.discount_credits.billing import (
                charged_credits_for,
                discount_drawn_for,
                reverse_or_none,
            )

            drawn = await asyncio.to_thread(discount_drawn_for, original_request_id)
            if drawn is None:
                # Cannot tell whether the request drew a discount: refunding
                # the list price could pay the discount out as credits. Fail
                # closed; ops reconciles by hand.
                logger.error(
                    "CREDIT_REFUND_SKIPPED: discount use unknown for request %s",
                    original_request_id,
                )
                return False
            if drawn > 0:
                restored = await asyncio.to_thread(reverse_or_none, original_request_id)
                charged = await asyncio.to_thread(charged_credits_for, original_request_id)
                if restored:
                    refund_metadata["discount_restored_usd"] = str(restored)
                if charged is not None:
                    amount = min(amount, float(charged))
                elif restored is None:
                    # Neither the reversal nor the original charge could be
                    # read: refunding the list price could pay the discount out
                    # as credits. Fail closed; ops reconciles by hand.
                    logger.error(
                        "CREDIT_REFUND_SKIPPED: discount state unknown for request %s",
                        original_request_id,
                    )
                    return False
                else:
                    # The charge is unknown: refund the list price less what
                    # the request drew from discount credits.
                    amount = max(amount - float(drawn), 0.0)
                if amount <= 0:
                    logger.info(
                        "CREDIT_REFUND: nothing to refund in credits for request %s "
                        "(discount restored: $%s)",
                        original_request_id,
                        restored,
                    )
                    return True

        # Add credits back to purchased_credits via the existing add_credits_to_user function
        # This function handles balance lookup, update, and transaction logging atomically.
        await asyncio.to_thread(
            add_credits_to_user,
            user_id=user_id,
            credits=amount,
            transaction_type=TransactionType.REFUND,
            description=f"Auto-refund: {reason} (request: {original_request_id or 'unknown'})",
            metadata=refund_metadata,
            request_id=refund_key,
        )

        # Record Prometheus metrics
        _record_refund_metrics(reason, amount)

        logger.info(
            f"CREDIT_REFUND: Refunded ${amount:.6f} to user {user_id}. "
            f"Reason: {reason}, request_id: {original_request_id}"
        )

        # Send Sentry breadcrumb for audit trail
        try:
            import sentry_sdk

            sentry_sdk.add_breadcrumb(
                category="billing",
                message=f"Auto-refund issued for user {user_id}",
                level="info",
                data={
                    "user_id": user_id,
                    "amount": amount,
                    "reason": reason,
                    "original_request_id": original_request_id,
                },
            )
        except Exception:
            pass  # Sentry breadcrumb should never break billing flow

        return True

    except Exception as e:
        logger.error(
            f"CREDIT_REFUND_FAILED: Could not refund ${amount:.6f} to user {user_id}. "
            f"Reason: {reason}, request_id: {original_request_id}, error: {e}",
            exc_info=True,
        )

        # Alert via Sentry for failed refunds (these need manual intervention)
        try:
            import sentry_sdk

            sentry_sdk.capture_message(
                f"Credit refund failed for user {user_id}: ${amount:.6f}",
                level="error",
                extras={
                    "user_id": user_id,
                    "amount": amount,
                    "reason": reason,
                    "original_request_id": original_request_id,
                    "error": str(e),
                },
            )
        except Exception:
            pass  # Sentry alert should never mask the original refund failure

        return False
