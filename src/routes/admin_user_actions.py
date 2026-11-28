"""Superadmin user actions behind the admin panel's user-management screens.

Every route here is superadmin-only (the panel's route policy marks these
writes SUPER), validates its input strictly, and writes one audit_log row
per change with the actor, the target, and the before/after values.

Routes:
    PUT    /admin/users/{user_id}               edit username, email, is_active
    DELETE /admin/users/{user_id}?confirm=true  soft-delete: deactivate + revoke keys
    PUT    /admin/users/{user_id}/credits       set paid credits (ledgered adjustment)
    PATCH  /admin/users/{user_id}/status        activate / deactivate
    PUT    /admin/users/{user_id}/tier          set users.tier
    POST   /admin/users/{user_id}/assign-plan   assign a plan in our records
    POST   /admin/disable-trial                 end a user's trial
    PUT    /admin/rate-limits/config            store the system rate-limit config
    POST   /admin/refresh-huggingface-cache     drop the Hugging Face catalog caches

Scope notes:
- Credits: only ``users.purchased_credits`` (paid credits) changes, as an
  ``admin_credit`` / ``admin_debit`` ledger entry. Discount credits and the
  subscription allowance are never touched.
- Delete never removes rows: billing, usage and ledger history stay. The
  account is deactivated and every API key is revoked.
- Tier, plan and trial changes update our records only. No Stripe call is
  made; an existing Stripe subscription is left as it is.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse

from src.config.config import Config
from src.db import admin_user_actions as db
from src.db.audit import record_audit
from src.db.plans import assign_user_plan, get_plan_by_id, get_user_plan, invalidate_user_plan_cache
from src.db.staff import revoke_user_keys
from src.db.users import (
    add_credits_to_user,
    get_user_by_email_ci,
    get_user_by_username,
    invalidate_user_cache_by_id,
)
from src.routes.credits import _validate_admin_credit_grant
from src.schemas.admin_user_actions import (
    AdminDisableTrialRequest,
    AdminUpdateUserRequest,
    RateLimitSystemConfig,
)
from src.security.deps import require_superadmin

logger = logging.getLogger(__name__)

router = APIRouter()

STAFF_ROLES = ("admin", "superadmin")
VALID_TIERS = ("basic", "pro", "max")
MAX_PLAN_DURATION_MONTHS = 36
# Upper bound for a paid-credit target, a sanity check on the input. The
# per-call change is bounded separately by Config.ADMIN_MAX_CREDIT_GRANT.
MAX_PAID_CREDITS_TARGET = 1_000_000.0
CREDIT_EPSILON = 0.000001

RATE_LIMIT_SYSTEM_CONFIG_KEY = "admin_rate_limit_system_config"

HF_REFRESH_COOLDOWN_SECONDS = 300
_hf_refresh_lock = asyncio.Lock()
_hf_last_refresh: float | None = None


# --------------------------------------------------------------------------- helpers


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"error": {"message": message, "type": "admin_action_error", "code": code}},
    )


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _paid(row: dict[str, Any]) -> float:
    return float(row.get("purchased_credits") or 0)


def _total(row: dict[str, Any]) -> float:
    return float(row.get("subscription_allowance") or 0) + _paid(row)


def _public_user(row: dict[str, Any]) -> dict[str, Any]:
    """The user fields the panel shows, without key material."""
    out = {
        k: row.get(k)
        for k in (
            "id",
            "username",
            "email",
            "role",
            "is_active",
            "tier",
            "subscription_status",
            "purchased_credits",
            "subscription_allowance",
            "created_at",
            "updated_at",
        )
    }
    out["credits"] = _total(row)
    return out


async def _load_user(user_id: int) -> dict[str, Any]:
    try:
        row = await asyncio.to_thread(db.get_user_row, user_id)
    except Exception as e:
        logger.error("admin user action: user lookup failed for %s: %s", user_id, e)
        raise _error(503, "user_lookup_failed", "Could not load the user. Try again.") from e
    if not row:
        raise _error(404, "user_not_found", f"User {user_id} not found")
    return row


def _guard_target(admin_user: dict[str, Any], target: dict[str, Any], action: str) -> None:
    """Superadmins can't lock themselves out, and staff accounts are managed
    through the staff screen (role removal first) rather than here."""
    if admin_user.get("id") == target.get("id"):
        raise _error(409, "cannot_target_self", f"You cannot {action} your own account.")
    if target.get("role") in STAFF_ROLES:
        raise _error(
            409,
            "target_is_staff",
            f"User {target.get('id')} is staff. Remove their staff role first, then {action}.",
        )


def _forget_user_caches(user_id: int) -> None:
    invalidate_user_cache_by_id(user_id)
    invalidate_user_plan_cache(user_id)
    try:
        from src.services.cache.auth_cache import invalidate_user_by_id

        invalidate_user_by_id(user_id)
    except Exception as e:  # cache is best effort; the DB change already happened
        logger.warning("auth cache invalidation failed for user %s: %s", user_id, e)


async def _deactivate(user_id: int) -> int:
    """Set is_active=false and revoke every API key. Returns keys revoked.

    users.is_active alone is not checked on the API-key auth path, so the
    keys are revoked to make deactivation take effect. Reactivating does not
    bring the keys back; the user creates new ones.
    """
    updated = await asyncio.to_thread(db.update_user_fields, user_id, {"is_active": False})
    if updated is None:
        raise _error(500, "update_failed", "Failed to deactivate the user")
    revoked = await asyncio.to_thread(revoke_user_keys, user_id)
    _forget_user_caches(user_id)
    return int(revoked or 0)


def _audit(
    admin_user: dict[str, Any],
    action: str,
    user_id: int | str | None,
    request: Request,
    before: Any,
    after: Any,
    target_type: str = "user",
    **extra: Any,
) -> None:
    record_audit(
        admin_user,
        action=action,
        target_type=target_type,
        target_id=user_id,
        request=request,
        metadata={"before": before, "after": after, **extra},
    )


# --------------------------------------------------------------------------- users


@router.put("/admin/users/{user_id}", tags=["admin"])
async def admin_update_user(
    request: Request,
    user_id: int = Path(..., ge=1),
    body: AdminUpdateUserRequest = Body(...),
    admin_user: dict[str, Any] = Depends(require_superadmin),
) -> dict[str, Any]:
    """Edit a user's username, email or active flag."""
    target = await _load_user(user_id)

    changes: dict[str, Any] = {}
    if body.username is not None and body.username != target.get("username"):
        other = await asyncio.to_thread(get_user_by_username, body.username)
        if other and other.get("id") != user_id:
            raise _error(409, "username_taken", "That username is already in use")
        changes["username"] = body.username
    if body.email is not None and body.email != (target.get("email") or "").lower():
        other = await asyncio.to_thread(get_user_by_email_ci, body.email)
        if other and other.get("id") != user_id:
            raise _error(409, "email_taken", "That email is already in use")
        changes["email"] = body.email
    deactivate = body.is_active is False and target.get("is_active") is not False
    activate = body.is_active is True and target.get("is_active") is False
    if deactivate or activate:
        _guard_target(admin_user, target, "change the status of")

    if not changes and not deactivate and not activate:
        return {
            "status": "success",
            "message": "No changes",
            "unchanged": True,
            "user": _public_user(target),
        }

    before = {k: target.get(k) for k in (*changes, "is_active")}
    keys_revoked = 0
    if changes or activate:
        fields = dict(changes)
        if activate:
            fields["is_active"] = True
        updated = await asyncio.to_thread(db.update_user_fields, user_id, fields)
        if updated is None:
            raise _error(500, "update_failed", "Failed to update the user")
        _forget_user_caches(user_id)
    if deactivate:
        keys_revoked = await _deactivate(user_id)

    row = await _load_user(user_id)
    after = {k: row.get(k) for k in before}
    _audit(
        admin_user, "user.updated", user_id, request, before, after, api_keys_revoked=keys_revoked
    )
    return {
        "status": "success",
        "message": f"User {user_id} updated",
        "user": _public_user(row),
        "api_keys_revoked": keys_revoked,
    }


