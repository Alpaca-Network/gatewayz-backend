import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from src.config.config import Config
from src.config.supabase_config import get_supabase_client
from src.db.api_key_lookup import (
    find_key_row,
    find_legacy_user_row,
    key_label,
    new_key_storage_fields,
    resolve_key_owner,
    resolve_user_id,
)
from src.db.api_keys import create_api_key, get_api_key_by_key
from src.utils.api_key_lookup import mask_api_key_for_logging
from src.utils.crypto import last4
from src.utils.db_instrumentation import track_database_query
from src.utils.db_safety import DatabaseResultError, safe_get_first, safe_get_value
from src.utils.security_validators import escape_ilike_pattern, sanitize_for_logging

logger = logging.getLogger(__name__)

# PERF: In-memory cache for user lookups to reduce database queries
# Structure: {api_key: {"user": dict, "timestamp": float}}
_user_cache: dict[str, dict[str, Any]] = {}
_user_cache_ttl = 60  # 60 seconds TTL — balance must not be stale longer than this
# Note: Cache is invalidated on credit/profile updates, so longer TTL is safe


def clear_user_cache(api_key: str | None = None) -> None:
    """Clear user cache (for testing or explicit invalidation)"""
    global _user_cache
    if api_key:
        if api_key in _user_cache:
            del _user_cache[api_key]
            logger.debug(f"Cleared user cache for API key {mask_api_key_for_logging(api_key)}")
    else:
        _user_cache.clear()
        logger.info("Cleared entire user cache")


def get_user_cache_stats() -> dict[str, Any]:
    """Get cache statistics for monitoring"""
    return {
        "cached_users": len(_user_cache),
        "ttl_seconds": _user_cache_ttl,
    }


def invalidate_user_cache(api_key: str) -> None:
    """Invalidate cache for a specific user (e.g., after profile update)"""
    clear_user_cache(api_key)
    logger.debug(f"Invalidated user cache for API key {mask_api_key_for_logging(api_key)}")


def invalidate_user_cache_by_id(user_id: int) -> None:
    """Invalidate cache entries for a specific user by user ID.

    Since cache is keyed by api_key, this scans the cache to find entries
    matching the user_id and removes them.
    """
    global _user_cache
    keys_to_remove = [
        api_key
        for api_key, entry in _user_cache.items()
        if entry.get("user", {}).get("id") == user_id
    ]
    for api_key in keys_to_remove:
        del _user_cache[api_key]
    if keys_to_remove:
        logger.debug(f"Invalidated {len(keys_to_remove)} cache entries for user ID {user_id}")


def _is_temporary_api_key(api_key: str) -> bool:
    """Check if an API key is a temporary key that should be replaced.

    Temporary keys are created during user registration with a shorter token:
    - Format: "gw_live_" (8 chars) + token_urlsafe(16) (22 chars) = 30 chars total

    Proper keys from create_api_key use a longer token:
    - Format: "gw_live_" (8 chars) + token_urlsafe(32) (43 chars) = 51 chars total

    Threshold: Any gw_live_ key shorter than 40 chars is considered temporary.
    """
    if not api_key:
        return False

    if api_key.startswith("gw_live_"):
        return len(api_key) < 40

    return False


def _clear_legacy_key_column(client, user_id: int) -> None:
    """Drop the plaintext users.api_key once the key lives in api_keys_new.

    The key keeps authenticating through api_keys_new (by key_hash), which
    every lookup tries before the legacy column. Best-effort.
    """
    try:
        client.table("users").update({"api_key": None}).eq("id", user_id).execute()
    except Exception as e:
        logger.warning(
            "Could not clear legacy users.api_key for user %s: %s",
            sanitize_for_logging(str(user_id)),
            type(e).__name__,
        )


def _migrate_legacy_api_key(client, user: dict[str, Any], api_key: str) -> bool:
    """Migrate a legacy API key from users.api_key to api_keys_new table.

    This function is called automatically when a legacy key is detected during
    authentication. It creates a corresponding entry in api_keys_new with
    appropriate defaults, allowing the user to benefit from the new key features.

    IMPORTANT: Temporary keys (short keys created during user registration that
    should have been replaced) are NOT migrated. Instead, they will be handled
    by the auth flow which creates a new proper key.

    Args:
        client: Supabase client instance
        user: User dictionary containing at least 'id' and optionally 'created_at'
        api_key: The legacy API key to migrate

    Returns:
        True if migration succeeded, False otherwise
    """
    try:
        user_id = user.get("id")
        if not user_id:
            logger.error("Cannot migrate legacy key: user has no ID")
            return False

        # Don't migrate temporary keys - they should be replaced with proper keys
        if _is_temporary_api_key(api_key):
            logger.warning(
                "Detected temporary API key for user %s (length: %d). "
                "Skipping migration - this key should be replaced with a proper key.",
                sanitize_for_logging(str(user_id)),
                len(api_key),
            )
            return False

        # Check if key already exists in api_keys_new (race condition protection)
        with track_database_query(table="api_keys_new", operation="select"):
            existing = find_key_row(client, api_key, "id")

        if existing:
            logger.debug("Legacy key already exists in api_keys_new, skipping migration")
            _clear_legacy_key_column(client, user_id)
            return True  # Already migrated

        # Determine environment tag from key prefix
        if api_key.startswith("gw_test_"):
            environment_tag = "test"
        elif api_key.startswith("gw_staging_"):
            environment_tag = "staging"
        elif api_key.startswith("gw_dev_"):
            environment_tag = "development"
        else:
            environment_tag = "live"

        # Prepare migration payload matching the SQL migration
        # Stored as hash + ciphertext + last4; the plaintext is not copied.
        migration_payload = {
            "user_id": user_id,
            **new_key_storage_fields(api_key),
            "key_name": "Legacy Primary Key (auto-migrated)",
            "environment_tag": environment_tag,
            "is_primary": True,
            "is_active": True,
            "scope_permissions": {"read": ["*"], "write": ["*"], "admin": ["*"]},
            "ip_allowlist": [],
            "domain_referrers": [],
            "created_at": user.get("created_at", datetime.now(UTC).isoformat()),
            "updated_at": datetime.now(UTC).isoformat(),
        }

        # Insert the migrated key
        with track_database_query(table="api_keys_new", operation="insert"):
            result = client.table("api_keys_new").insert(migration_payload).execute()

        if result.data:
            logger.info(
                "Auto-migrated legacy API key for user %s to api_keys_new (env: %s)",
                sanitize_for_logging(str(user_id)),
                environment_tag,
            )
            _clear_legacy_key_column(client, user_id)
            return True
        else:
            logger.warning(
                "Migration insert returned no data for user %s",
                sanitize_for_logging(str(user_id)),
            )
            return False

    except Exception as e:
        # Log but don't raise - migration failure shouldn't block authentication
        logger.error(
            "Failed to auto-migrate legacy API key for user %s: %s",
            sanitize_for_logging(str(user.get("id", "unknown"))),
            sanitize_for_logging(str(e)),
        )
        return False


def create_enhanced_user(
    username: str,
    email: str,
    auth_method: str,
    credits: float = 0.0,
    privy_user_id: str | None = None,
    subscription_status: str = "inactive",
) -> dict[str, Any]:
    """Create a new user with zero credits. Users must purchase credits.

    Args:
        username: User's username
        email: User's email address
        auth_method: Authentication method used (e.g., 'privy', 'email')
        credits: Initial credit amount (default 0 — paid only)
        privy_user_id: Optional Privy user ID for Privy-authenticated users
        subscription_status: Initial subscription status (default 'inactive')
    """
    try:
        client = get_supabase_client()

        now = datetime.now(UTC)

        user_data = {
            "username": username,
            "email": email,
            "purchased_credits": credits,
            "subscription_allowance": 0.0,
            "is_active": True,
            "registration_date": now.isoformat(),
            "auth_method": auth_method,
            "subscription_status": subscription_status,
            "welcome_email_sent": False,
            "tier": "basic",
        }

        # Add privy_user_id if provided, and stamp the Privy app that issued
        # it (docs/PRIVY_MIGRATION.md): lazy adoption and /admin/status's
        # migration counters key on privy_app_id, so a NULL here would make
        # every post-cutover account indistinguishable from a pre-Privy row
        # at the next app migration.
        if privy_user_id:
            user_data["privy_user_id"] = privy_user_id
            if Config.PRIVY_APP_ID:
                user_data["privy_app_id"] = Config.PRIVY_APP_ID

        # users.api_key (legacy) is left NULL: keys live in api_keys_new only,
        # stored as hash + ciphertext. It used to get a temporary plaintext key.
        user_result = client.table("users").insert(user_data).execute()

        # Use safe_get_first to safely extract user data with validation
        try:
            user = safe_get_first(
                user_result,
                error_message="Failed to create user account - no data returned",
                validate_keys=["id"],
            )
            user_id = user["id"]
        except (DatabaseResultError, KeyError) as e:
            logger.error(f"User creation failed: {e}")
            raise ValueError(f"Failed to create user account: {e}")

        # Generate primary API key with the appropriate subscription status.
        #
        # Payment gate: a newly created account has no payment signal by
        # definition, so its primary key is issued in the free rate-limited
        # 'test' environment rather than 'live'. This is THE farming vector —
        # every other key-creation path either goes through the gated
        # POST /user/api-keys endpoint or is admin-driven, but signup is open to
        # anyone. Gating only the explicit endpoint left this wide open.
        #
        # resolve_key_environment respects REQUIRE_PAYMENT_FOR_LIVE_KEYS, so the
        # kill switch restores the old behaviour.
        from src.services.payment_gate import resolve_key_environment

        key_environment, _downgraded = resolve_key_environment(user, "live")

        primary_key, _ = create_api_key(
            user_id=user_id,
            key_name="Primary Key",
            environment_tag=key_environment,
            is_primary=True,
            subscription_status=subscription_status,
        )

        # The primary key is NOT copied into the legacy users.api_key column.
        logger.info(
            "User %s created successfully with primary API key: %s",
            sanitize_for_logging(str(user_id)),
            mask_api_key_for_logging(primary_key),
        )

        # Return user info with primary key
        return {
            "user_id": user_id,
            "username": username,
            "email": email,
            "credits": credits,
            "primary_api_key": primary_key,
            "subscription_status": subscription_status,
            "tier": "basic",
        }

    except Exception as e:
        logger.error("Failed to create enhanced user: %s", sanitize_for_logging(str(e)))
        raise RuntimeError(f"Failed to create enhanced user: {e}")


def _schedule_background_migration(client, user: dict[str, Any], api_key: str) -> None:
    """Schedule legacy API key migration to run in background (non-blocking).

    This allows legacy keys to authenticate immediately without waiting for migration.
    Migration happens asynchronously after the auth response is sent.
    """
    import threading

    def do_migration():
        try:
            migrated = _migrate_legacy_api_key(client, user, api_key)
            if migrated:
                logger.info(
                    "Background migration completed for user %s",
                    sanitize_for_logging(str(user.get("id"))),
                )
            else:
                logger.debug(
                    "Background migration skipped/failed for user %s (may already exist)",
                    sanitize_for_logging(str(user.get("id"))),
                )
        except Exception as e:
            logger.warning(
                "Background migration error for user %s: %s",
                sanitize_for_logging(str(user.get("id"))),
                sanitize_for_logging(str(e)),
            )

    # Run migration in background thread - don't block auth
    thread = threading.Thread(target=do_migration, daemon=True)
    thread.start()


