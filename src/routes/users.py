import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException

import src.db.credit_transactions as credit_transactions_module
import src.db.rate_limits as rate_limits_module
import src.db.users as users_module
import src.services.trial_validation as trial_module
from src.schemas import (
    DeleteAccountRequest,
    DeleteAccountResponse,
    UserProfileResponse,
    UserProfileUpdate,
)
from src.security.deps import get_api_key
from src.security.roles import resolve_role_fields
from src.services.endpoint_rate_limiter import create_endpoint_rate_limit
from src.utils.safe_errors import log_internal_error
from src.utils.security_validators import sanitize_for_logging

# Initialize logging
logger = logging.getLogger(__name__)

router = APIRouter()

# Per-endpoint rate limits
_balance_rate_limit = create_endpoint_rate_limit(
    endpoint_name="user_balance",
    max_requests=60,
    window_seconds=60,
)
_credit_transactions_rate_limit = create_endpoint_rate_limit(
    endpoint_name="user_credit_transactions",
    max_requests=30,
    window_seconds=60,
)


EMAIL_CHANGE_NOT_SUPPORTED = (
    "The account email cannot be changed here. Your email comes from the account "
    "you sign in with; to use a different address, sign in with it or contact support."
)


def _same_email(requested: str | None, current: str | None) -> bool:
    """True when ``requested`` is the account's current email (case-insensitive)."""
    if requested is None or current is None:
        return requested is None and current is None
    return requested.strip().lower() == current.strip().lower()


# Backwards compatibility wrappers for tests to patch
def get_user(*args, **kwargs):
    return users_module.get_user(*args, **kwargs)


def get_user_usage_metrics(*args, **kwargs):
    return users_module.get_user_usage_metrics(*args, **kwargs)


def get_user_profile(*args, **kwargs):
    return users_module.get_user_profile(*args, **kwargs)


def update_user_profile(*args, **kwargs):
    return users_module.update_user_profile(*args, **kwargs)


def delete_user_account(*args, **kwargs):
    return users_module.delete_user_account(*args, **kwargs)


def get_user_rate_limits(*args, **kwargs):
    return rate_limits_module.get_user_rate_limits(*args, **kwargs)


def check_rate_limit(*args, **kwargs):
    return rate_limits_module.check_rate_limit(*args, **kwargs)


def validate_trial_access(*args, **kwargs):
    return trial_module.validate_trial_access(*args, **kwargs)


def get_user_transactions(*args, **kwargs):
    return credit_transactions_module.get_user_transactions(*args, **kwargs)


def get_transaction_summary(*args, **kwargs):
    return credit_transactions_module.get_transaction_summary(*args, **kwargs)


def _key_spend_fields(user: dict) -> dict:
    """``key_spend_limit_usd`` / ``_period`` / ``_used_usd`` for the calling key."""
    from src.services.billing.key_spend_limit import key_spend_summary

    summary = key_spend_summary(user)
    return {
        "key_spend_limit_usd": summary["spend_limit_usd"],
        "key_spend_limit_period": summary["spend_limit_period"],
        "key_spend_used_usd": summary["spend_used_usd"],
    }


@router.get("/user/balance", tags=["authentication"])
async def get_user_balance(
    api_key: str = Depends(get_api_key),
    _rl: None = Depends(_balance_rate_limit),
):
    try:
        user = get_user(api_key)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid API key")

        # Check if this is a trial user
        trial_validation = validate_trial_access(api_key)

        if trial_validation.get("is_trial", False):
            # For trial users, show trial credits and tokens
            return {
                "api_key": f"{api_key[:10]}...",
                "credits": trial_validation.get("remaining_credits", 0.0),
                "tokens_remaining": trial_validation.get("remaining_tokens", 0),
                "requests_remaining": trial_validation.get("remaining_requests", 0),
                "status": "trial",
                "trial_end_date": trial_validation.get("trial_end_date"),
                "user_id": user.get("id"),
            }
        else:
            # For non-trial users, show spendable balance (subscription_allowance + purchased_credits)
            allowance = float(user.get("subscription_allowance") or 0)
            purchased = float(user.get("purchased_credits") or 0)
            total_dollars = allowance + purchased
            return {
                "api_key": f"{api_key[:10]}...",
                "credits": total_dollars,  # 1 credit = $1, no conversion
                "status": "active",
                "user_id": user.get("id"),
                # This key's own dollar cap (None when it has none; the spend
                # lookup runs only for a capped key).
                **_key_spend_fields(user),
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting user balance: %s", sanitize_for_logging(str(e)))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/user/monitor", tags=["authentication"])
async def user_monitor(api_key: str = Depends(get_api_key)):
    try:
        user = get_user(api_key)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid API key")

        usage_data = get_user_usage_metrics(api_key)

        if not usage_data:
            raise HTTPException(status_code=500, detail="Failed to retrieve usage data")

        rate_limits = get_user_rate_limits(api_key)
        rate_limits_data = {}

        if rate_limits:
            rate_limits_data = {
                "requests_per_minute": rate_limits["requests_per_minute"],
                "requests_per_hour": rate_limits["requests_per_hour"],
                "requests_per_day": rate_limits["requests_per_day"],
                "tokens_per_minute": rate_limits["tokens_per_minute"],
                "tokens_per_hour": rate_limits["tokens_per_hour"],
                "tokens_per_day": rate_limits["tokens_per_day"],
            }

        return {
            "status": "success",
            "timestamp": datetime.now(UTC).isoformat(),
            "user_id": usage_data["user_id"],
            "api_key": f"{api_key[:10]}...",
            "current_credits": usage_data["current_credits"],
            "usage_metrics": usage_data["usage_metrics"],
            "rate_limits": rate_limits_data,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting user monitor data: %s", sanitize_for_logging(str(e)))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/user/limit", tags=["authentication"])