@router.delete("/admin/users/{user_id}", tags=["admin"])
async def admin_delete_user(
    request: Request,
    user_id: int = Path(..., ge=1),
    confirm: bool = Query(False, description="Must be true"),
    admin_user: dict[str, Any] = Depends(require_superadmin),
) -> dict[str, Any]:
    """Soft-delete a user: deactivate the account and revoke all API keys.

    Nothing is removed: billing, usage and credit-ledger history stay. No
    Stripe call is made, so a live subscription must be cancelled in Stripe.
    """
    if not confirm:
        raise _error(400, "confirmation_required", "Add confirm=true to delete a user")
    target = await _load_user(user_id)
    _guard_target(admin_user, target, "delete")

    active_keys = await asyncio.to_thread(db.count_active_api_keys, user_id)
    before = {"is_active": target.get("is_active"), "active_api_keys": active_keys}
    revoked = await _deactivate(user_id)
    after = {"is_active": False, "active_api_keys": 0}
    has_stripe_subscription = bool(target.get("stripe_subscription_id"))
    _audit(
        admin_user,
        "user.soft_deleted",
        user_id,
        request,
        before,
        after,
        api_keys_revoked=revoked,
        stripe_subscription_untouched=has_stripe_subscription,
    )
    return {
        "status": "success",
        "message": f"User {user_id} deactivated and {revoked} API key(s) revoked. "
        "Billing and usage history are kept.",
        "user_id": user_id,
        "soft_deleted": True,
        "api_keys_revoked": revoked,
        "history_retained": True,
        "stripe_subscription_untouched": has_stripe_subscription,
    }


