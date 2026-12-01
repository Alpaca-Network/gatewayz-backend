"""Central API-key lookup by ``key_hash``.

Every place that needs to find a row for an API key the caller presented goes
through this module. The database holds no plaintext keys (migration
20261201173100_null_plaintext_api_keys.sql NULLs them and adds CHECK
constraints that keep them NULL), so nothing here reads or filters on the
``api_key`` columns of ``api_keys_new`` or ``users``.

- ``api_keys_new`` rows are found by ``key_hash`` (``sha256_key_hash``).
- ``rate_limit_usage`` rows are written and read by ``key_hash``; the old
  ``api_key`` column only gets a non-secret ``hash:`` placeholder.
- Keys are stored as hash + Fernet ciphertext + last4, never plaintext.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from src.utils.crypto import decrypt_api_key, encrypt_api_key, last4, sha256_key_hash

logger = logging.getLogger(__name__)

API_KEYS_TABLE = "api_keys_new"
USERS_TABLE = "users"
RATE_LIMIT_USAGE_TABLE = "rate_limit_usage"

# Prefix for the non-secret value written into legacy NOT NULL / UNIQUE
# ``api_key`` columns that now carry a hash reference instead of the key.
HASH_REF_PREFIX = "hash:"
_HASH_REF_LEN = 12

_salt_error_logged = False


class _EmptyResult:
    """Stand-in for a PostgREST response when no query could be run."""

    data: list[dict[str, Any]] = []
    count = 0


def key_hash_for(api_key: str) -> str:
    """Return the lookup hash stored in ``key_hash`` for this API key."""
    return sha256_key_hash(api_key)


def hash_ref(key_hash: str) -> str:
    """Non-secret placeholder for legacy ``api_key`` columns (e.g. 'hash:1a2b...')."""
    return f"{HASH_REF_PREFIX}{key_hash[:_HASH_REF_LEN]}"


def _try_key_hash(api_key: str) -> str | None:
    global _salt_error_logged
    try:
        return key_hash_for(api_key)
    except RuntimeError:
        if not _salt_error_logged:
            logger.error("KEY_HASH_SALT is not configured; API key hash lookup is unavailable")
            _salt_error_logged = True
        return None


def query_by_key(
    api_key: str,
    build: Callable[[str, str], Any],
    *,
    table: str = API_KEYS_TABLE,
    operation: str = "select",
) -> Any:
    """Run ``build("key_hash", <hash>).execute()`` for this key.

    Returns an empty result when the key is empty or the hash cannot be
    computed (KEY_HASH_SALT missing). ``table`` and ``operation`` are kept for
    callers' readability; there is no plaintext fallback any more.
    """
    if not api_key:
        return _EmptyResult()
    key_hash = _try_key_hash(api_key)
    if key_hash is None:
        return _EmptyResult()
    return build("key_hash", key_hash).execute()


def _with_id(columns: str) -> str:
    cols = [c.strip() for c in columns.split(",")]
    if columns.strip() == "*" or "id" in cols or any("*" in c for c in cols):
        return columns
    return "id, " + columns


def find_key_rows(
    client,
    api_key: str,
    columns: str = "*",
    filters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """All ``api_keys_new`` rows for this key (normally 0 or 1)."""

    def build(column: str, value: str):
        query = client.table(API_KEYS_TABLE).select(_with_id(columns)).eq(column, value)
        for name, filter_value in (filters or {}).items():
            query = query.eq(name, filter_value)
        return query

    return list(query_by_key(api_key, build).data or [])


def find_key_row(
    client,
    api_key: str,
    columns: str = "*",
    filters: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The ``api_keys_new`` row for this key, looked up by key_hash."""
    rows = find_key_rows(client, api_key, columns, filters)
    return rows[0] if rows else None


def find_user_row(client, api_key: str, columns: str = "*") -> dict[str, Any] | None:
    """The ``users`` row that owns this key, resolved through ``api_keys_new`` by hash."""
    key_row = find_key_row(client, api_key, "id, user_id")
    if key_row and key_row.get("user_id") is not None:
        result = (
            client.table(USERS_TABLE)
            .select(_with_id(columns))
            .eq("id", key_row["user_id"])
            .execute()
        )
        rows = getattr(result, "data", None) or []
        if rows:
            return rows[0]
    return None


def resolve_key_owner(client, api_key: str) -> tuple[int | None, int | None]:
    """``(user_id, api_keys_new id)`` for this key, or ``(None, None)``."""
    key_row = find_key_row(client, api_key, "id, user_id")
    if key_row and key_row.get("user_id") is not None:
        return key_row["user_id"], key_row.get("id")
    return None, None