async def user_get_rate_limits(api_key: str = Depends(get_api_key)):
    try:
        user = get_user(api_key)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid API key")

        rate_limits = get_user_rate_limits(api_key)

        if not rate_limits:
            return {
                "status": "success",
                "api_key": f"{api_key[:10]}...",
                "current_limits": {
                    "requests_per_minute": 60,
                    "requests_per_hour": 1000,
                    "requests_per_day": 10000,
                    "tokens_per_minute": 10000,
                    "tokens_per_hour": 100000,
                    "tokens_per_day": 1000000,
                },
                "current_usage": {"allowed": True, "reason": "No rate limits configured"},
                "reset_times": {
                    "minute": datetime.now(UTC).replace(second=0, microsecond=0)
                    + timedelta(minutes=1),
                    "hour": datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
                    + timedelta(hours=1),
                    "day": datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
                    + timedelta(days=1),
                },
            }

        current_usage = check_rate_limit(api_key)

        return {
            "status": "success",
            "api_key": f"{api_key[:10]}...",
            "current_limits": {
                "requests_per_minute": rate_limits["requests_per_minute"],
                "requests_per_hour": rate_limits["requests_per_hour"],
                "requests_per_day": rate_limits["requests_per_day"],
                "tokens_per_minute": rate_limits["tokens_per_minute"],
                "tokens_per_hour": rate_limits["tokens_per_hour"],
                "tokens_per_day": rate_limits["tokens_per_day"],
            },
            "current_usage": current_usage,
            "reset_times": {
                "minute": datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(minutes=1),
                "hour": datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
                + timedelta(hours=1),
                "day": datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
                + timedelta(days=1),
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting user rate limits: %s", sanitize_for_logging(str(e)))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/user/profile", response_model=UserProfileResponse, tags=["authentication"])
async def get_user_profile_endpoint(api_key: str = Depends(get_api_key)):
    """Get user profile information"""
    try:
        logger.info(
            "Getting user profile for API key: %s", sanitize_for_logging(api_key[:10] + "...")
        )

        user = get_user(api_key)
        if not user:
            logger.warning(
                "User not found for API key: %s", sanitize_for_logging(api_key[:10] + "...")
            )
            raise HTTPException(status_code=401, detail="Invalid API key")

        logger.info(
            "User found: %s, fetching profile...", sanitize_for_logging(str(user.get("id")))
        )

        profile = get_user_profile(api_key)
        if not profile:
            logger.error(
                "Failed to get profile for user %s", sanitize_for_logging(str(user.get("id")))
            )
            raise HTTPException(status_code=500, detail="Failed to retrieve user profile")

        logger.info(
            "Profile retrieved successfully for user %s", sanitize_for_logging(str(user.get("id")))
        )

        # credits is float (1 credit = $1) — no coercion needed

        # RBAC (gatewayz-backend unified-identity Phase A, A5): get_user_profile()
        # doesn't carry role/is_admin, but the `user` row fetched above does —
        # same shared resolver as the /auth response (src.security.roles).
        if "role" not in profile or "is_admin" not in profile:
            role, is_admin = resolve_role_fields(user)
            profile.setdefault("role", role)
            profile.setdefault("is_admin", is_admin)

        return profile

    except HTTPException:
        raise
    except Exception as e:
        public_error, _ = log_internal_error("Failed to get user profile", e, logger)
        raise HTTPException(status_code=500, detail=public_error) from e


@router.put("/user/profile", response_model=UserProfileResponse, tags=["authentication"])
async def update_user_profile_endpoint(
    profile_update: UserProfileUpdate, api_key: str = Depends(get_api_key)
):
    """Update user profile information"""
    try:
        user = get_user(api_key)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid API key")

        # Validate that at least one field is provided
        if not any(
            [
                profile_update.name is not None,
                profile_update.email is not None,
                profile_update.preferences is not None,
                profile_update.settings is not None,
            ]
        ):
            raise HTTPException(
                status_code=400, detail="At least one profile field must be provided"
            )

        update_fields = profile_update.model_dump(exclude_unset=True)

        # The account email cannot be changed through this route: there is no
        # verification of the new address here. Re-sending the current email
        # (clients that echo the whole profile) is accepted as a no-op.
        if "email" in update_fields:
            requested_email = update_fields.pop("email")
            if not _same_email(requested_email, user.get("email")):
                raise HTTPException(status_code=403, detail=EMAIL_CHANGE_NOT_SUPPORTED)

        if not update_fields:
            return get_user_profile(api_key)

        # Update user profile
        updated_user = update_user_profile(api_key, update_fields)

        if not updated_user:
            raise HTTPException(status_code=500, detail="Failed to update user profile")

        # Return updated profile
        profile = get_user_profile(api_key)
        return profile

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error updating user profile: %s", sanitize_for_logging(str(e)))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/user/account", response_model=DeleteAccountResponse, tags=["authentication"])
async def delete_user_account_endpoint(
    confirmation: DeleteAccountRequest, api_key: str = Depends(get_api_key)
):
    """Delete a user account and all associated data"""
    try:
        user = get_user(api_key)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid API key")

        # Verify confirmation
        if confirmation.confirmation != "DELETE_ACCOUNT":
            raise HTTPException(
                status_code=400,
                detail="Confirmation must be 'DELETE_ACCOUNT' to proceed with account deletion",
            )

        # Delete a user account
        success = delete_user_account(api_key)

        if not success:
            raise HTTPException(status_code=500, detail="Failed to delete user account")

        logger.debug(
            "Account deletion returning user id %s (%s)", user.get("id"), type(user.get("id"))
        )
        return {
            "status": "success",
            "message": "User account deleted successfully",
            "user_id": str(user["id"]),
            "timestamp": datetime.now(UTC),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error deleting user account: %s", sanitize_for_logging(str(e)))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/user/credit-transactions", tags=["authentication"])