def _migrate_legacy_credit_balance(client, user: dict[str, Any]) -> None:
    """Persist a legacy ``users.credits`` balance into the tiered balance fields.

    Older accounts hold their balance in the legacy ``credits`` column. The
    inference credit gates and the atomic deduction RPC only look at
    ``subscription_allowance`` / ``purchased_credits``, so without this
    migration those users are blocked with 402 "Insufficient credits" while
    their dashboard (get_user_profile, which applies a read-time fallback)
    still shows a positive balance.

    The guarded update (``credits`` must still equal the value we read) makes
    concurrent migrations safe: only one writer matches the WHERE clause, so
    the balance can never be duplicated. On success the passed-in user dict is
    updated in place so this request already sees the spendable balance.
    """
    try:
        allowance = float(user.get("subscription_allowance") or 0)
        purchased = float(user.get("purchased_credits") or 0)
        legacy_raw = user.get("credits")
        legacy = float(legacy_raw or 0)
        if legacy <= 0 or allowance != 0 or purchased != 0:
            return

        # Same target selection as the get_user_profile display fallback
        if user.get("tier") in ("pro", "max") and user.get("subscription_status") == "active":
            target_field = "subscription_allowance"
        else:
            target_field = "purchased_credits"

        with track_database_query(table="users", operation="update"):
            result = (
                client.table("users")
                .update({target_field: legacy, "credits": 0})
                .eq("id", user["id"])
                .eq("credits", legacy_raw)
                .execute()
            )

        if result.data:
            user[target_field] = legacy
            user["credits"] = 0
            logger.info(
                "Migrated legacy credits balance for user %s: %.6f -> %s",
                sanitize_for_logging(str(user["id"])),
                legacy,
                target_field,
            )
    except Exception as e:
        # Best-effort: on failure the user keeps the pre-migration view and
        # the migration is retried on the next uncached lookup.
        logger.error(
            "Failed to migrate legacy credits for user %s: %s",
            sanitize_for_logging(str(user.get("id"))),
            sanitize_for_logging(str(e)),
        )


def _get_user_uncached(api_key: str) -> dict[str, Any] | None:
    """Internal function: Get user by API key from database (no caching)

    PERF OPTIMIZATIONS:
    1. Legacy keys authenticate immediately without blocking on migration
    2. Migration runs in background thread after auth succeeds
    3. Reduced logging for common paths
    """
    try:
        client = get_supabase_client()

        # First, try to get user from the new api_keys table
        with track_database_query(table="api_keys_new", operation="select"):
            key_row = find_key_row(client, api_key)

        if key_row:
            try:
                if "id" not in key_row or "user_id" not in key_row:
                    raise DatabaseResultError("API key found but data structure invalid")
                key_data = key_row

                # Revocation must hold here too, not just in
                # validate_api_key_security -- anything that calls get_user()
                # directly (bypassing the per-request security-check chain)
                # would otherwise keep authenticating a deactivated/expired
                # key for up to _user_cache_ttl seconds. See
                # docs/superpowers/specs/2026-09-10-unified-admin-identity-design.md
                # §5 risks: "Backend get_user() ignores is_active".
                if not key_data.get("is_active", True):
                    logger.info(
                        "API key %s is inactive; treating as no user",
                        mask_api_key_for_logging(api_key),
                    )
                    return None

                expiration_date = key_data.get("expiration_date")
                if expiration_date:
                    try:
                        expiration_str = expiration_date
                        if "Z" in expiration_str:
                            expiration_str = expiration_str.replace("Z", "+00:00")
                        elif not expiration_str.endswith("+00:00"):
                            expiration_str = expiration_str + "+00:00"
                        expiration = datetime.fromisoformat(expiration_str)
                        now = datetime.now(UTC).replace(tzinfo=expiration.tzinfo)
                        if expiration < now:
                            logger.info(
                                "API key %s has expired; treating as no user",
                                mask_api_key_for_logging(api_key),
                            )
                            return None
                    except Exception as date_error:
                        logger.warning(
                            "Error checking expiration for key %s: %s",
                            mask_api_key_for_logging(api_key),
                            sanitize_for_logging(str(date_error)),
                        )

                user_id = key_data["user_id"]

                # Get user info from users table
                with track_database_query(table="users", operation="select"):
                    user_result = client.table("users").select("*").eq("id", user_id).execute()

                if user_result.data and len(user_result.data) > 0:
                    user = safe_get_first(
                        user_result, error_message=f"User {user_id} not found", validate_keys=["id"]
                    )
                    # Add key information to user data
                    user["key_id"] = key_data["id"]
                    user["key_name"] = key_data.get("key_name", "")
                    user["environment_tag"] = key_data.get("environment_tag", "live")
                    user["scope_permissions"] = key_data.get("scope_permissions")
                    user["is_primary"] = key_data.get("is_primary", False)
                    # Key purpose (validator = no-logging mode). Read from the
                    # KEY row, never the users row: purpose is per key. Absent
                    # column/NULL -> None -> general. See src/services/key_purpose.py.
                    user["key_purpose"] = key_data.get("purpose")
                    # Per-key dollar cap (src/services/billing/key_spend_limit.py).
                    # Absent column/NULL -> no cap, and no extra DB call per request.
                    user["key_spend_limit_usd"] = key_data.get("spend_limit_usd")
                    user["key_spend_limit_period"] = key_data.get("spend_limit_period")
                    user["api_key"] = api_key  # ensure api_key is always in user dict
                    _migrate_legacy_credit_balance(client, user)
                    return user
            except (DatabaseResultError, KeyError) as e:
                logger.warning(
                    f"Error extracting API key data: {e}. Falling back to legacy lookup."
                )

        # Fallback: Check if this is a legacy key (for backward compatibility during migration)
        # PERF: Legacy keys are allowed to authenticate immediately - no blocking
        # Only while API_KEY_PLAINTEXT_FALLBACK is on (find_legacy_user_row).
        with track_database_query(table="users", operation="select"):
            user = find_legacy_user_row(client, api_key)
        if user:

            # Same revocation gap as the api_keys_new branch above, for the
            # legacy users.api_key column: a deactivated user must not keep
            # authenticating via their legacy key. revoke_user_keys
            # (src/db/staff.py) clears both api_keys_new.is_active AND
            # users.api_key for exactly this reason -- but is_active is
            # checked here too, defense in depth, for any row deactivated by
            # another path.
            if not user.get("is_active", True):
                logger.info(
                    "Legacy API key %s belongs to an inactive user; treating as no user",
                    mask_api_key_for_logging(api_key),
                )
                return None

            logger.info(
                "Legacy users.api_key column used for user %s (key %s)",
                user.get("id"),
                mask_api_key_for_logging(api_key),
            )

            # Check if this is a temporary key that should be replaced
            if _is_temporary_api_key(api_key):
                logger.debug(
                    "Temporary API key detected for user %s (length: %d) - allowing auth",
                    user.get("id"),
                    len(api_key),
                )
                # Mark the user as having an unmigrated temporary key
                user["_has_temporary_key"] = True
                # Allow auth to proceed - temporary keys work fine
                _migrate_legacy_credit_balance(client, user)
                return user

            # PERF: Allow legacy key auth immediately, migrate in background
            # This removes the blocking migration from the auth hot path
            logger.debug(
                "Legacy API key detected for user %s - scheduling background migration",
                user.get("id"),
            )

            # Schedule non-blocking background migration
            _schedule_background_migration(client, user, api_key)

            # Return user immediately - don't wait for migration
            _migrate_legacy_credit_balance(client, user)
            return user

        return None

    except Exception as e:
        logger.error("Error getting user: %s", sanitize_for_logging(str(e)))
        return None


def get_user(api_key: str) -> dict[str, Any] | None:
    """Get user by API key from unified system with caching (saves ~50ms per request)

    PERF: Uses in-memory cache with 60s TTL to reduce database queries.
    On cache hit, returns immediately without any DB calls.
    """
    # PERF: Check cache first to avoid database queries
    if api_key in _user_cache:
        entry = _user_cache[api_key]
        cache_time = entry["timestamp"]
        if time.time() - cache_time < _user_cache_ttl:
            logger.debug(
                "User cache hit for API key %s (age: %.1fs)",
                mask_api_key_for_logging(api_key),
                time.time() - cache_time,
            )
            return entry["user"]
        else:
            # Cache expired, remove it
            del _user_cache[api_key]
            logger.debug(f"User cache expired for API key {mask_api_key_for_logging(api_key)}")

    # Cache miss - fetch from database
    logger.debug(
        "User cache miss for API key %s - fetching from database", mask_api_key_for_logging(api_key)
    )
    user = _get_user_uncached(api_key)

    # Cache the result (even if None, to avoid repeated DB queries for invalid keys)
    # Only cache valid users to avoid caching None for typos/invalid keys
    if user is not None:
        _user_cache[api_key] = {
            "user": user,
            "timestamp": time.time(),
        }

    return user


def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    """
    Get user by user ID (primary key)

    Args:
        user_id: User's numeric ID

    Returns:
        User dictionary if found, None otherwise
    """
    try:
        client = get_supabase_client()

        result = client.table("users").select("*").eq("id", user_id).execute()

        if result.data and len(result.data) > 0:
            return result.data[0]

        return None

    except Exception as e:
        logger.error(
            "Error getting user by ID %s: %s",
            sanitize_for_logging(str(user_id)),
            sanitize_for_logging(str(e)),
        )
        return None


def get_user_by_privy_id(privy_user_id: str) -> dict[str, Any] | None:
    """Get user by Privy user ID"""
    try:
        client = get_supabase_client()

        result = client.table("users").select("*").eq("privy_user_id", privy_user_id).execute()

        if result.data:
            return result.data[0]

        return None

    except Exception as e:
        logger.error("Error getting user by Privy ID: %s", sanitize_for_logging(str(e)))
        return None


def get_user_by_username(username: str) -> dict[str, Any] | None:
    """Get user by username"""
    try:
        client = get_supabase_client()

        result = client.table("users").select("*").eq("username", username).execute()

        if result.data:
            return result.data[0]

        return None

    except Exception as e:
        logger.error("Error getting user by username: %s", sanitize_for_logging(str(e)))
        return None


def get_user_by_email(email: str) -> dict[str, Any] | None:
    """Get user by email (gatewayz-backend#2248: used to check email ownership
    before an unauthenticated client-supplied email is used for a new account)."""
    try:
        client = get_supabase_client()

        result = client.table("users").select("*").eq("email", email).execute()

        if result.data:
            return result.data[0]

        return None

    except Exception as e:
        logger.error("Error getting user by email: %s", sanitize_for_logging(str(e)))
        return None


def get_user_by_email_ci(email: str) -> dict[str, Any] | None:
    """Get user by email, case-insensitively -- an EXACT match, not a
    substring/pattern search.

    get_user_by_email does an exact (case-sensitive) match, which misses a
    stored email that differs only in case from the one a caller normalizes
    to lowercase (e.g. a user who signed up as "Admin@Example.com" being
    looked up as "admin@example.com" -- src/routes/admin_staff.py's invite
    flow, which must find an existing account regardless of how its email
    was cased at signup rather than silently creating a duplicate invite).

    SECURITY: `.ilike()` sends its pattern straight to Postgres's ILIKE
    operator, where `%`/`_` are wildcards -- an unescaped `email` here would
    let `first_last@x.com` match `firstXlast@x.com` (`_` = "any one char"),
    returning (and letting a caller act on) a different person's account.
    `escape_ilike_pattern` neutralizes those, and the loop below is a second,
    independent exact-match check on the returned rows -- belt and braces.
    """
    try:
        client = get_supabase_client()

        result = (
            client.table("users").select("*").ilike("email", escape_ilike_pattern(email)).execute()
        )

        target = email.strip().lower()
        for row in result.data or []:
            if (row.get("email") or "").strip().lower() == target:
                return row

        return None

    except Exception as e:
        logger.error("Error getting user by email (ci): %s", sanitize_for_logging(str(e)))
        return None