@router.patch("/admin/users/{user_id}/status", tags=["admin"])
async def admin_set_user_status(
    request: Request,
    user_id: int = Path(..., ge=1),
    is_active: bool = Query(...),
    admin_user: dict[str, Any] = Depends(require_superadmin),
) -> dict[str, Any]:
    """Activate or deactivate a user. Deactivating also revokes their API keys."""
    target = await _load_user(user_id)
    _guard_target(admin_user, target, "change the status of")
    currently_active = target.get("is_active") is not False
    if currently_active == is_active:
        return {
            "status": "success",
            "message": f"User {user_id} is already {'active' if is_active else 'inactive'}",
            "unchanged": True,
            "user": _public_user(target),
        }

    revoked = 0
    if is_active:
        if await asyncio.to_thread(db.update_user_fields, user_id, {"is_active": True}) is None:
            raise _error(500, "update_failed", "Failed to activate the user")
        _forget_user_caches(user_id)
    else:
        revoked = await _deactivate(user_id)

    row = await _load_user(user_id)
    _audit(
        admin_user,
        "user.status_changed",
        user_id,
        request,
        {"is_active": target.get("is_active")},
        {"is_active": row.get("is_active")},
        api_keys_revoked=revoked,
    )
    message = (
        f"User {user_id} activated. API keys revoked earlier stay revoked."
        if is_active
        else f"User {user_id} deactivated and {revoked} API key(s) revoked"
    )
    return {
        "status": "success",
        "message": message,
        "user": _public_user(row),
        "api_keys_revoked": revoked,
    }


@router.put("/admin/users/{user_id}/tier", tags=["admin"])
async def admin_set_user_tier(
    request: Request,
    user_id: int = Path(..., ge=1),
    tier: str = Query(...),
    admin_user: dict[str, Any] = Depends(require_superadmin),
) -> dict[str, Any]:
    """Set users.tier. Records only: no Stripe call, allowance unchanged."""
    tier = tier.strip().lower()
    if tier not in VALID_TIERS:
        raise _error(400, "invalid_tier", f"tier must be one of {', '.join(VALID_TIERS)}")
    target = await _load_user(user_id)
    if target.get("tier") == tier:
        return {
            "status": "success",
            "message": f"User {user_id} is already on tier {tier}",
            "unchanged": True,
            "user": _public_user(target),
        }
    updated = await asyncio.to_thread(db.update_user_fields, user_id, {"tier": tier})
    if updated is None:
        raise _error(500, "update_failed", "Failed to update the tier")
    _forget_user_caches(user_id)
    _audit(
        admin_user,
        "user.tier_changed",
        user_id,
        request,
        {"tier": target.get("tier")},
        {"tier": tier},
        stripe_untouched=True,
    )
    return {
        "status": "success",
        "message": f"Tier set to {tier} in Gatewayz records. Stripe and the subscription "
        "allowance were not changed.",
        "user": _public_user(updated),
        "stripe_untouched": True,
    }


# --------------------------------------------------------------------------- credits


