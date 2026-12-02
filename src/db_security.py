#!/usr/bin/env python3
"""
Enhanced Database Functions with Advanced Security
Implements secure key storage, audit logging, and advanced security features.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from src.config.supabase_config import get_supabase_client
from src.db.api_key_lookup import new_key_storage_fields
from src.db.rate_limit_defaults import default_rate_limit_config
from src.security.security import generate_secure_api_key, get_audit_logger

logger = logging.getLogger(__name__)


def create_secure_api_key(
    user_id: int,
    key_name: str,
    environment_tag: str = "live",
    scope_permissions: dict[str, Any] | None = None,
    expiration_days: int | None = None,
    max_requests: int | None = None,
    ip_allowlist: list[str] | None = None,
    domain_referrers: list[str] | None = None,
    is_primary: bool = False,
) -> str:
    """Create a new API key with enhanced security features"""
    try:
        client = get_supabase_client()
        audit_logger = get_audit_logger()

        # Check for name uniqueness within user scope
        if not check_key_name_uniqueness(user_id, key_name):
            raise ValueError(
                f"Key name '{key_name}' already exists for this user. Please choose a different name."
            )

        # Generate secure API key
        api_key = generate_secure_api_key(environment_tag)

        # Standard storage: key_hash (lookup) + encrypted_key + last4, no plaintext
        storage_fields = new_key_storage_fields(api_key)

        # Calculate expiration date if specified
        expiration_date = None
        if expiration_days:
            expiration_date = (datetime.now(UTC) + timedelta(days=expiration_days)).isoformat()

        # Inference-only by default, as in create_api_key; the retired "admin"
        # entry is never stored.
        from src.services.key_scopes import inference_only_scopes, without_retired_scopes

        if scope_permissions is None:
            scope_permissions = inference_only_scopes()
        scope_permissions = without_retired_scopes(scope_permissions)

        # Create the API key record with enhanced security fields
        result = (
            client.table("api_keys_new")
            .insert(
                {
                    "user_id": user_id,
                    "key_name": key_name,
                    **storage_fields,
                    "is_active": True,
                    "is_primary": is_primary,
                    "expiration_date": expiration_date,
                    "max_requests": max_requests,
                    "requests_used": 0,
                    "environment_tag": environment_tag,
                    "scope_permissions": scope_permissions,
                    "ip_allowlist": ip_allowlist or [],
                    "domain_referrers": domain_referrers or [],
                    "created_by_user_id": user_id,
                    "last_used_at": datetime.now(UTC).isoformat(),
                    "created_at": datetime.now(UTC).isoformat(),
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            )
            .execute()
        )

        if not result.data:
            raise ValueError("Failed to create API key")

        key_id = result.data[0]["id"]

        # Log the creation
        audit_logger.log_api_key_creation(user_id, key_id, key_name, environment_tag, "user")

        # Create rate limit configuration
        try:
            rate_limit_config = default_rate_limit_config(key_id, max_requests)

            client.table("rate_limit_configs").insert(rate_limit_config).execute()

        except Exception as rate_limit_error:
            error_str = str(rate_limit_error)
            # Only log if it's NOT a missing table error
            if "PGRST205" not in error_str and "Could not find the table" not in error_str:
                logger.warning(
                    f"Failed to create rate limit config for API key {key_id}: {rate_limit_error}"
                )
            else:
                logger.debug("rate_limit_configs table not found - skipping (migration pending)")

        # Create audit log entry
        try:
            client.table("api_key_audit_logs").insert(
                {
                    "user_id": user_id,
                    "action": "create",
                    "api_key_id": key_id,
                    "details": {
                        "key_name": key_name,
                        "environment_tag": environment_tag,
                        "scope_permissions": scope_permissions,
                        "expiration_days": expiration_days,
                        "max_requests": max_requests,
                        "is_primary": is_primary,
                        "ip_allowlist": ip_allowlist,
                        "domain_referrers": domain_referrers,
                    },
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            ).execute()
        except Exception as audit_error:
            error_str = str(audit_error)
            # Only log if it's NOT a missing table error
            if "PGRST205" not in error_str and "Could not find the table" not in error_str:
                logger.warning(f"Failed to create audit log for API key {key_id}: {audit_error}")
            else:
                logger.debug("api_key_audit_logs table not found - skipping (migration pending)")

        return api_key  # Return the plain text key to user

    except Exception as e:
        logger.error(f"Failed to create secure API key: {e}")
        raise RuntimeError(f"Failed to create secure API key: {e}") from e


def rotate_api_key(key_id: int, user_id: int, new_key_name: str = None) -> str | None:
    """Rotate an existing API key with a new one"""
    try:
        client = get_supabase_client()
        audit_logger = get_audit_logger()

        # Get current key data
        current_key = (
            client.table("api_keys_new")
            .select("*")
            .eq("id", key_id)
            .eq("user_id", user_id)
            .execute()
        )

        if not current_key.data:
            raise ValueError("API key not found or not owned by user")

        key_data = current_key.data[0]
        old_key_name = key_data["key_name"]

        # Generate new API key
        new_api_key = generate_secure_api_key(key_data.get("environment_tag", "live"))

        # Update the key record: same storage as create_api_key (key_hash used
        # by every lookup, encrypted_key, last4; plaintext api_key cleared).
        # This used to write an HMAC hash and the ciphertext into api_key,
        # which no lookup matched, so rotated keys could not authenticate.
        update_data = {
            **new_key_storage_fields(new_api_key),
            "updated_at": datetime.now(UTC).isoformat(),
        }

        if new_key_name:
            update_data["key_name"] = new_key_name

        result = client.table("api_keys_new").update(update_data).eq("id", key_id).execute()

        if not result.data:
            raise ValueError("Failed to rotate API key")

        # The old key must stop authenticating now, not after the cache TTL.
        from src.db.users import invalidate_user_cache_by_id

        invalidate_user_cache_by_id(user_id)

        # Log the rotation
        audit_logger.log_api_key_creation(
            user_id,
            key_id,
            new_key_name or old_key_name,
            key_data.get("environment_tag", "live"),
            "rotation",
        )

        # Create audit log entry
        try:
            client.table("api_key_audit_logs").insert(
                {
                    "user_id": user_id,
                    "action": "rotate",
                    "api_key_id": key_id,
                    "details": {
                        "old_key_name": old_key_name,
                        "new_key_name": new_key_name or old_key_name,
                        "rotated_at": datetime.now(UTC).isoformat(),
                    },
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            ).execute()
        except Exception as audit_error:
            error_str = str(audit_error)
            # Only log if it's NOT a missing table error
            if "PGRST205" not in error_str and "Could not find the table" not in error_str:
                logger.warning(f"Failed to create audit log for key rotation: {audit_error}")
            else:
                logger.debug("api_key_audit_logs table not found - skipping (migration pending)")

        return new_api_key

    except Exception as e:
        logger.error(f"Failed to rotate API key: {e}")
        raise RuntimeError(f"Failed to rotate API key: {e}") from e


def get_audit_logs(
    user_id: int = None,
    key_id: int = None,
    action: str = None,
    start_date: datetime = None,
    end_date: datetime = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Get audit logs with filtering options"""
    try:
        client = get_supabase_client()

        query = client.table("api_key_audit_logs").select("*")

        if user_id:
            query = query.eq("user_id", user_id)
        if key_id:
            query = query.eq("api_key_id", key_id)
        if action:
            query = query.eq("action", action)
        if start_date:
            query = query.gte("timestamp", start_date.isoformat())
        if end_date:
            query = query.lte("timestamp", end_date.isoformat())

        result = query.order("timestamp", desc=True).limit(limit).execute()

        return result.data or []

    except Exception as e:
        logger.error(f"Failed to get audit logs: {e}")
        return []