def resolve_user_id(client, api_key: str) -> int | None:
    """User id for this key (api_keys_new by hash)."""
    return resolve_key_owner(client, api_key)[0]


def plaintext_from_row(row: dict[str, Any] | None) -> str | None:
    """Recover the key from an ``api_keys_new`` row by decrypting ``encrypted_key``.

    Returns None if the row has no ciphertext or it cannot be decrypted.
    Never logs the key.
    """
    if not row:
        return None
    token = row.get("encrypted_key")
    if not token:
        return None
    try:
        return decrypt_api_key(token, row.get("key_version"))
    except (RuntimeError, ValueError) as e:
        logger.error(
            "Could not decrypt API key row id=%s: %s",
            row.get("id"),
            type(e).__name__,
        )
        return None


def key_label(row: dict[str, Any] | None) -> str:
    """Non-secret display label for a key row, e.g. '...a1b2'."""
    if not row:
        return "unknown"
    tail = row.get("last4")
    return f"...{tail}" if tail else f"key#{row.get('id', '?')}"


_ENV_PREFIXES = {
    "live": "gw_live_",
    "test": "gw_test_",
    "staging": "gw_staging_",
    "development": "gw_dev_",
}


def _prefix_of(api_key: str) -> str:
    """'gw_live_' for 'gw_live_abc...'; '' if the key has no gw_<env>_ prefix."""
    parts = api_key.split("_", 2)
    if len(parts) == 3 and parts[0] == "gw" and parts[1]:
        return f"gw_{parts[1]}_"
    return ""


def mask_api_key(api_key: str | None) -> str | None:
    """Display form of a key we hold in memory: prefix + '...' + last 4."""
    if not api_key:
        return None
    return f"{_prefix_of(api_key)}...{last4(api_key)}"


def masked_key_from_row(row: dict[str, Any] | None) -> str:
    """Display form of a stored key, e.g. 'gw_live_...a1b2'. Never the key.

    Uses ``last4`` and ``environment_tag``; never decrypts ``encrypted_key``.
    API responses use this for every read: the full key is shown only once,
    in the response that created (or rotated) it.
    """
    if not row:
        return "unknown"
    tail = row.get("last4")
    if not tail:
        return f"key#{row.get('id', '?')}"
    prefix = _ENV_PREFIXES.get(str(row.get("environment_tag") or "live"), "gw_")
    return f"{prefix}...{tail}"


def new_key_storage_fields(api_key: str) -> dict[str, Any]:
    """Columns to store for a new key: hash, ciphertext, last4 -- no plaintext.

    Raises ValueError if hashing or encryption is not configured, because a
    key stored without them could neither authenticate nor be shown again.
    """
    try:
        key_hash = key_hash_for(api_key)
    except RuntimeError as e:
        raise ValueError("API key creation requires KEY_HASH_SALT (16+ characters).") from e
    try:
        encrypted_key, key_version = encrypt_api_key(api_key)
    except RuntimeError as e:
        raise ValueError(
            "API key creation requires encryption (KEY_VERSION and KEYRING_<version>)."
        ) from e
    return {
        # Explicit NULL: the column must stay NULL (CHECK constraint).
        "api_key": None,
        "key_hash": key_hash,
        "encrypted_key": encrypted_key,
        "key_version": key_version,
        "last4": last4(api_key),
    }


def rate_limit_key_fields(api_key: str) -> dict[str, str]:
    """``rate_limit_usage`` identity columns for a key: hash, no plaintext.

    ``api_key`` gets a placeholder so the existing
    UNIQUE (api_key, window_type, window_start) constraint keeps working.
    """
    key_hash = key_hash_for(api_key)
    return {"key_hash": key_hash, "api_key": hash_ref(key_hash)}


def safe_db_error(error: Exception) -> str:
    """Describe a DB error without echoing row data (PostgREST ``details``).

    PostgREST errors carry ``details``/``hint`` that can contain the whole
    failing row -- for api_keys_new that included the plaintext key. Only the
    error code and message are kept.
    """
    if _is_postgrest_error(error):
        code = getattr(error, "code", None)
        message = getattr(error, "message", None)
        return f"{type(error).__name__} code={code} message={message}"
    return str(error)


def _is_postgrest_error(error: Exception) -> bool:
    try:
        from postgrest import APIError
    except Exception:  # pragma: no cover - postgrest is a hard dependency
        return False
    return isinstance(error, APIError)