@router.put("/admin/users/{user_id}/credits", tags=["admin"])
async def admin_set_paid_credits(
    request: Request,
    user_id: int = Path(..., ge=1),
    credits: float = Query(..., description="Target paid-credit balance in USD"),
    reason: str = Query(..., min_length=10, max_length=500),
    admin_user: dict[str, Any] = Depends(require_superadmin),
) -> dict[str, Any]:
    """Set a user's paid credits (users.purchased_credits) to a target value.

    Applied as one ledgered adjustment for the difference: ``admin_credit``
    through add_credits_to_user, or ``admin_debit`` through the
    atomic_deduct_credits RPC. Never a direct overwrite. The difference per
    call is capped at ADMIN_MAX_CREDIT_GRANT, and increases also count toward
    the admin's 24-hour grant limit. Discount credits and the subscription
    allowance are not touched.
    """
    if not math.isfinite(credits) or credits < 0 or credits > MAX_PAID_CREDITS_TARGET:
        raise _error(
            400,
            "invalid_credits",
            f"credits must be a number from 0 to {MAX_PAID_CREDITS_TARGET:,.0f}",
        )
    credits = round(credits, 6)
    reason = reason.strip()
    if len(reason) < 10:
        raise _error(400, "reason_required", "reason must be at least 10 characters")

    target = await _load_user(user_id)
    paid_before = _paid(target)
    difference = round(credits - paid_before, 6)

    if abs(difference) < CREDIT_EPSILON:
        return {
            "status": "success",
            "message": "Paid credits already at that value",
            "unchanged": True,
            "user_id": user_id,
            "balance_scope": "paid_credits",
            "balance_before": paid_before,
            "balance_after": paid_before,
            "difference": 0.0,
        }

    max_adjustment = Config.ADMIN_MAX_CREDIT_GRANT
    if abs(difference) > max_adjustment:
        raise _error(
            400,
            "adjustment_too_large",
            f"This changes paid credits by ${abs(difference):,.2f}; the limit per change is "
            f"${max_adjustment:,.2f}. Make several smaller changes or raise "
            "ADMIN_MAX_CREDIT_GRANT.",
        )

    admin_id = admin_user.get("id")
    metadata = {
        "reason": reason,
        "admin_user_id": admin_id,
        "admin_username": admin_user.get("username"),
        "purchased_before": paid_before,
    }
    description = f"Admin set paid credits: {reason}"[:500]
    request_id = str(uuid.uuid4())

    if difference > 0:
        await _validate_admin_credit_grant(difference, admin_user)
        try:
            await asyncio.to_thread(
                add_credits_to_user,
                user_id=user_id,
                credits=difference,
                transaction_type="admin_credit",
                description=description,
                metadata=metadata,
                created_by=f"admin:{admin_id}",
                request_id=request_id,
            )
        except Exception as e:
            logger.error("admin set credits: grant failed for user %s: %s", user_id, e)
            raise _error(503, "credit_update_failed", "Credits were not changed. Try again.") from e
        transaction_type = "admin_credit"
    else:
        try:
            result = await asyncio.to_thread(
                db.admin_debit_purchased_credits,
                user_id,
                -difference,
                description,
                metadata,
                request_id,
            )
        except Exception as e:
            logger.error("admin set credits: debit failed for user %s: %s", user_id, e)
            raise _error(503, "credit_update_failed", "Credits were not changed. Try again.") from e
        if not result.get("success"):
            if result.get("error") in ("insufficient_purchased_credits", "insufficient_credits"):
                raise _error(
                    409,
                    "balance_changed",
                    "The user's paid credits changed while this was applied. Reload and retry.",
                )
            logger.error("admin set credits: debit refused for user %s: %s", user_id, result)
            raise _error(503, "credit_update_failed", "Credits were not changed. Try again.")
        transaction_type = "admin_debit"
    invalidate_user_cache_by_id(user_id)

    row = await _load_user(user_id)
    paid_after = _paid(row)
    _audit(
        admin_user,
        "user.paid_credits_set",
        user_id,
        request,
        {"purchased_credits": paid_before},
        {"purchased_credits": paid_after},
        requested=credits,
        difference=difference,
        transaction_type=transaction_type,
        request_id=request_id,
        reason=reason,
    )
    message = f"Paid credits changed from ${paid_before:,.2f} to ${paid_after:,.2f}"
    if abs(paid_after - credits) > 0.005:
        message += (
            f" (requested ${credits:,.2f}; the difference is other activity on the account, "
            "for example usage or an unpaid balance settled by the grant)"
        )
    return {
        "status": "success",
        "message": message,
        "user_id": user_id,
        "balance_scope": "paid_credits",
        "balance_before": paid_before,
        "balance_after": paid_after,
        "difference": difference,
        "transaction_type": transaction_type,
        "total_credits": _total(row),
    }