def bulk_rotate_user_keys(user_id: int, environment_tag: str = None) -> dict[str, Any]:
    """Bulk rotate all API keys for a user"""
    try:
        client = get_supabase_client()
        audit_logger = get_audit_logger()

        # Get user's keys
        query = (
            client.table("api_keys_new").select("*").eq("user_id", user_id).eq("is_active", True)
        )
        if environment_tag:
            query = query.eq("environment_tag", environment_tag)

        result = query.execute()

        if not result.data:
            return {"rotated_count": 0, "new_keys": []}

        rotated_keys = []
        for key_data in result.data:
            try:
                new_key = rotate_api_key(key_data["id"], user_id)
                rotated_keys.append(
                    {
                        "key_id": key_data["id"],
                        "key_name": key_data["key_name"],
                        "new_api_key": new_key,
                    }
                )
            except Exception as key_error:
                logger.error(f"Failed to rotate key {key_data['id']}: {key_error}")
                continue

        # Log bulk rotation
        audit_logger.log_api_key_creation(
            user_id,
            0,
            f"Bulk rotation ({len(rotated_keys)} keys)",
            environment_tag or "all",
            "admin",
        )

        return {"rotated_count": len(rotated_keys), "new_keys": rotated_keys}

    except Exception as e:
        logger.error(f"Failed to bulk rotate user keys: {e}")
        raise RuntimeError(f"Failed to bulk rotate user keys: {e}") from e


def check_key_name_uniqueness(
    user_id: int, key_name: str, exclude_key_id: int | None = None
) -> bool:
    """Check if a key name is unique within the user's scope"""
    try:
        client = get_supabase_client()

        # Build query to check for existing keys with same name
        query = (
            client.table("api_keys_new")
            .select("id")
            .eq("user_id", user_id)
            .eq("key_name", key_name)
        )

        # If we're editing an existing key, exclude it from the check
        if exclude_key_id:
            query = query.neq("id", exclude_key_id)

        result = query.execute()

        # If no results, the name is unique
        return len(result.data) == 0

    except Exception as e:
        logger.error(f"Error checking key name uniqueness: {e}")
        # In case of error, assume name is not unique to be safe
        return False