async def get_credit_transactions_endpoint(
    limit: int = 50,
    offset: int = 0,
    transaction_type: str = None,
    api_key: str = Depends(get_api_key),
    _rl: None = Depends(_credit_transactions_rate_limit),
):
    """
    Get credit transaction history for the authenticated user

    Shows all credit additions and deductions including:
    - Trial credits
    - Stripe purchases
    - API usage
    - Admin adjustments
    - Refunds
    - Bonuses

    Args:
        limit: Maximum number of transactions to return (default: 50)
        offset: Number of transactions to skip (default: 0)
        transaction_type: Optional filter by type (trial, purchase, api_usage, etc.)
        api_key: Authenticated user's API key

    Returns:
        List of credit transactions (sanitized for user consumption)
    """
    try:
        user = get_user(api_key)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid API key")

        user_id = user["id"]

        # Get transactions
        transactions = get_user_transactions(
            user_id=user_id, limit=limit, offset=offset, transaction_type=transaction_type
        )

        # Get summary
        summary = get_transaction_summary(user_id)

        # Sanitize metadata: only expose safe, user-relevant fields
        safe_metadata_keys = {"model", "endpoint"}

        return {
            "transactions": [
                {
                    "id": txn["id"],
                    "amount": float(txn["amount"]),
                    "transaction_type": txn["transaction_type"],
                    "description": txn.get("description", ""),
                    "created_at": txn["created_at"],
                    "metadata": {
                        k: v
                        for k, v in (txn.get("metadata") or {}).items()
                        if k in safe_metadata_keys
                    },
                }
                for txn in transactions
            ],
            "summary": summary,
            "total": len(transactions),
            "limit": limit,
            "offset": offset,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting credit transactions: %s", sanitize_for_logging(str(e)))
        raise HTTPException(status_code=500, detail="Internal server error")