# --------------------------------------------------------------------------- plan / trial


@router.post("/admin/users/{user_id}/assign-plan", tags=["admin"])
async def admin_assign_plan(
    request: Request,
    user_id: int = Path(..., ge=1),
    plan_id: int = Query(..., ge=1),
    duration_months: int = Query(1, ge=1, le=MAX_PLAN_DURATION_MONTHS),
    admin_user: dict[str, Any] = Depends(require_superadmin),
) -> dict[str, Any]:
    """Assign a plan in Gatewayz records (user_plans + subscription_status).
    No Stripe call: an existing Stripe subscription is not created, changed
    or cancelled."""
    target = await _load_user(user_id)
    plan = await asyncio.to_thread(get_plan_by_id, plan_id)
    if not plan:
        raise _error(404, "plan_not_found", f"Plan {plan_id} not found or not active")
    previous = await asyncio.to_thread(get_user_plan, user_id)
    try:
        await asyncio.to_thread(assign_user_plan, user_id, plan_id, duration_months)
    except Exception as e:
        logger.error("admin assign plan failed for user %s: %s", user_id, e)
        raise _error(500, "assign_plan_failed", "Failed to assign the plan") from e
    _forget_user_caches(user_id)
    assignment = await asyncio.to_thread(get_user_plan, user_id)
    row = await _load_user(user_id)
    _audit(
        admin_user,
        "user.plan_assigned",
        user_id,
        request,
        {
            "plan_id": (previous or {}).get("plan_id"),
            "subscription_status": target.get("subscription_status"),
        },
        {"plan_id": plan_id, "subscription_status": row.get("subscription_status")},
        duration_months=duration_months,
        stripe_untouched=True,
    )
    return {
        "status": "success",
        "message": f"Plan {plan.get('name', plan_id)} assigned for {duration_months} month(s) "
        "in Gatewayz records. Stripe was not changed.",
        "user": _public_user(row),
        "plan": {k: plan.get(k) for k in ("id", "name", "price_per_month")},
        "assignment": assignment,
        "stripe_untouched": True,
    }


@router.post("/admin/disable-trial", tags=["admin"])
async def admin_disable_trial(
    request: Request,
    body: AdminDisableTrialRequest,
    admin_user: dict[str, Any] = Depends(require_superadmin),
) -> dict[str, Any]:
    """End a user's trial: keys lose trial status, a trial subscription status
    becomes 'inactive'. Credits are not changed."""
    user_id = body.user_id
    target = await _load_user(user_id)
    trial_keys = await asyncio.to_thread(db.count_trial_api_keys, user_id)
    status_before = target.get("subscription_status")
    if trial_keys == 0 and status_before not in ("trial", "expired"):
        raise _error(409, "not_on_trial", f"User {user_id} is not on a trial")
    updates = await asyncio.to_thread(db.clear_trial, user_id, status_before)
    _forget_user_caches(user_id)
    row = await _load_user(user_id)
    _audit(
        admin_user,
        "user.trial_disabled",
        user_id,
        request,
        {"subscription_status": status_before, "trial_api_keys": trial_keys},
        {"subscription_status": row.get("subscription_status"), "trial_api_keys": 0},
    )
    return {
        "status": "success",
        "message": f"Trial ended for user {user_id}",
        "user": _public_user(row),
        "updates": updates,
    }


# --------------------------------------------------------------------------- system


def default_rate_limit_system_config() -> dict[str, Any]:
    """The values the panel shows when nothing has been stored yet."""
    return {
        "default_rate_limits": {
            "requests_per_minute": 60,
            "requests_per_hour": 1000,
            "requests_per_day": 10000,
            "tokens_per_minute": 10000,
            "tokens_per_hour": 100000,
            "tokens_per_day": 1000000,
        },
        "system_thresholds": {
            "max_requests_per_minute": 1000,
            "max_requests_per_hour": 10000,
            "max_requests_per_day": 100000,
            "max_tokens_per_minute": 100000,
            "max_tokens_per_hour": 1000000,
            "max_tokens_per_day": 10000000,
        },
        "alert_thresholds": {
            "warning_percentage": 80,
            "critical_percentage": 95,
            "auto_ban_threshold": 3,
        },
        "enforcement_settings": {
            "enabled": True,
            "grace_period_minutes": 5,
            "auto_reset_hours": 24,
            "max_violations_before_ban": 5,
        },
    }