def _atomic_add_credits_rpc(
    client,
    *,
    user_id: int,
    credits: float,
    transaction_type: str,
    description: str,
    payment_id: int | None,
    metadata: dict | None,
    request_id: str | None,
    created_by: str | None,
) -> dict | None:
    """Call the atomic_add_credits stored procedure.

    Returns the parsed JSONB result dict on a definitive outcome (a real grant
    or an idempotent no-op), or ``None`` when the RPC is unavailable/unusable so
    the caller falls back to the legacy read-modify-write path. Raises
    ``ValueError`` for business errors (e.g. user_not_found).
    """
    rpc_params = {
        "p_user_id": user_id,
        "p_credits": float(credits),
        "p_transaction_type": transaction_type,
        "p_description": description,
        "p_target": "purchased",
        "p_metadata": metadata or {},
    }
    if payment_id is not None:
        rpc_params["p_payment_id"] = payment_id
    if request_id:
        rpc_params["p_request_id"] = str(request_id)
    if created_by:
        rpc_params["p_created_by"] = created_by

    try:
        rpc_result = client.rpc("atomic_add_credits", rpc_params).execute()
    except Exception as rpc_exc:
        # RPC not deployed yet, or a transport error -- fall back to legacy path.
        logger.info(
            "atomic_add_credits RPC unavailable for user %s (%s), using legacy path.",
            sanitize_for_logging(str(user_id)),
            type(rpc_exc).__name__,
        )
        return None

    data = rpc_result.data
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return None

    if data.get("success") is True:
        return data

    error = data.get("error", "unknown_rpc_error")
    if error == "user_not_found":
        raise ValueError(f"User with ID {user_id} not found")
    # Other RPC-level errors -- fall back to the legacy path rather than losing the grant.
    logger.warning(
        "atomic_add_credits RPC error '%s' for user %s; falling back to legacy path.",
        error,
        sanitize_for_logging(str(user_id)),
    )
    return None


def add_credits_to_user(
    user_id: int,
    credits: float,
    transaction_type: str = "admin_credit",
    description: str = "Credits added",
    payment_id: int | None = None,
    metadata: dict | None = None,
    created_by: str | None = None,
    request_id: str | None = None,
) -> None:
    """
    Add credits to user account by user ID and log the transaction.
    For purchases, credits go to purchased_credits field.
    For other types, credits go to subscription_allowance field (or purchased_credits if not a subscription).

    Args:
        user_id: User ID
        credits: Amount of credits to add
        transaction_type: Type of transaction (trial, purchase, admin_credit, etc.)
        description: Description of the transaction
        payment_id: Optional payment ID if this is from a payment
        metadata: Optional metadata dictionary
        created_by: Optional identifier of who created the transaction (e.g. "admin:123")
        request_id: Optional UUID idempotency key. When supplied, the grant is
            applied at most once even under concurrent/duplicate delivery (e.g.
            Stripe webhook retries), enforced by the unique index on
            credit_transactions.request_id.
    """
    if credits <= 0:
        raise ValueError("Credits must be positive")

    try:
        from src.db.credit_transactions import log_credit_transaction

        client = get_supabase_client()

        # ---------------------------------------------------------------
        # ATOMIC PATH: atomic_add_credits RPC performs the balance update and the
        # ledger insert in one transaction under a row lock, and is idempotent on
        # request_id. Falls back to the legacy read-modify-write below when the
        # RPC isn't deployed yet.
        # ---------------------------------------------------------------
        atomic_result = _atomic_add_credits_rpc(
            client,
            user_id=user_id,
            credits=credits,
            transaction_type=transaction_type,
            description=description,
            payment_id=payment_id,
            metadata=metadata,
            request_id=request_id,
            created_by=created_by,
        )
        if atomic_result is not None:
            if atomic_result.get("idempotent"):
                logger.info(
                    "Idempotent skip: credit grant already applied (request_id=%s, user %s)",
                    sanitize_for_logging(str(request_id)),
                    sanitize_for_logging(str(user_id)),
                )
            else:
                logger.info(
                    "ATOMIC added %s credits to user %s. New balance: %s",
                    sanitize_for_logging(str(credits)),
                    sanitize_for_logging(str(user_id)),
                    sanitize_for_logging(str(atomic_result.get("new_balance"))),
                )
            if atomic_result.get("debt_settled_usd"):
                # The added credits paid an unpaid balance first (in the RPC).
                from src.services.billing.credit_holds import forget_debt_lookup

                forget_debt_lookup(user_id)
            invalidate_user_cache_by_id(user_id)
            return

        # ---------------------------------------------------------------
        # LEGACY PATH: non-atomic read-modify-write (pre-migration fallback).
        # request_id is still forwarded to the ledger insert so the unique index
        # rejects duplicates, though the balance update is not atomic with it.
        # ---------------------------------------------------------------
        # Get current balances
        user_result = (
            client.table("users")
            .select("subscription_allowance, purchased_credits")
            .eq("id", user_id)
            .execute()
        )

        try:
            user_data = safe_get_first(
                user_result, error_message=f"User with ID {user_id} not found", validate_keys=[]
            )
            allowance_before = safe_get_value(
                user_data, "subscription_allowance", default=0.0, expected_type=float
            )
            purchased_before = safe_get_value(
                user_data, "purchased_credits", default=0.0, expected_type=float
            )
            balance_before = allowance_before + purchased_before
        except (DatabaseResultError, KeyError, TypeError) as e:
            logger.error(f"Error getting user balance for user {user_id}: {e}")
            raise ValueError(f"Failed to get user balance: {e}")

        # Determine which field to update based on transaction type
        # Purchases go to purchased_credits, everything else uses current logic
        if transaction_type == "purchase":
            purchased_after = purchased_before + credits
            allowance_after = allowance_before
        else:
            purchased_after = purchased_before + credits
            allowance_after = allowance_before

        balance_after = allowance_after + purchased_after
        update_data = {
            "purchased_credits": purchased_after,
            "updated_at": datetime.now(UTC).isoformat(),
        }

        # Update user credits
        result = client.table("users").update(update_data).eq("id", user_id).execute()

        if not result.data:
            raise ValueError(f"User with ID {user_id} not found")

        # Log the transaction
        log_credit_transaction(
            user_id=user_id,
            amount=credits,
            transaction_type=transaction_type,
            description=description,
            balance_before=balance_before,
            balance_after=balance_after,
            payment_id=payment_id,
            metadata={
                **(metadata or {}),
                "allowance_before": allowance_before,
                "allowance_after": allowance_after,
                "purchased_before": purchased_before,
                "purchased_after": purchased_after,
            },
            created_by=created_by,
            request_id=request_id,
        )

        logger.info(
            "Added %s credits to user %s. Balance: %s → %s (allowance: %s → %s, purchased: %s → %s)",
            sanitize_for_logging(str(credits)),
            sanitize_for_logging(str(user_id)),
            sanitize_for_logging(str(balance_before)),
            sanitize_for_logging(str(balance_after)),
            sanitize_for_logging(str(allowance_before)),
            sanitize_for_logging(str(allowance_after)),
            sanitize_for_logging(str(purchased_before)),
            sanitize_for_logging(str(purchased_after)),
        )

        # Invalidate cache to ensure fresh credit balance on next get_user call
        invalidate_user_cache_by_id(user_id)

    except Exception as e:
        logger.error("Failed to add credits: %s", sanitize_for_logging(str(e)))
        raise RuntimeError(f"Failed to add credits: {e}")


def add_credits(api_key: str, credits: int) -> None:
    """Legacy function for backward compatibility"""
    user = get_user(api_key)
    if not user:
        raise ValueError("User with this API key not found")

    add_credits_to_user(
        user_id=user["id"],
        credits=credits,
        transaction_type="admin_credit",
        description="Legacy credit addition",
    )
    # Invalidate cache to ensure fresh credit balance on next get_user call
    invalidate_user_cache(api_key)


def log_api_usage_transaction(
    api_key: str,
    cost: float,
    description: str = "API usage",
    metadata: dict | None = None,
    is_trial: bool = False,
) -> None:
    """
    Log API usage transaction (for both trial and non-trial users)
    For trial users, logs with $0 cost. For non-trial users, deducts credits and logs transaction.

    Args:
        api_key: User's API key
        cost: Cost of the API call (will be 0 for trial users)
        description: Description of the usage
        metadata: Optional metadata (model used, tokens, etc.)
        is_trial: Whether user is on trial (if True, cost should be 0 and no credits deducted)
    """
    try:
        from src.db.credit_transactions import TransactionType, log_credit_transaction

        user = get_user(api_key)
        if not user:
            logger.warning(
                "User with API key %s not found for transaction logging",
                mask_api_key_for_logging(api_key),
            )
            return

        user_id = user["id"]
        balance_before = float(user.get("subscription_allowance", 0) or 0) + float(
            user.get("purchased_credits", 0) or 0
        )
        balance_after = balance_before - cost if not is_trial else balance_before

        # Log the transaction (negative amount for usage)
        transaction_result = log_credit_transaction(
            user_id=user_id,
            amount=-cost,  # Negative for API usage
            transaction_type=TransactionType.API_USAGE,
            description=description,
            balance_before=balance_before,
            balance_after=balance_after,
            metadata={
                **(metadata or {}),
                "is_trial": is_trial,
            },
        )

        if not transaction_result:
            logger.error(
                f"Failed to log API usage transaction for user {user_id}. "
                f"Cost: ${cost}, Is Trial: {is_trial}"
            )
        else:
            logger.info(
                f"Logged API usage transaction for user {user_id}. "
                f"Cost: ${cost}, Is Trial: {is_trial}, Transaction ID: {transaction_result.get('id', 'unknown')}"
            )

    except Exception as e:
        logger.error(f"Failed to log API usage transaction: {e}", exc_info=True)


LEDGER_UNIT = Decimal("0.00000001")  # numeric(14,8) in credit_transactions / users balances


def _charge_delivered_with_debt(
    allow_debt: bool,
    user_id: int,
    amount: float,
    description: str,
    metadata: dict | None,
    request_id: str | None,
) -> bool:
    """For a charge made after the response was delivered (``allow_debt``)
    that the balance cannot cover: charge min(amount, balance) and record the
    rest as an unpaid balance, atomically and idempotently on request_id
    (supabase function charge_with_debt). True when that was done; False --
    and the charge is refused as before -- when CREDIT_DEBT_ENABLED is off,
    the request has no UUID request_id, or the call failed."""
    from src.services.billing import credit_holds

    if not allow_debt or not credit_holds.debt_enabled():
        return False
    try:
        key = str(uuid.UUID(str(request_id))) if request_id else None
    except (TypeError, ValueError, AttributeError):
        key = None
    if key is None:
        return False
    from src.db.credit_holds import charge_with_debt
    from src.db.credit_transactions import TransactionType

    try:
        result = charge_with_debt(
            user_id, amount, TransactionType.API_USAGE, description, metadata, key
        )
    except Exception as e:  # noqa: BLE001 - fall back to the refusal
        logger.error("charge_with_debt failed for user %s: %s", user_id, e)
        return False
    debt = float(result.get("debt_usd") or 0)
    if debt > 0:
        credit_holds.note_unpaid_debt(user_id)
    logger.warning(
        "Delivered request charged beyond the balance for user %s: charged=%s, unpaid=%.8f",
        sanitize_for_logging(str(user_id)),
        sanitize_for_logging(str(result.get("charged_usd"))),
        debt,
    )
    return True


_SHORTFALL_RPC_ERRORS = (
    "insufficient_credits",
    "insufficient_allowance",
    "insufficient_purchased_credits",
)


def _report_unbilled_shortfall(user_id: int, requested: float, charged: float, reason: str) -> None:
    """Loud record of usage that was delivered but could not be charged in full."""
    shortfall = max(0.0, float(requested) - float(charged))
    logger.error(
        "UNBILLED_SHORTFALL: delivered request for user %s charged %.8f of %.8f "
        "(unbilled %.8f, %s)",
        sanitize_for_logging(str(user_id)),
        float(charged),
        float(requested),
        shortfall,
        reason,
    )
    try:
        import sentry_sdk

        sentry_sdk.capture_message(
            "Delivered usage charged beyond the account balance",
            level="error",
            extras={
                "user_id": user_id,
                "requested_usd": float(requested),
                "charged_usd": float(charged),
                "unbilled_usd": shortfall,
                "reason": reason,
            },
        )
    except Exception:  # noqa: BLE001 - alerting must never break billing
        pass


def _charge_delivered_drain(
    client,
    user_id: int,
    amount: float,
    description: str,
    metadata: dict | None,
    request_id: str | None,
) -> bool:
    """For a charge made after the response was delivered (``allow_debt``)
    that the balance cannot cover while CREDIT_DEBT_ENABLED is off: charge
    everything the balance holds (allowance first, then purchased credits),
    through the same atomic RPC, so the account is left at zero and the
    pre-request credit check refuses its next paid request until credits are
    added. The part that could not be charged is reported (log + Sentry).

    True when a partial charge was recorded; False when nothing could be
    charged (empty balance, or the RPC kept refusing) -- the caller then
    refuses the charge as before, after the shortfall was reported."""
    for _attempt in range(2):
        try:
            with track_database_query(table="users", operation="select"):
                row = (
                    client.table("users")
                    .select("subscription_allowance, purchased_credits")
                    .eq("id", user_id)
                    .execute()
                )
            data = (row.data or [{}])[0]
            allowance = Decimal(repr(float(data.get("subscription_allowance") or 0)))
            purchased = Decimal(repr(float(data.get("purchased_credits") or 0)))
        except Exception as e:  # noqa: BLE001
            logger.error("Balance read for shortfall charge failed for user %s: %s", user_id, e)
            break
        allowance = max(Decimal(0), allowance.quantize(LEDGER_UNIT, rounding=ROUND_FLOOR))
        purchased = max(Decimal(0), purchased.quantize(LEDGER_UNIT, rounding=ROUND_FLOOR))
        requested = Decimal(repr(float(amount))).quantize(LEDGER_UNIT, rounding=ROUND_CEILING)
        charge = min(allowance + purchased, requested)
        if charge <= 0:
            break
        from_allowance = min(allowance, charge)
        from_purchased = charge - from_allowance
        from src.db.credit_transactions import TransactionType

        rpc_params = {
            "p_user_id": user_id,
            "p_tokens_amount": float(charge),
            "p_from_allowance": float(from_allowance),
            "p_from_purchased": float(from_purchased),
            "p_transaction_type": TransactionType.API_USAGE,
            "p_description": description,
            "p_metadata": {
                **(metadata or {}),
                "requested_usd": str(requested),
                "charged_usd": str(charge),
                "unbilled_usd": str(requested - charge),
                "balance_drained": True,
            },
        }
        if request_id:
            rpc_params["p_request_id"] = str(request_id)
        try:
            with track_database_query(table="users", operation="rpc_atomic_deduct"):
                result = client.rpc("atomic_deduct_credits", rpc_params).execute()
        except Exception as e:  # noqa: BLE001
            logger.error("Shortfall charge RPC failed for user %s: %s", user_id, e)
            break
        payload = result.data
        if isinstance(payload, list) and payload:
            payload = payload[0]
        if isinstance(payload, dict) and payload.get("success") is True:
            _report_unbilled_shortfall(user_id, float(requested), float(charge), "balance_drained")
            return True
        error = payload.get("error") if isinstance(payload, dict) else None
        if error not in _SHORTFALL_RPC_ERRORS:
            logger.error("Shortfall charge refused for user %s: %s", user_id, error)
            break
        # The balance moved between the read and the charge: read it again.
    _report_unbilled_shortfall(user_id, float(amount), 0.0, "nothing_chargeable")
    return False


def quantize_cost_up(cost: float) -> Decimal:
    """Round a positive cost UP to the smallest representable ledger unit (1e-8).

    Float noise above the unit is trimmed first (12 significant decimals) so
    0.1+0.2 does not ceil to an extra unit; anything genuinely below the unit
    becomes one unit instead of being dropped.
    """
    if cost <= 0:
        return Decimal(0)
    d = Decimal(repr(float(cost))).quantize(Decimal("1e-12"))
    if d <= 0:
        return LEDGER_UNIT
    return d.quantize(LEDGER_UNIT, rounding=ROUND_CEILING)