def load_rate_limit_system_config() -> tuple[dict[str, Any], bool]:
    """(config, is_stored). Falls back to the defaults when nothing is stored."""
    stored = db.get_system_config_value(RATE_LIMIT_SYSTEM_CONFIG_KEY)
    if isinstance(stored, dict):
        return stored, True
    return default_rate_limit_system_config(), False


RATE_LIMIT_CONFIG_NOTE = (
    "Stored in system_config. Rate-limit enforcement still reads each API key's own "
    "limits, so saving this does not change live limits yet."
)


@router.put("/admin/rate-limits/config", tags=["admin"])
async def admin_put_rate_limit_system_config(
    request: Request,
    body: RateLimitSystemConfig,
    admin_user: dict[str, Any] = Depends(require_superadmin),
) -> dict[str, Any]:
    """Validate and store the system rate-limit config shown in the panel."""
    try:
        before, was_stored = await asyncio.to_thread(load_rate_limit_system_config)
        new_value = body.model_dump()
        await asyncio.to_thread(
            db.upsert_system_config_value,
            RATE_LIMIT_SYSTEM_CONFIG_KEY,
            new_value,
            "Admin panel system rate-limit config (stored; not yet read by enforcement)",
        )
    except Exception as e:
        logger.error("admin rate-limit config save failed: %s", e)
        raise _error(503, "config_save_failed", "The config was not saved. Try again.") from e
    _audit(
        admin_user,
        "rate_limits.system_config_updated",
        RATE_LIMIT_SYSTEM_CONFIG_KEY,
        request,
        before if was_stored else None,
        new_value,
        target_type="system_config",
    )
    return {
        "status": "success",
        "message": "System rate-limit config saved",
        "config": new_value,
        "enforced": False,
        "note": RATE_LIMIT_CONFIG_NOTE,
        "timestamp": _now(),
    }


def _refresh_huggingface_caches() -> list[str]:
    """Drop the Hugging Face caches: the legacy in-process model-info cache and
    the catalog cache under both of its slugs. Returns what was invalidated."""
    from src import cache as legacy_cache
    from src.services.model_catalog_cache import invalidate_gateway_catalog

    done: list[str] = []
    legacy_cache._huggingface_cache["data"] = {}
    legacy_cache._huggingface_cache["timestamp"] = None
    done.append("huggingface_model_info")
    for slug in ("huggingface", "hug"):
        if invalidate_gateway_catalog(slug):
            done.append(f"gateway_catalog:{slug}")
    return done


@router.post("/admin/refresh-huggingface-cache", tags=["admin"])
async def admin_refresh_huggingface_cache(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_superadmin),
):
    """Clear the Hugging Face caches so the next read refetches. Limited to
    one run every HF_REFRESH_COOLDOWN_SECONDS per backend instance."""
    global _hf_last_refresh
    async with _hf_refresh_lock:
        now = time.monotonic()
        if _hf_last_refresh is not None and now - _hf_last_refresh < HF_REFRESH_COOLDOWN_SECONDS:
            retry_after = math.ceil(HF_REFRESH_COOLDOWN_SECONDS - (now - _hf_last_refresh))
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                content={
                    "error": {
                        "message": f"The Hugging Face cache was refreshed recently. "
                        f"Try again in {retry_after} s.",
                        "type": "rate_limit_error",
                        "code": "refresh_rate_limited",
                    }
                },
            )
        try:
            invalidated = await asyncio.to_thread(_refresh_huggingface_caches)
        except Exception as e:
            logger.error("Hugging Face cache refresh failed: %s", e)
            raise _error(500, "refresh_failed", "Failed to refresh the Hugging Face cache") from e
        _hf_last_refresh = now

    _audit(
        admin_user,
        "cache.huggingface_refreshed",
        "huggingface",
        request,
        None,
        {"invalidated": invalidated},
        target_type="cache",
    )
    return {
        "status": "success",
        "message": "Hugging Face cache cleared; it refills on the next read",
        "invalidated": invalidated,
        "timestamp": _now(),
    }