def deduct_credits(
    api_key: str,
    tokens: float,
    description: str = "API usage",
    metadata: dict | None = None,
    request_id: str | None = None,
    allow_debt: bool = False,
) -> None:
    """
    Deduct credits from user account by API key and log the transaction.
    Deducts from subscription_allowance first, then purchased_credits.

    ``allow_debt`` is passed for a charge made after the response was
    produced (the provider has already been paid). With it, a delivered
    request is never left unbilled: a balance too small for the charge is
    charged in full and, with CREDIT_DEBT_ENABLED on, the rest recorded as an
    unpaid balance (supabase function charge_with_debt); with it off, the
    balance is drained to zero (so the next paid request is refused) and the
    unbilled rest reported. A daily usage limit crossed by the delivered
    request is charged too; the pre-inference gate refuses the next one.

    If a request_id is provided and a transaction with that request_id already
    exists, the deduction is skipped (idempotent behavior to prevent double-charging).

    Args:
        api_key: User's API key
        tokens: Amount of credits to deduct
        description: Description of the usage
        metadata: Optional metadata (model used, tokens, etc.)
        request_id: Optional UUID idempotency key to prevent duplicate deductions
    """
    # Allow very small amounts but not exactly 0 or negative
    if tokens < 0:
        raise ValueError("Credits cannot be negative")

    # Exactly zero cost (e.g. free models) has nothing to deduct. Anything above
    # zero is charged: sub-precision costs round UP to the ledger unit so cheap
    # requests are never free.
    if tokens == 0:
        logger.info("Skipping credit deduction for zero-cost request")
        return
    tokens = float(quantize_cost_up(tokens))
    # Discount credits drawn for this request (see below);
    # stays 0 -- and is never touched -- while the discount is disabled.
    discount_applied = Decimal(0)
    discount_key = None

    try:
        from src.db.credit_transactions import (
            TransactionType,
            get_transaction_by_request_id,
            log_credit_transaction,
        )
        from src.services.daily_usage_limiter import (
            DailyUsageLimitExceeded,
            enforce_daily_usage_limit,
        )

        # IDEMPOTENCY CHECK: If a request_id is provided, check for existing transaction.
        # This prevents double-charging on HTTP retries or timeouts.
        #
        # NOTE: This is a best-effort application-level check (defense-in-depth).
        # A TOCTOU race exists: two concurrent requests could both pass this check
        # before either writes the transaction record. The true idempotency guard is
        # the database unique index on credit_transactions.request_id, which will
        # reject the second insert. The upcoming atomic_deduct_credits stored
        # procedure (PR #1148) will provide full atomic idempotency by combining
        # the check-and-deduct into a single database round-trip.
        if request_id:
            existing = get_transaction_by_request_id(request_id)
            if existing:
                logger.info(
                    "Idempotent skip: transaction already exists for request_id=%s "
                    "(transaction_id=%s, amount=%s). Skipping duplicate deduction.",
                    request_id,
                    existing.get("id"),
                    existing.get("amount"),
                )
                return

        client = get_supabase_client()

        # CRITICAL FIX: Bypass cache and fetch fresh balance from database
        # This prevents race conditions from stale cached balance data
        # Use proper API key lookup to support both api_keys_new and legacy users.api_key

        # api_keys_new by key_hash first, then (behind the fallback flag) the
        # legacy users.api_key column.
        with track_database_query(table="api_keys_new", operation="select"):
            resolved_user_id, resolved_key_id = resolve_key_owner(client, api_key)

        if resolved_user_id is None:
            raise ValueError("User with API key not found")

        # The charging key's id goes on the ledger row: per-key spending caps
        # (src/services/billing/key_spend_limit.py) sum api_usage rows by it.
        # Same lookup as before, so no extra query.
        if isinstance(resolved_key_id, int) and "api_key_id" not in (metadata or {}):
            metadata = {**(metadata or {}), "api_key_id": resolved_key_id}

        with track_database_query(table="users", operation="select"):
            user_lookup = (
                client.table("users")
                .select("id, subscription_allowance, purchased_credits, tier")
                .eq("id", resolved_user_id)
                .execute()
            )

        if not user_lookup.data:
            raise ValueError("User with API key not found")

        user_id = user_lookup.data[0]["id"]

        # ADMIN BYPASS: Admin tier users don't consume credits
        try:
            from src.db.plans import is_admin_tier_user

            if is_admin_tier_user(user_id):
                logger.info(
                    f"Admin tier user {user_id} - skipping credit deduction of ${tokens:.6f}"
                )
                # Not billed, so a discount hold the pre-check placed is never
                # settled: free it (no-op unless discount credits apply here;
                # never raises).
                from src.services.billing.credit_holds import release_hold
                from src.services.discount_credits.billing import release_for_request

                release_for_request(user_id, request_id or (metadata or {}).get("request_id"))
                release_hold(user_id, request_id or (metadata or {}).get("request_id"))
                return
        except Exception as e:
            logger.warning(f"Error checking admin tier status for credit deduction: {e}")

        # DISCOUNT CREDITS (src/services/discount_credits/billing.py).
        # discount_enabled_for() is a config read: with
        # VAULT_DISCOUNT_BILLING_ENABLED off, or for an account outside the
        # pilot list, nothing below runs and billing is unchanged. Otherwise
        # d x cost is drawn from
        # the account's discount credits balance first -- row-locked and
        # idempotent on this same request_id, so a retry draws nothing new --
        # and only the rest is charged to the paid balance. Any discount error
        # charges full price.
        from src.services.discount_credits.billing import discount_enabled_for

        if discount_enabled_for(user_id):
            from src.services.discount_credits.billing import (
                apply_for_request,
                reverse_for_request,
            )

            discount_key = request_id or (metadata or {}).get("request_id")
            cost_list = Decimal(repr(tokens)).quantize(LEDGER_UNIT)
            discount_applied = apply_for_request(
                user_id,
                cost_list,
                discount_key,
                {
                    "cost_list_usd": str(cost_list),
                    "model": (metadata or {}).get("model"),
                    "description": description[:200],
                },
            )
            charged = cost_list - discount_applied
            if charged <= 0:
                # Unreachable (d is capped below 1), and never allowed: every
                # billed request writes its credit row and passes the daily
                # limit. Charge full price instead.
                reverse_for_request(discount_key)
                discount_applied = Decimal(0)
                charged = cost_list
            metadata = {
                **(metadata or {}),
                "cost_list_usd": str(cost_list),
                "discount_usd": str(discount_applied),
                "charged_usd": str(charged),
            }
            tokens = float(charged)

        # CHECK DAILY USAGE LIMIT (NEW - 2026-01-05)
        # Enforce $1/day usage limit for all users (except admins who already bypassed above)
        # NOTE: Known race condition - concurrent requests may bypass limit by reading
        # before either writes. This is acceptable as:
        # 1. Fail-safe design (availability > strict enforcement)
        # 2. Optimistic lock below prevents balance corruption
        # 3. Most abuse is sequential, not concurrent
        # 4. Over-limit is tracked and can be flagged for review
        # Future: Consider advisory locks or atomic daily usage table for strict enforcement
        try:
            enforce_daily_usage_limit(user_id, tokens)
        except DailyUsageLimitExceeded as e:
            if allow_debt:
                # The response was already delivered: refusing now would only
                # lose the charge. Charge it; the pre-inference daily-limit
                # gate (check_daily_limit_preflight) refuses the next request.
                logger.warning(
                    "Daily usage limit exceeded by a delivered request for user %s; "
                    "charging it and blocking further requests: %s",
                    user_id,
                    e,
                )
            else:
                logger.warning(f"Daily usage limit exceeded for user {user_id}: {e}")
                raise ValueError(str(e)) from e

        # Get current balances
        allowance_before = float(user_lookup.data[0].get("subscription_allowance") or 0)
        purchased_before = float(user_lookup.data[0].get("purchased_credits") or 0)
        balance_before = allowance_before + purchased_before

        # Soft pre-check: log if balance appears insufficient.
        # The atomic stored procedure re-checks under a FOR UPDATE lock, so this
        # Python-side read is subject to TOCTOU and is only informational.
        # The legacy fallback path performs its own hard check below.
        if balance_before < tokens:
            logger.debug(
                "Pre-check: balance appears insufficient for user %s: "
                "balance=%.6f, required=%.6f (will be re-verified atomically)",
                user_id,
                balance_before,
                tokens,
            )

        # Calculate deduction breakdown: deduct from allowance first, then purchased
        from_allowance = min(allowance_before, tokens)
        from_purchased = tokens - from_allowance

        # The request_id the atomic RPC records on the credit_transactions row
        # (its unique idempotency key) comes from metadata, as it always has;
        # the `request_id` parameter (the early idempotency check above and
        # the discount key) is left as the caller passed it.
        rpc_request_id = (metadata or {}).get("request_id")

        # ===================================================================
        # ATOMIC PATH: Try stored procedure first (single-transaction guarantee)
        # The atomic_deduct_credits RPC updates the user balance AND inserts the
        # credit_transactions record in a single PostgreSQL transaction. If either
        # fails, both are rolled back -- no more "vanishing money" bug.
        # ===================================================================
        used_atomic_path = False
        try:
            rpc_params = {
                "p_user_id": user_id,
                "p_tokens_amount": float(tokens),
                "p_from_allowance": float(from_allowance),
                "p_from_purchased": float(from_purchased),
                "p_transaction_type": TransactionType.API_USAGE,
                "p_description": description,
                "p_metadata": metadata or {},
            }
            if rpc_request_id:
                rpc_params["p_request_id"] = str(rpc_request_id)

            with track_database_query(table="users", operation="rpc_atomic_deduct"):
                rpc_result = client.rpc("atomic_deduct_credits", rpc_params).execute()

            if rpc_result.data is not None:
                # RPC returned a result -- parse the JSONB response
                result_data = rpc_result.data
                # Supabase may return the JSONB directly as a dict or as a single-element list
                if isinstance(result_data, list) and len(result_data) > 0:
                    result_data = result_data[0]

                if isinstance(result_data, dict) and result_data.get("success") is True:
                    used_atomic_path = True
                    transaction_id = result_data.get("transaction_id", "unknown")
                    new_allowance = float(result_data.get("new_allowance", 0))
                    new_purchased = float(result_data.get("new_purchased", 0))
                    new_balance = float(result_data.get("new_balance", 0))

                    # Invalidate in-memory cache so next get_user() reflects the new balance
                    invalidate_user_cache(api_key)

                    logger.info(
                        "ATOMIC deducted $%s from user %s. Balance: $%s → $%s "
                        "(allowance: $%s → $%s, purchased: $%s → $%s). Transaction: %s",
                        sanitize_for_logging(f"{tokens:.6f}"),
                        sanitize_for_logging(str(user_id)),
                        sanitize_for_logging(f"{balance_before:.6f}"),
                        sanitize_for_logging(f"{new_balance:.6f}"),
                        sanitize_for_logging(f"{allowance_before:.6f}"),
                        sanitize_for_logging(f"{new_allowance:.6f}"),
                        sanitize_for_logging(f"{purchased_before:.6f}"),
                        sanitize_for_logging(f"{new_purchased:.6f}"),
                        transaction_id,
                    )
                elif isinstance(result_data, dict):
                    # RPC returned an error result (e.g. insufficient_credits, concurrent mod)
                    rpc_error = result_data.get("error", "unknown_rpc_error")
                    if rpc_error in _SHORTFALL_RPC_ERRORS and _charge_delivered_with_debt(
                        allow_debt,
                        user_id,
                        tokens,
                        description,
                        metadata,
                        rpc_request_id,
                    ):
                        # Charged what the balance held; the rest is an unpaid
                        # balance (see _charge_delivered_with_debt).
                        invalidate_user_cache(api_key)
                        return
                    if (
                        rpc_error in _SHORTFALL_RPC_ERRORS
                        and allow_debt
                        and _charge_delivered_drain(
                            client,
                            user_id,
                            tokens,
                            description,
                            metadata,
                            rpc_request_id,
                        )
                    ):
                        # Unpaid balances are off: the balance was charged in
                        # full (left at zero, so the next paid request is
                        # refused) and the unbilled rest reported.
                        invalidate_user_cache(api_key)
                        return
                    if rpc_error == "insufficient_credits":
                        rpc_balance = result_data.get("new_balance")
                        balance_rounded = (
                            round(float(rpc_balance), 2)
                            if rpc_balance is not None
                            else round(balance_before, 2)
                        )
                        required_rounded = round(tokens, 2)
                        raise ValueError(
                            f"Insufficient credits. Current balance: ~${balance_rounded:.2f}, "
                            f"Required: ~${required_rounded:.2f}. Please add credits to continue."
                        )
                    elif rpc_error == "user_not_found":
                        raise ValueError("User with API key not found")
                    elif rpc_error in (
                        "insufficient_allowance",
                        "insufficient_purchased_credits",
                    ):
                        # Component-level balance check failed -- the RPC has
                        # precise knowledge of allowance vs purchased breakdown,
                        # so we must honour its verdict rather than falling back
                        # to the legacy path which could compute a different split.
                        rpc_balance = result_data.get("new_balance")
                        balance_rounded = (
                            round(float(rpc_balance), 2)
                            if rpc_balance is not None
                            else round(balance_before, 2)
                        )
                        required_rounded = round(tokens, 2)
                        logger.warning(
                            "Atomic deduct RPC component check failed ('%s') for user %s. "
                            "Balance: $%.2f, Required: $%.2f",
                            rpc_error,
                            sanitize_for_logging(str(user_id)),
                            balance_rounded,
                            required_rounded,
                        )
                        raise ValueError(
                            f"Insufficient credits ({rpc_error.replace('_', ' ')}). "
                            f"Current balance: ~${balance_rounded:.2f}, "
                            f"Required: ~${required_rounded:.2f}. Please add credits to continue."
                        )
                    else:
                        # Other RPC-level errors (e.g. unexpected DB constraint
                        # violations) -- fall through to legacy path
                        logger.warning(
                            "Atomic deduct RPC returned error '%s' for user %s, "
                            "falling back to legacy two-call path.",
                            rpc_error,
                            sanitize_for_logging(str(user_id)),
                        )
                else:
                    # Unexpected response format -- fall through to legacy path
                    logger.warning(
                        "Atomic deduct RPC returned unexpected format for user %s: %s, "
                        "falling back to legacy two-call path.",
                        sanitize_for_logging(str(user_id)),
                        type(result_data).__name__,
                    )

        except ValueError:
            # Re-raise ValueError (insufficient credits, user not found) -- these are business errors
            raise
        except Exception as rpc_exc:
            # RPC not available (function doesn't exist, network error, etc.)
            # This is expected before the migration is deployed.
            logger.info(
                "Atomic deduct RPC unavailable for user %s (%s: %s), "
                "using legacy two-call path.",
                sanitize_for_logging(str(user_id)),
                type(rpc_exc).__name__,
                sanitize_for_logging(str(rpc_exc)[:200]),
            )

        # ===================================================================
        # LEGACY PATH: Two separate calls (backwards compatibility / fallback)
        # Used when atomic_deduct_credits RPC is not yet deployed or fails.
        # ===================================================================
        if not used_atomic_path:
            # Hard check for the legacy path: no atomic lock protects us here,
            # so we must reject early if the balance is insufficient.
            if balance_before < tokens:
                logger.warning(
                    "Insufficient credits for user %s: balance=%.6f, required=%.6f",
                    user_id,
                    balance_before,
                    tokens,
                )
                raise ValueError("Insufficient credits. Please add credits to continue.")

            allowance_after = allowance_before - from_allowance
            purchased_after = purchased_before - from_purchased
            balance_after = allowance_after + purchased_after

            # Use optimistic locking on both fields: update only if neither has changed
            # This prevents race conditions where multiple requests deduct simultaneously
            with track_database_query(table="users", operation="update"):
                result = (
                    client.table("users")
                    .update(
                        {
                            "subscription_allowance": allowance_after,
                            "purchased_credits": purchased_after,
                            "updated_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    .eq("id", user_id)
                    .eq("subscription_allowance", allowance_before)  # Optimistic lock
                    .eq("purchased_credits", purchased_before)  # Optimistic lock
                    .execute()
                )

            if not result.data:
                # Balance changed between our read and update (concurrent modification)
                # Fetch current balance and fail with accurate error
                with track_database_query(table="users", operation="select"):
                    current = (
                        client.table("users")
                        .select("subscription_allowance, purchased_credits")
                        .eq("id", user_id)
                        .execute()
                    )

                if current.data and len(current.data) > 0:
                    current_allowance = float(current.data[0].get("subscription_allowance") or 0)
                    current_purchased = float(current.data[0].get("purchased_credits") or 0)
                    current_balance = current_allowance + current_purchased
                else:
                    current_balance = "unknown"

                # SECURITY: Log details server-side, keep ValueError generic
                logger.warning(
                    "Failed to update balance due to concurrent modification for user %s: "
                    "current_balance=%s, required=%.6f",
                    user_id,
                    (
                        round(current_balance, 2)
                        if isinstance(current_balance, (int, float))
                        else current_balance
                    ),
                    tokens,
                )
                raise ValueError(
                    "Failed to update balance due to concurrent modification. Please retry."
                )

            # Log the transaction with breakdown (negative amount for deduction)
            transaction_metadata = {
                **(metadata or {}),
                "from_allowance": from_allowance,
                "from_purchased": from_purchased,
                "allowance_before": allowance_before,
                "allowance_after": allowance_after,
                "purchased_before": purchased_before,
                "purchased_after": purchased_after,
            }

            transaction_result = log_credit_transaction(
                user_id=user_id,
                amount=-tokens,  # Negative for deduction
                transaction_type=TransactionType.API_USAGE,
                description=description,
                balance_before=balance_before,
                balance_after=balance_after,
                metadata=transaction_metadata,
            )

            if not transaction_result:
                # CRITICAL FIX: Roll back balance instead of silently losing the audit trail.
                # Previously this just logged and continued, leaving credits deducted
                # with no transaction record ("vanishing money" bug — Delta P0-2).
                logger.error(
                    f"LEGACY: Transaction log failed for user {user_id}. "
                    f"Rolling back balance. Amount: -${tokens:.6f}"
                )
                rollback_failed = False
                try:
                    (
                        client.table("users")
                        .update(
                            {
                                "subscription_allowance": allowance_before,
                                "purchased_credits": purchased_before,
                                "updated_at": datetime.now(UTC).isoformat(),
                            }
                        )
                        .eq("id", user_id)
                        .execute()
                    )
                    logger.info(f"Balance rolled back for user {user_id}")
                except Exception as rollback_err:
                    rollback_failed = True
                    logger.critical(
                        f"CRITICAL: Balance rollback ALSO failed for user {user_id}. "
                        f"Credits deducted without audit log. Amount: ${tokens:.6f}. "
                        f"Manual reconciliation required. Rollback error: {rollback_err}"
                    )
                    raise RuntimeError(
                        "Credit deduction failed AND rollback failed — "
                        "manual reconciliation required. Do NOT retry."
                    ) from rollback_err
                if not rollback_failed:
                    raise RuntimeError(
                        "Credit deduction rolled back — "
                        "transaction logging failed. Please retry."
                    )
            else:
                logger.info(
                    "LEGACY deducted $%s from user %s. Balance: $%s → $%s "
                    "(allowance: $%s → $%s, purchased: $%s → $%s). Transaction logged: %s",
                    sanitize_for_logging(f"{tokens:.6f}"),
                    sanitize_for_logging(str(user_id)),
                    sanitize_for_logging(f"{balance_before:.6f}"),
                    sanitize_for_logging(f"{balance_after:.6f}"),
                    sanitize_for_logging(f"{allowance_before:.6f}"),
                    sanitize_for_logging(f"{allowance_after:.6f}"),
                    sanitize_for_logging(f"{purchased_before:.6f}"),
                    sanitize_for_logging(f"{purchased_after:.6f}"),
                    transaction_result.get("id", "unknown"),
                )

        # Invalidate cache to ensure fresh credit balance on next get_user call
        invalidate_user_cache(api_key)

    except Exception as e:
        logger.error("Failed to deduct credits: %s", sanitize_for_logging(str(e)), exc_info=True)
        if discount_applied > 0 and isinstance(e, ValueError):
            # The charge was refused (insufficient credits, daily limit), so
            # nothing was deducted: put the discount back. A transient failure
            # keeps it -- a retry with the same request_id reuses it, charging
            # the same (cost - discount) exactly once.
            from src.services.discount_credits.billing import reverse_for_request

            reverse_for_request(discount_key)
        # Wrap exceptions in RuntimeError for consistency with test expectations
        if isinstance(e, RuntimeError):
            raise
        raise RuntimeError(f"Failed to deduct credits: {e}") from e


def reset_subscription_allowance(user_id: int, allowance_amount: float, tier: str) -> bool:
    """
    Reset subscription allowance on subscription creation or renewal.
    Old allowance is forfeited (no carry-over).

    Args:
        user_id: User ID
        allowance_amount: New allowance amount based on tier
        tier: User's subscription tier

    Returns:
        True if successful, False otherwise
    """
    try:
        from src.db.credit_transactions import TransactionType, log_credit_transaction

        client = get_supabase_client()
        now = datetime.now(UTC).isoformat()

        # Get current allowance (will be forfeited)
        user_result = (
            client.table("users")
            .select("subscription_allowance, purchased_credits")
            .eq("id", user_id)
            .execute()
        )

        if not user_result.data:
            logger.error(f"User {user_id} not found for allowance reset")
            return False

        old_allowance = float(user_result.data[0].get("subscription_allowance") or 0)
        purchased = float(user_result.data[0].get("purchased_credits") or 0)

        # Reset allowance to new amount
        result = (
            client.table("users")
            .update(
                {
                    "subscription_allowance": allowance_amount,
                    "allowance_reset_date": now,
                    "updated_at": now,
                }
            )
            .eq("id", user_id)
            .execute()
        )

        if not result.data:
            logger.error(f"Failed to reset allowance for user {user_id}")
            return False

        # Log the transaction
        log_credit_transaction(
            user_id=user_id,
            amount=allowance_amount,  # Positive amount for reset
            transaction_type=TransactionType.SUBSCRIPTION_RENEWAL,
            description=f"Monthly allowance reset - {tier.upper()} tier (${allowance_amount})",
            balance_before=old_allowance + purchased,
            balance_after=allowance_amount + purchased,
            metadata={
                "tier": tier,
                "forfeited_allowance": old_allowance,
                "new_allowance": allowance_amount,
                "purchased_credits_unchanged": purchased,
            },
        )

        # Invalidate cache
        invalidate_user_cache_by_id(user_id)

        logger.info(
            f"Reset allowance for user {user_id}: ${old_allowance} -> ${allowance_amount} ({tier} tier)"
        )
        return True

    except Exception as e:
        logger.error(
            f"Failed to reset subscription allowance for user {user_id}: {e}", exc_info=True
        )
        return False


def forfeit_subscription_allowance(
    user_id: int,
    raise_on_error: bool = False,
    effective_date: str | None = None,
    cancellation_context: str | None = None,
) -> dict[str, float]:
    """
    Forfeit remaining subscription allowance on cancellation.

    Credit handling on cancellation:
    - subscription_allowance -> SET TO 0 (forfeited, these are monthly tier credits)
    - purchased_credits -> KEPT (these were paid for separately)

    Args:
        user_id: User ID
        raise_on_error: If True, raises exception on database errors instead of returning empty dict.
        effective_date: ISO timestamp of when the cancellation takes effect (e.g. period end date).
        cancellation_context: Human-readable context for the cancellation trigger
            (e.g. "immediate_cancellation", "period_end_webhook", "subscription_deleted_webhook").

    Returns:
        Dict with forfeiture details:
            - forfeited_allowance: Amount of subscription allowance that was zeroed out
            - retained_purchased_credits: Amount of purchased credits preserved
        Returns {"forfeited_allowance": 0.0, "retained_purchased_credits": 0.0} on error
        if raise_on_error is False.

    Raises:
        RuntimeError: If raise_on_error is True and database operation fails
    """
    empty_result = {"forfeited_allowance": 0.0, "retained_purchased_credits": 0.0}

    try:
        from src.db.credit_transactions import TransactionType, log_credit_transaction

        client = get_supabase_client()
        now = datetime.now(UTC).isoformat()

        # Get current balances
        user_result = (
            client.table("users")
            .select("subscription_allowance, purchased_credits")
            .eq("id", user_id)
            .execute()
        )

        if not user_result.data:
            error_msg = f"User {user_id} not found for allowance forfeiture"
            logger.error(error_msg)
            if raise_on_error:
                raise RuntimeError(error_msg)
            return empty_result

        forfeited_amount = float(user_result.data[0].get("subscription_allowance") or 0)
        purchased = float(user_result.data[0].get("purchased_credits") or 0)

        result = {
            "forfeited_allowance": forfeited_amount,
            "retained_purchased_credits": purchased,
        }

        if forfeited_amount > 0:
            # Set subscription_allowance to 0; purchased_credits are intentionally untouched
            update_result = (
                client.table("users")
                .update(
                    {
                        "subscription_allowance": 0,
                        "updated_at": now,
                    }
                )
                .eq("id", user_id)
                .execute()
            )

            # Check if update succeeded
            if not update_result.data:
                error_msg = f"Failed to update subscription_allowance to 0 for user {user_id}"
                logger.error(error_msg)
                if raise_on_error:
                    raise RuntimeError(error_msg)
                return empty_result

            # Build rich metadata for audit trail
            transaction_metadata = {
                "forfeited_allowance": forfeited_amount,
                "retained_purchased_credits": purchased,
                "effective_date": effective_date or now,
                "cancellation_context": cancellation_context or "unspecified",
            }

            # Log forfeiture transaction
            log_credit_transaction(
                user_id=user_id,
                amount=-forfeited_amount,
                transaction_type=TransactionType.SUBSCRIPTION_CANCELLATION,
                description=(
                    f"Subscription allowance forfeited on cancellation "
                    f"(${forfeited_amount:.2f} forfeited, "
                    f"${purchased:.2f} purchased credits retained)"
                ),
                balance_before=forfeited_amount + purchased,
                balance_after=purchased,
                metadata=transaction_metadata,
            )

            # Invalidate cache
            invalidate_user_cache_by_id(user_id)

            logger.info(
                f"Forfeited ${forfeited_amount:.2f} subscription allowance for user {user_id} "
                f"(purchased credits ${purchased:.2f} retained, "
                f"context={cancellation_context or 'unspecified'}, "
                f"effective_date={effective_date or now})"
            )
        else:
            logger.info(
                f"No subscription allowance to forfeit for user {user_id} "
                f"(purchased credits ${purchased:.2f} retained)"
            )

        return result

    except Exception as e:
        logger.error(
            f"Failed to forfeit subscription allowance for user {user_id}: {e}",
            exc_info=True,
        )
        if raise_on_error:
            raise RuntimeError(
                f"Failed to forfeit subscription allowance for user {user_id}: {e}"
            ) from e
        return empty_result


def get_all_users() -> list[dict[str, Any]]:
    try:
        client = get_supabase_client()
        result = client.table("users").select("*").execute()
        return result.data

    except Exception as e:
        logger.error("Error getting all users: %s", sanitize_for_logging(str(e)))
        return []


def delete_user(api_key: str) -> None:
    try:
        client = get_supabase_client()
        user_id = resolve_user_id(client, api_key)
        if user_id is None:
            raise ValueError("User with this API key not found")
        result = client.table("users").delete().eq("id", user_id).execute()

        if not result.data:
            raise ValueError("User with this API key not found")

    except Exception as e:
        logger.error("Failed to delete user: %s", sanitize_for_logging(str(e)))
        raise RuntimeError(f"Failed to delete user: {e}")


def get_user_count() -> int:
    try:
        client = get_supabase_client()
        result = client.table("users").select("*", count="exact").execute()
        return result.count or 0

    except Exception as e:
        logger.error("Error getting user count: %s", sanitize_for_logging(str(e)))
        return 0


def record_usage(
    user_id: int,
    api_key: str,
    model: str,
    tokens_used: int,
    cost: float = 0.0,
    latency_ms: int = None,
) -> None:
    """
    Record usage in the usage_records table.
    Note: latency_ms is accepted for backward compatibility but not stored (column doesn't exist in DB).
    Use activity_log for detailed metrics including latency and gateway info.

    Security (gatewayz-backend#2258, threat model L9): the `api_key` parameter is kept
    for call-site compatibility but is never persisted. Only `api_key_id` (resolved
    here from the key string) and `api_key_last4` are written. The plaintext
    api_key column no longer exists (dropped by
    supabase/migrations/20260910190000_drop_usage_records_api_key.sql), so it must
    not appear in the insert payload at all.
    """
    try:
        client = get_supabase_client()

        # Ensure timestamp is timezone-aware
        timestamp = datetime.now(UTC).replace(tzinfo=UTC).isoformat()

        api_key_id = None
        if api_key:
            try:
                api_key_record = get_api_key_by_key(api_key)
                if api_key_record:
                    api_key_id = api_key_record.get("id")
            except Exception as lookup_error:
                logger.warning(
                    "api_key_id lookup failed while recording usage: %s",
                    sanitize_for_logging(str(lookup_error)),
                )

        # Only include columns that exist in the schema. The plaintext api_key
        # column was DROPPED in prod (supabase/migrations/20260910190000_drop_
        # usage_records_api_key.sql); sending it -- even as NULL -- makes
        # PostgREST reject the whole insert (42703) and silently lose the row.
        # api_key_id/api_key_last4 are the joinable/display-safe references.
        usage_data = {
            "user_id": user_id,
            "api_key_id": api_key_id,
            "api_key_last4": last4(api_key) if api_key else None,
            "model": model,
            "tokens_used": tokens_used,
            "cost": cost,
            "timestamp": timestamp,
        }

        client.table("usage_records").insert(usage_data).execute()

        logger.info(
            "Usage recorded successfully: user_id=%s, api_key_id=%s, model=%s, tokens=%s, cost=%s",
            sanitize_for_logging(str(user_id)),
            sanitize_for_logging(str(api_key_id)),
            sanitize_for_logging(model),
            sanitize_for_logging(str(tokens_used)),
            sanitize_for_logging(str(cost)),
        )

    except Exception as e:
        logger.error("Failed to record usage: %s", sanitize_for_logging(str(e)))
        # Don't raise the exception to avoid breaking the main flow


def get_user_usage_metrics(api_key: str) -> dict[str, Any]:
    try:
        client = get_supabase_client()

        # api_keys_new by key_hash first, then the legacy column (fallback flag)
        user_id = resolve_user_id(client, api_key)
        if user_id is None:
            return None

        # Get user credits
        user_result = (
            client.table("users")
            .select("purchased_credits, subscription_allowance")
            .eq("id", user_id)
            .execute()
        )
        if not user_result.data:
            return None

        current_credits = float(user_result.data[0].get("purchased_credits", 0) or 0) + float(
            user_result.data[0].get("subscription_allowance", 0) or 0
        )

        # Use the database function to get usage metrics
        result = client.rpc("get_user_usage_metrics", {"user_api_key": api_key}).execute()

        if not result.data:
            # If no usage data, return empty metrics
            return {
                "user_id": user_id,
                "current_credits": current_credits,
                "usage_metrics": {
                    "total_requests": 0,
                    "total_tokens": 0,
                    "total_cost": 0.0,
                    "requests_today": 0,
                    "tokens_today": 0,
                    "cost_today": 0.0,
                    "requests_this_month": 0,
                    "tokens_this_month": 0,
                    "cost_this_month": 0.0,
                    "average_tokens_per_request": 0.0,
                    "most_used_model": "No models used",
                    "last_request_time": None,
                },
            }

        metrics = result.data[0]

        return {
            "user_id": user_id,
            "current_credits": current_credits,
            "usage_metrics": {
                "total_requests": metrics["total_requests"],
                "total_tokens": metrics["total_tokens"],
                "total_cost": float(metrics["total_cost"]),
                "requests_today": metrics["requests_today"],
                "tokens_today": metrics["tokens_today"],
                "cost_today": float(metrics["cost_today"]),
                "requests_this_month": metrics["requests_this_month"],
                "tokens_this_month": metrics["tokens_this_month"],
                "cost_this_month": float(metrics["cost_this_month"]),
                "average_tokens_per_request": float(metrics["average_tokens_per_request"]),
                "most_used_model": metrics["most_used_model"] or "No models used",
                "last_request_time": metrics["last_request_time"],
            },
        }

    except Exception as e:
        logger.error("Error getting user usage metrics: %s", sanitize_for_logging(str(e)))
        return None


def get_admin_monitor_data() -> dict[str, Any]:
    """Get admin monitoring data with robust error handling

    NOTE: This function uses count queries and date-filtered queries to avoid
    hitting Supabase's default 1000 row limit. For accurate counts, we use
    count="exact" which performs a COUNT(*) query on the server side.
    """
    try:
        client = get_supabase_client()

        # Calculate time boundaries for filtering
        now = datetime.now(UTC)
        day_ago = now - timedelta(days=1)
        month_ago = now - timedelta(days=30)

        # Get ACCURATE total user count using count="exact" (server-side COUNT(*))
        # This avoids the 1000 row limit issue
        total_users = 0
        users = []
        try:
            # First get accurate count
            count_result = client.table("users").select("id", count="exact").execute()
            total_users = count_result.count or 0
            logger.info(f"Total users count (exact): {total_users}")

            # Then get user data for credit calculations (limited to avoid memory issues)
            users_result = (
                client.table("users")
                .select("id, purchased_credits, subscription_allowance, api_key")
                .limit(10000)
                .execute()
            )
            users = users_result.data or []
        except Exception as e:
            logger.error("Error retrieving users: %s", sanitize_for_logging(str(e)))
            users = []
            total_users = 0

        # Get activity_log data for TODAY only (primary source - actively updated)
        # This is the main source of truth for API usage tracking
        # Filter by date to avoid hitting the 1000 row limit
        activity_logs_today = []
        activity_logs_month = []
        total_activity_count = 0
        try:
            # Get accurate total count of all activity logs
            total_count_result = client.table("activity_log").select("id", count="exact").execute()
            total_activity_count = total_count_result.count or 0

            # Get today's activity logs (should be much less than 1000 typically)
            day_ago_iso = day_ago.isoformat()
            activity_today_result = (
                client.table("activity_log")
                .select("*")
                .gte("timestamp", day_ago_iso)
                .order("timestamp", desc=True)
                .limit(10000)  # Higher limit for today's data
                .execute()
            )
            activity_logs_today = activity_today_result.data or []
            logger.info(f"Retrieved {len(activity_logs_today)} activity log records for today")

            # Get this month's activity logs for monthly stats
            month_ago_iso = month_ago.isoformat()
            activity_month_result = (
                client.table("activity_log")
                .select("*")
                .gte("timestamp", month_ago_iso)
                .order("timestamp", desc=True)
                .limit(50000)  # Higher limit for monthly data
                .execute()
            )
            activity_logs_month = activity_month_result.data or []
            logger.info(f"Retrieved {len(activity_logs_month)} activity log records for this month")

        except Exception as e:
            logger.error(f"Error retrieving activity_log: {e}", exc_info=True)
            activity_logs_today = []
            activity_logs_month = []
            total_activity_count = 0  # Reset count on error for consistency

        # Get usage records data as fallback (legacy table, may not be updated)
        # Get both today's and month's records for complete data
        usage_records_legacy_today = []
        usage_records_legacy_month = []
        try:
            # Get today's legacy records
            day_ago_iso = day_ago.isoformat()
            usage_today_result = (
                client.table("usage_records")
                .select("*")
                .gte("timestamp", day_ago_iso)
                .limit(10000)
                .execute()
            )
            usage_records_legacy_today = usage_today_result.data or []
            logger.debug(
                f"Retrieved {len(usage_records_legacy_today)} legacy usage_records for today"
            )

            # Get month's legacy records for complete monthly stats
            month_ago_iso = month_ago.isoformat()
            usage_month_result = (
                client.table("usage_records")
                .select("*")
                .gte("timestamp", month_ago_iso)
                .limit(50000)
                .execute()
            )
            usage_records_legacy_month = usage_month_result.data or []
            logger.debug(
                f"Retrieved {len(usage_records_legacy_month)} legacy usage_records for month"
            )
        except Exception as e:
            logger.warning(f"Error retrieving usage_records (legacy): {e}")
            usage_records_legacy_today = []
            usage_records_legacy_month = []

        # Create user_id -> api_key mapping for efficient lookup
        # Only fetch mappings for users that appear in activity logs to avoid
        # hitting row limits on systems with many users
        active_user_ids = set()
        for activity in activity_logs_today:
            user_id = activity.get("user_id")
            if user_id:
                active_user_ids.add(user_id)
        for activity in activity_logs_month:
            user_id = activity.get("user_id")
            if user_id:
                active_user_ids.add(user_id)

        # Create mappings for both directions:
        # - user_id_to_api_key: for resolving api_key from activity_log user_ids
        # - api_key_to_user_id: for deduplication with legacy usage_records that only have api_key
        user_id_to_api_key = {}
        api_key_to_user_id = {}

        # First, build mappings from already-fetched users data
        # Keys are identified by a non-secret label ("...a1b2"), never plaintext.
        for user in users:
            user_id = user.get("id")
            api_key = key_label(user) if user.get("api_key") else None
            if user_id and api_key:
                user_id_to_api_key[user_id] = api_key
                api_key_to_user_id[api_key] = user_id

        # Also check api_keys_new table for users who might not have api_key in users table
        try:
            api_keys_result = (
                client.table("api_keys_new")
                .select("id, user_id, last4, is_primary")
                .limit(10000)
                .execute()
            )
            if api_keys_result.data:
                for key_data in api_keys_result.data:
                    user_id = key_data.get("user_id")
                    api_key = key_label(key_data)
                    is_primary = key_data.get("is_primary", False)
                    # Prefer primary keys, but update if user_id not in mapping
                    if user_id and api_key:
                        if user_id not in user_id_to_api_key or is_primary:
                            user_id_to_api_key[user_id] = api_key
                        # Always add to reverse mapping (needed for deduplication)
                        api_key_to_user_id[api_key] = user_id
        except Exception as e:
            logger.warning(f"Error retrieving api_keys_new for user mapping: {e}")

        # Convert activity_log to usage_records format for compatibility
        # activity_log has: user_id, model, provider, tokens, cost, timestamp, metadata
        # usage_records format: user_id, api_key, model, tokens_used, cost, timestamp

        # Process TODAY's activity logs
        day_usage = []
        for activity in activity_logs_today:
            user_id = activity.get("user_id")
            api_key = user_id_to_api_key.get(user_id, "unknown")
            usage_record = {
                "user_id": user_id,
                "api_key": api_key,
                "model": activity.get("model", "unknown"),
                "tokens_used": activity.get("tokens", 0),
                "cost": activity.get("cost", 0.0),
                "timestamp": activity.get("timestamp", ""),
            }
            day_usage.append(usage_record)

        # Add legacy usage_records for today that might not be in activity_log
        # Use composite key (user_id + timestamp + model) for deduplication since:
        # 1. activity_log and usage_records have different ID spaces
        # 2. Timestamps alone are not unique (concurrent requests can share timestamps)
        # A composite key provides a reasonable approximation of uniqueness
        def make_composite_key(record):
            """Create a composite key from user_id, timestamp, and model.

            Uses user_id as the consistent identifier across both activity_log and
            usage_records tables. For legacy records that only have api_key,
            we look up the corresponding user_id from the api_key_to_user_id mapping.
            """
            # Always prefer user_id for consistent deduplication
            user_id = record.get("user_id")
            if not user_id:
                # Legacy records may only have api_key - look up user_id
                api_key = record.get("api_key")
                if api_key:
                    user_id = api_key_to_user_id.get(api_key)
            # Convert to string for consistent key format
            user_key = str(user_id) if user_id else ""
            timestamp = record.get("timestamp") or ""
            model = record.get("model") or ""
            return f"{user_key}|{timestamp}|{model}"

        activity_keys_today = {make_composite_key(r) for r in activity_logs_today}
        for legacy_record in usage_records_legacy_today:
            legacy_key = make_composite_key(legacy_record)
            # Only include legacy record if it's not already represented in activity_log
            if legacy_key not in activity_keys_today:
                day_usage.append(legacy_record)

        # Sort day_usage by timestamp descending to ensure correct order for recent activity
        day_usage.sort(key=lambda r: r.get("timestamp", ""), reverse=True)

        # Process MONTH's activity logs
        month_usage = []
        for activity in activity_logs_month:
            user_id = activity.get("user_id")
            api_key = user_id_to_api_key.get(user_id, "unknown")
            usage_record = {
                "user_id": user_id,
                "api_key": api_key,
                "model": activity.get("model", "unknown"),
                "tokens_used": activity.get("tokens", 0),
                "cost": activity.get("cost", 0.0),
                "timestamp": activity.get("timestamp", ""),
            }
            month_usage.append(usage_record)

        # Add legacy usage_records for month that might not be in activity_log
        # Use composite key for deduplication (same approach as daily data)
        activity_keys_month = {make_composite_key(r) for r in activity_logs_month}
        for legacy_record in usage_records_legacy_month:
            legacy_key = make_composite_key(legacy_record)
            if legacy_key not in activity_keys_month:
                month_usage.append(legacy_record)

        # Calculate totals with safe aggregation
        def safe_sum(records, field):
            return sum(record.get(field, 0) or 0 for record in records)

        total_tokens_day = safe_sum(day_usage, "tokens_used")
        total_tokens_month = safe_sum(month_usage, "tokens_used")

        total_cost_day = safe_sum(day_usage, "cost")
        total_cost_month = safe_sum(month_usage, "cost")

        requests_day = len(day_usage)
        requests_month = len(month_usage)

        # For total requests, use the accurate count from server
        requests_all = total_activity_count

        # Use month_usage for top users and recent activity calculations
        # (this gives us a reasonable sample without fetching all historical data)

        # Get top users by usage (based on this month's data)
        user_usage = {}
        for record in month_usage:
            api_key = record.get("api_key", "unknown")
            if api_key not in user_usage:
                user_usage[api_key] = {"tokens_used": 0, "cost": 0, "requests": 0}
            user_usage[api_key]["tokens_used"] += record.get("tokens_used", 0) or 0
            user_usage[api_key]["cost"] += record.get("cost", 0) or 0
            user_usage[api_key]["requests"] += 1

        top_users = sorted(user_usage.items(), key=lambda x: x[1]["tokens_used"], reverse=True)[:10]
        top_users_data = [{"api_key": k, **v} for k, v in top_users]

        # Get recent activity (from today's usage, already sorted by timestamp desc)
        recent_activity_data = [
            {
                "api_key": record.get("api_key", "unknown"),
                "model": record.get("model", "unknown"),
                "tokens_used": record.get("tokens_used", 0),
                "timestamp": record.get("timestamp", ""),
            }
            for record in day_usage[:20]
        ]

        # Calculate most used model safely (based on month's data)
        # Exclude "auth" entries as they are authentication events, not model usage
        most_used_model = "No models used"
        if month_usage:
            model_counts = {}
            for record in month_usage:
                model = record.get("model", "unknown")
                # Skip auth events - they're not actual model usage
                if model.lower() == "auth":
                    continue
                model_counts[model] = model_counts.get(model, 0) + 1

            if model_counts:
                most_used_model = max(model_counts.items(), key=lambda x: x[1])[0]

        # Calculate last request time safely (prefer today's data, fall back to month)
        last_request_time = None
        if day_usage:
            timestamps = [
                record.get("timestamp", "") for record in day_usage if record.get("timestamp")
            ]
            if timestamps:
                last_request_time = max(timestamps)
        # Fall back to month_usage if no activity today
        if last_request_time is None and month_usage:
            timestamps = [
                record.get("timestamp", "") for record in month_usage if record.get("timestamp")
            ]
            if timestamps:
                last_request_time = max(timestamps)

        # Build response data
        # Note: For "all time" metrics, we use monthly data as a proxy since
        # fetching all historical data would be too expensive. The total_requests
        # count is accurate thanks to the count="exact" query.
        response_data = {
            "total_users": total_users,
            "active_users_today": len({record.get("api_key", "") for record in day_usage}),
            "total_requests_today": requests_day,
            "total_tokens_today": total_tokens_day,
            "total_cost_today": total_cost_day,
            "system_usage_metrics": {
                "total_requests": requests_all,
                "total_tokens": total_tokens_month,  # Use monthly as proxy for "all"
                "total_cost": total_cost_month,  # Use monthly as proxy for "all"
                "requests_today": requests_day,
                "tokens_today": total_tokens_day,
                "cost_today": total_cost_day,
                "requests_this_month": requests_month,
                "tokens_this_month": total_tokens_month,
                "cost_this_month": total_cost_month,
                "average_tokens_per_request": (
                    total_tokens_month / requests_month if requests_month > 0 else 0
                ),
                "most_used_model": most_used_model,
                "last_request_time": last_request_time,
            },
            "top_users_by_usage": top_users_data,
            "recent_activity": recent_activity_data,
        }

        return response_data

    except Exception as e:
        logger.error(f"Error getting admin monitor data: {e}")

        # Return a minimal response with error information
        return {
            "total_users": 0,
            "active_users_today": 0,
            "total_requests_today": 0,
            "total_tokens_today": 0,
            "total_cost_today": 0.0,
            "system_usage_metrics": {
                "total_requests": 0,
                "total_tokens": 0,
                "total_cost": 0.0,
                "requests_today": 0,
                "tokens_today": 0,
                "cost_today": 0.0,
                "requests_this_month": 0,
                "tokens_this_month": 0,
                "cost_this_month": 0.0,
                "average_tokens_per_request": 0.0,
                "most_used_model": "No models used",
                "last_request_time": None,
            },
            "top_users_by_usage": [],
            "recent_activity": [],
            "error": str(e),
        }


def update_user_profile(api_key: str, profile_data: dict[str, Any]) -> dict[str, Any]:
    """Update user profile information"""
    try:
        client = get_supabase_client()

        # Get current user
        user = get_user(api_key)
        if not user:
            raise ValueError("User with this API key not found")

        # Prepare update data. The account email is not editable here: changing it
        # without verifying the new address would let billing and notifications
        # follow an address the account owner never proved they control.
        update_data = {}
        allowed_fields = ["name", "preferences", "settings"]

        for field, value in profile_data.items():
            if field in allowed_fields:
                update_data[field] = value

        if not update_data:
            raise ValueError("No valid profile fields to update")

        update_data["updated_at"] = datetime.now(UTC).isoformat()

        # Update user profile
        result = client.table("users").update(update_data).eq("id", user["id"]).execute()

        if not result.data:
            raise ValueError("Failed to update user profile")

        # Return updated user data
        updated_user = get_user(api_key)
        return updated_user

    except Exception as e:
        logger.error(f"Failed to update user profile: {e}")
        raise RuntimeError(f"Failed to update user profile: {e}")


def get_user_profile(api_key: str) -> dict[str, Any]:
    """Get user profile information"""
    try:
        logger.info(f"get_user_profile called for API key: {mask_api_key_for_logging(api_key)}")
        user = get_user(api_key)
        if not user:
            logger.warning(
                "get_user returned None for API key: %s", mask_api_key_for_logging(api_key)
            )
            return None

        logger.info(f"Building profile for user {user.get('id')}")

        # Map tier to display-friendly name
        tier = user.get("tier")
        tier_display_map = {"basic": "Basic", "pro": "Pro", "max": "MAX"}
        tier_display_name = tier_display_map.get(tier) if tier else None

        # Calculate credit breakdown
        # Database stores raw credit/token values — send as-is to frontend (no unit conversion)
        subscription_allowance_val = float(user.get("subscription_allowance") or 0)
        purchased_credits_val = float(user.get("purchased_credits") or 0)
        legacy_credits_val = float(user.get("credits") or 0)

        # If tiered fields are empty but legacy credits exist, migrate at read time
        if (
            subscription_allowance_val == 0
            and purchased_credits_val == 0
            and legacy_credits_val > 0
        ):
            if tier in ("pro", "max") and user.get("subscription_status") == "active":
                subscription_allowance_val = legacy_credits_val
            else:
                purchased_credits_val = legacy_credits_val

        total_credits_val = subscription_allowance_val + purchased_credits_val

        # No unit conversion — DB value IS the credit count

        # Return profile data
        profile = {
            "user_id": user["id"],
            "api_key": f"{api_key[:10]}...",
            "credits": total_credits_val,  # Total credits (raw DB value, no unit conversion)
            "subscription_allowance": subscription_allowance_val,
            "purchased_credits": purchased_credits_val,
            "total_credits": total_credits_val,
            "allowance_reset_date": user.get(
                "allowance_reset_date"
            ),  # When allowance was last reset
            "created_at": user.get("created_at"),
            "updated_at": user.get("updated_at"),
            "username": user.get("username"),
            "email": user.get("email"),
            "auth_method": user.get("auth_method"),
            "subscription_status": user.get("subscription_status"),
            "tier": tier,  # Include subscription tier (basic, pro, max)
            "tier_display_name": tier_display_name,  # Display-friendly name (Basic, Pro, MAX)
            "trial_expires_at": user.get("trial_expires_at"),
            "subscription_end_date": user.get("subscription_end_date"),  # Unix timestamp
            "is_active": user.get("is_active"),
            "registration_date": user.get("registration_date"),
            "settings": user.get("settings"),  # User settings including auto top-up configuration
            # The account's own Stripe customer id, so billing lookups can go by id
            # instead of by email. Only ever returned to the account itself.
            "stripe_customer_id": user.get("stripe_customer_id"),
        }

        logger.info(f"Profile built successfully for user {user.get('id')}")
        return profile

    except Exception as e:
        logger.error(f"Failed to get user profile: {e}", exc_info=True)
        return None


def mark_welcome_email_sent(user_id: int) -> bool:
    """Mark welcome email as sent for a user"""
    try:
        client = get_supabase_client()

        result = (
            client.table("users")
            .update({"welcome_email_sent": True, "updated_at": datetime.now(UTC).isoformat()})
            .eq("id", user_id)
            .execute()
        )

        if not result.data:
            raise ValueError(f"User with ID {user_id} not found")

        logger.info(f"Welcome email marked as sent for user {user_id}")
        return True

    except Exception as e:
        logger.error(f"Failed to mark welcome email as sent: {e}")
        raise RuntimeError(f"Failed to mark welcome email as sent: {e}")


def delete_user_account(api_key: str) -> bool:
    """Delete user account and all associated data"""
    try:
        client = get_supabase_client()

        # Get user first to verify existence
        user = get_user(api_key)
        if not user:
            raise ValueError("User with this API key not found")

        user_id = user["id"]

        # Delete user (this will cascade delete all related records due to CASCADE constraints)
        result = client.table("users").delete().eq("id", user_id).execute()

        if not result.data:
            raise ValueError("Failed to delete user account")

        logger.info(f"Successfully deleted user account {user_id}")
        return True

    except Exception as e:
        logger.error(f"Failed to delete user account: {e}")
        raise RuntimeError(f"Failed to delete user account: {e}")
