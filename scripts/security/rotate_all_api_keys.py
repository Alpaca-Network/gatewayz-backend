#!/usr/bin/env python3
"""Rotate API keys in place (api_keys_new).

Every selected row gets a new key of the same type (same ``gw_<env>_`` prefix)
written in ONE guarded UPDATE:

    UPDATE api_keys_new
       SET key_hash, encrypted_key, key_version, last4, updated_at
     WHERE id = :id AND key_hash = :old_hash

Nothing else on the row changes (id, user, name, scopes, limits, active and
primary flags stay). The old key stops authenticating as soon as the UPDATE
lands; the owner sees the new key through the existing reveal path
(``encrypted_key``), and the web app receives it at its next sign-in sync.

The script reuses the application's own key generation, hashing and
encryption (``generate_secure_api_key``, ``new_key_storage_fields``,
``plaintext_from_row``) and must run with the application's environment
(``SUPABASE_*``, ``KEY_HASH_SALT``, ``KEY_VERSION``, ``KEYRING_<n>``, and
``REDIS_URL`` for cache invalidation). Before anything else it checks that the
environment matches the stored keys (a wrong salt or keyring would write keys
the application cannot match) and stops if it does not.

It never prints, logs or writes a key, a hash or ciphertext: output is ids and
counts only.

Usage (dry run is the default; nothing is written without --execute):

    python scripts/security/rotate_all_api_keys.py --all
    python scripts/security/rotate_all_api_keys.py --all --execute \\
        --exclude-user-id 12 --exclude-key-id 345 --report rotation-report.json
    python scripts/security/rotate_all_api_keys.py --user-id 12 --user-id 13 --execute
    python scripts/security/rotate_all_api_keys.py --all --execute --resume-after-id 5000

Exit codes: 0 ok, 1 one or more rows failed, 2 refused (bad options or
environment), 3 aborted (verification mismatch, or interrupted).
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.db.api_key_lookup import (  # noqa: E402
    API_KEYS_TABLE,
    key_hash_for,
    new_key_storage_fields,
    plaintext_from_row,
)
from src.security.security import generate_secure_api_key  # noqa: E402
from src.services.key_scopes import TEMP_SESSION_PREFIX  # noqa: E402
from src.utils.crypto import last4  # noqa: E402

logger = logging.getLogger("rotate_all_api_keys")

AUDIT_TABLE = "api_key_audit_logs"

# Key prefix -> environment tag understood by generate_secure_api_key.
ENV_BY_PREFIX = {
    "gw_live_": "live",
    "gw_test_": "test",
    "gw_staging_": "staging",
    "gw_dev_": "development",
}
PREFIX_BY_ENV = {env: prefix for prefix, env in ENV_BY_PREFIX.items()}
DEFAULT_PREFIX = "gw_live_"
# Prefixes that may appear in output. Anything else is reported as "other" so
# that no part of an unusual key is ever printed.
KNOWN_PREFIXES = (*ENV_BY_PREFIX, TEMP_SESSION_PREFIX)

SELECT_COLUMNS = (
    "id, user_id, key_hash, encrypted_key, key_version, last4, environment_tag, is_active"
)
VERIFY_COLUMNS = "id, api_key, key_hash, encrypted_key, key_version, last4"

DEFAULT_BATCH_SIZE = 500
MAX_BATCH_SIZE = 1000  # PostgREST's default row cap per request
DEFAULT_VERIFY_SAMPLE = 5
ENV_CHECK_SAMPLE = 20

EXIT_OK = 0
EXIT_FAILURES = 1
EXIT_REFUSED = 2
EXIT_ABORTED = 3


class RefusedError(Exception):
    """The run must not start (bad options or environment)."""


class VerificationError(Exception):
    """A rotated row did not read back as written; the run is aborted."""


@dataclass
class Options:
    all_keys: bool = False
    user_ids: tuple[int, ...] = ()
    key_ids: tuple[int, ...] = ()
    only_active: bool = False
    exclude_user_ids: frozenset[int] = frozenset()
    exclude_key_ids: frozenset[int] = frozenset()
    limit: int | None = None
    batch_size: int = DEFAULT_BATCH_SIZE
    resume_after_id: int = 0
    execute: bool = False
    verify_sample: int = DEFAULT_VERIFY_SAMPLE
    report: str | None = None
    audit_log: bool = True


@dataclass
class Summary:
    mode: str = "dry-run"
    selected: int = 0
    rotated: int = 0
    skipped_changed: int = 0
    failed: int = 0
    excluded: int = 0
    verified: int = 0
    undecryptable: int = 0
    active: int = 0
    inactive: int = 0
    by_prefix: Counter = field(default_factory=Counter)
    last_id_processed: int | None = None
    failed_ids: list[int] = field(default_factory=list)
    skipped_changed_ids: list[int] = field(default_factory=list)
    aborted: str | None = None
    redis_available: bool | None = None
    started_at: str = ""
    finished_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "selected": self.selected,
            "rotated": self.rotated,
            "skipped_changed": self.skipped_changed,
            "failed": self.failed,
            "excluded": self.excluded,
            "verified": self.verified,
            "undecryptable": self.undecryptable,
            "active": self.active,
            "inactive": self.inactive,
            "by_prefix": dict(sorted(self.by_prefix.items())),
            "last_id_processed": self.last_id_processed,
            "failed_ids": list(self.failed_ids),
            "skipped_changed_ids": list(self.skipped_changed_ids),
            "aborted": self.aborted,
            "redis_available": self.redis_available,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass
class _Rotated:
    """One rotated row, held only until its batch is verified."""

    key_id: int
    user_id: int | None
    old_hash: str | None
    old_key: str | None
    new_key: str


# --- key type ---------------------------------------------------------------


def prefix_label(api_key: str | None) -> str | None:
    """The known ``gw_<type>_`` prefix of a key, or None."""
    if not api_key:
        return None
    for prefix in KNOWN_PREFIXES:
        if api_key.startswith(prefix):
            return prefix
    return None


def prefix_for_row(row: dict[str, Any], old_key: str | None) -> str:
    """Prefix the replacement key gets: the old key's, else from environment_tag."""
    known = prefix_label(old_key)
    if known:
        return known
    return PREFIX_BY_ENV.get(str(row.get("environment_tag") or "live"), DEFAULT_PREFIX)


def generate_key_with_prefix(prefix: str) -> str:
    """A new key from the application's generator, carrying ``prefix``."""
    env = ENV_BY_PREFIX.get(prefix)
    if env is not None:
        return generate_secure_api_key(env)
    # Session-type prefix: same generator, prefix swapped.
    generated = generate_secure_api_key("live")
    return prefix + generated[len(DEFAULT_PREFIX) :]


# --- selection --------------------------------------------------------------


def iter_batches(client, opts: Options) -> Iterator[list[dict[str, Any]]]:
    """Pages of rows in id order (keyset pagination), never the whole table."""
    after = opts.resume_after_id
    while True:
        query = client.table(API_KEYS_TABLE).select(SELECT_COLUMNS).gt("id", after)
        if opts.user_ids:
            query = query.in_("user_id", list(opts.user_ids))
        if opts.key_ids:
            query = query.in_("id", list(opts.key_ids))
        if opts.only_active:
            query = query.eq("is_active", True)
        rows = list(query.order("id").limit(opts.batch_size).execute().data or [])
        if not rows:
            return
        yield rows
        after = rows[-1]["id"]


def _is_excluded(row: dict[str, Any], opts: Options) -> bool:
    return row["id"] in opts.exclude_key_ids or row.get("user_id") in opts.exclude_user_ids


# --- environment check ------------------------------------------------------


def check_environment(client) -> int:
    """Refuse to run unless this environment matches the stored keys.

    A wrong KEY_HASH_SALT or keyring would write hashes and ciphertext the
    application cannot match or decrypt. At least one sampled key must decrypt
    with this keyring and hash, with this salt, to its stored ``key_hash``.
    Returns the number that do.
    """
    try:
        probe = generate_secure_api_key("test")
        new_key_storage_fields(probe)
    except Exception as e:
        raise RefusedError(
            "Key hashing or encryption is not configured in this environment "
            f"({type(e).__name__}). Set KEY_HASH_SALT, KEY_VERSION and KEYRING_<version>."
        ) from e

    # Oldest and newest keys: the newest were written by the current salt and
    # keyring even if some old rows predate them.
    rows_by_id: dict[int, dict[str, Any]] = {}
    for descending in (False, True):
        page = (
            client.table(API_KEYS_TABLE)
            .select("id, key_hash, encrypted_key, key_version")
            .order("id", desc=descending)
            .limit(ENV_CHECK_SAMPLE)
            .execute()
            .data
            or []
        )
        for row in page:
            rows_by_id[row["id"]] = row
    rows = list(rows_by_id.values())
    if not rows:
        return 0
    decrypted = 0
    matching = 0
    for row in rows:
        old_key = _decrypt_quietly(row)
        if old_key is None:
            continue
        decrypted += 1
        if key_hash_for(old_key) == row.get("key_hash"):
            matching += 1
    if decrypted == 0:
        raise RefusedError(
            f"None of {len(rows)} sampled keys can be decrypted with this keyring. "
            "Run with the application's own KEY_VERSION / KEYRING_<version>."
        )
    if matching == 0:
        raise RefusedError(
            f"KEY_HASH_SALT does not match the stored hashes ({decrypted} sampled keys "
            "decrypt, none hashes to its key_hash). Run with the application's own environment."
        )
    return matching


def _decrypt_quietly(row: dict[str, Any]) -> str | None:
    """plaintext_from_row without its per-row error log line."""
    lookup_logger = logging.getLogger("src.db.api_key_lookup")
    previous = lookup_logger.disabled
    lookup_logger.disabled = True
    try:
        return plaintext_from_row(row)
    finally:
        lookup_logger.disabled = previous


# --- rotation ---------------------------------------------------------------


def rotate_row(client, row: dict[str, Any], summary: Summary) -> _Rotated | None:
    """Rotate one row. Returns None if a concurrent change was detected."""
    old_key = _decrypt_quietly(row)
    if old_key is None:
        summary.undecryptable += 1
    new_key = generate_key_with_prefix(prefix_for_row(row, old_key))
    fields = {
        **new_key_storage_fields(new_key),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    old_hash = row.get("key_hash")
    query = client.table(API_KEYS_TABLE).update(fields).eq("id", row["id"])
    if old_hash is None:
        query = query.is_("key_hash", "null")
    else:
        query = query.eq("key_hash", old_hash)
    result = query.execute()
    if not (getattr(result, "data", None) or []):
        return None
    return _Rotated(
        key_id=row["id"],
        user_id=row.get("user_id"),
        old_hash=old_hash,
        old_key=old_key,
        new_key=new_key,
    )


def verify_batch(client, rotated: list[_Rotated], sample_size: int) -> int:
    """Re-read a sample of rotated rows; raise VerificationError on any mismatch."""
    if sample_size <= 0 or not rotated:
        return 0
    sample = rotated if len(rotated) <= sample_size else random.sample(rotated, sample_size)
    result = (
        client.table(API_KEYS_TABLE)
        .select(VERIFY_COLUMNS)
        .in_("id", [item.key_id for item in sample])
        .execute()
    )
    rows = {row["id"]: row for row in (getattr(result, "data", None) or [])}
    for item in sample:
        row = rows.get(item.key_id)
        if row is None:
            raise VerificationError(f"key id {item.key_id}: row not found on re-read")
        if row.get("key_hash") != key_hash_for(item.new_key):
            raise VerificationError(f"key id {item.key_id}: key_hash is not the new key's hash")
        if _decrypt_quietly(row) != item.new_key:
            raise VerificationError(
                f"key id {item.key_id}: encrypted_key does not decrypt to the new key"
            )
        if row.get("last4") != last4(item.new_key):
            raise VerificationError(f"key id {item.key_id}: last4 does not match")
        if row.get("api_key") is not None:
            raise VerificationError(f"key id {item.key_id}: plaintext column is not NULL")
    return len(sample)


def invalidate_caches(rotated: list[_Rotated]) -> None:
    """Drop cache entries that could keep serving the old key or its record.

    Uses the application's own helpers. Redis-backed helpers return False when
    Redis is unavailable; that is not an error here.
    """
    from src.db.users import invalidate_user_cache
    from src.services.cache.auth_cache import invalidate_all_user_caches
    from src.services.cache.db_cache import invalidate_api_key
    from src.services.cache.db_cache import invalidate_user as invalidate_db_cached_user

    for item in rotated:
        try:
            if item.old_key:
                invalidate_user_cache(item.old_key)
                invalidate_db_cached_user(item.old_key)
            if item.user_id is not None:
                invalidate_all_user_caches(item.user_id, api_key=item.old_key)
            if item.old_hash:
                invalidate_api_key(item.old_hash)
        except Exception as e:
            logger.warning(
                "Cache invalidation failed for key id %s: %s", item.key_id, type(e).__name__
            )


def redis_is_available() -> bool:
    try:
        from src.config.redis_config import is_redis_available

        return bool(is_redis_available())
    except Exception:
        return False


def write_audit_rows(client, rotated: list[_Rotated]) -> None:
    """One 'rotate' audit row per key (ids only). Best effort."""
    now = datetime.now(UTC).isoformat()
    rows = [
        {
            "user_id": item.user_id,
            "action": "rotate",
            "api_key_id": item.key_id,
            "details": {"source": "bulk_rotation", "rotated_at": now},
            "timestamp": now,
        }
        for item in rotated
        if item.user_id is not None
    ]
    if not rows:
        return
    try:
        client.table(AUDIT_TABLE).insert(rows).execute()
    except Exception as e:
        logger.warning("Could not write %d audit rows: %s", len(rows), type(e).__name__)


def _error_label(error: Exception) -> str:
    """Error type and code only: database error text can echo row values."""
    code = getattr(error, "code", None)
    return f"{type(error).__name__} code={code}" if code else type(error).__name__


def run(
    client,
    opts: Options,
    *,
    out: Callable[[str], None] = print,
    invalidate: Callable[[list[_Rotated]], None] | None = None,
) -> Summary:
    """Select, and with ``opts.execute`` rotate, the requested keys."""
    summary = Summary(mode="execute" if opts.execute else "dry-run")
    summary.started_at = datetime.now(UTC).isoformat()
    invalidate = invalidate or invalidate_caches

    matching = check_environment(client)
    out(f"environment check: ok ({matching} sampled keys match this salt and keyring)")

    if opts.execute:
        summary.redis_available = redis_is_available()
        if not summary.redis_available:
            logger.warning(
                "Redis is unavailable: Redis cache entries cannot be invalidated. Continuing."
            )

    batch_number = 0
    done = False
    try:
        for rows in iter_batches(client, opts):
            batch_number += 1
            rotated: list[_Rotated] = []
            try:
                for row in rows:
                    if opts.limit is not None and summary.selected >= opts.limit:
                        done = True
                        break
                    if _is_excluded(row, opts):
                        summary.excluded += 1
                        continue
                    _process_row(client, row, opts, summary, rotated)
                if rotated:
                    summary.verified += verify_batch(client, rotated, opts.verify_sample)
            finally:
                # Whatever stopped the batch, these old keys are already dead:
                # drop their cache entries and record the rotation.
                if rotated:
                    invalidate(rotated)
                    if opts.audit_log:
                        write_audit_rows(client, rotated)
                    rotated.clear()
            if opts.execute:
                out(
                    f"batch {batch_number}: selected={summary.selected} "
                    f"rotated={summary.rotated} skipped_changed={summary.skipped_changed} "
                    f"failed={summary.failed} excluded={summary.excluded} "
                    f"verified={summary.verified} last_id={summary.last_id_processed}"
                )
            if done:
                break
    except VerificationError as e:
        summary.aborted = f"verification failed: {e}"
    except KeyboardInterrupt:
        summary.aborted = "interrupted"
    summary.finished_at = datetime.now(UTC).isoformat()
    return summary


def _process_row(
    client, row: dict[str, Any], opts: Options, summary: Summary, rotated: list[_Rotated]
) -> None:
    """Count one selected row and, with ``opts.execute``, rotate it."""
    summary.selected += 1
    if row.get("is_active", True):
        summary.active += 1
    else:
        summary.inactive += 1

    if not opts.execute:
        old_key = _decrypt_quietly(row)
        if old_key is None:
            summary.undecryptable += 1
        summary.by_prefix[_type_label(row, old_key)] += 1
        summary.last_id_processed = row["id"]
        return

    try:
        item = rotate_row(client, row, summary)
    except Exception as e:
        summary.failed += 1
        summary.failed_ids.append(row["id"])
        logger.error("key id %s failed: %s", row["id"], _error_label(e))
        summary.last_id_processed = row["id"]
        return
    if item is None:
        summary.skipped_changed += 1
        summary.skipped_changed_ids.append(row["id"])
    else:
        summary.rotated += 1
        summary.by_prefix[prefix_label(item.new_key) or "other"] += 1
        rotated.append(item)
    summary.last_id_processed = row["id"]


def _type_label(row: dict[str, Any], old_key: str | None) -> str:
    known = prefix_label(old_key)
    if known:
        return known
    if old_key is None:
        return f"{prefix_for_row(row, None)} (from environment_tag)"
    return "other"


# --- command line -----------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Rotate API keys in place. Dry run unless --execute is given.",
    )
    parser.add_argument("--all", action="store_true", help="select every key")
    parser.add_argument(
        "--user-id",
        type=int,
        action="append",
        default=[],
        metavar="ID",
        help="select this user's keys (repeatable)",
    )
    parser.add_argument(
        "--key-id",
        type=int,
        action="append",
        default=[],
        metavar="ID",
        help="select this key (repeatable)",
    )
    activity = parser.add_mutually_exclusive_group()
    activity.add_argument("--only-active", action="store_true", help="skip inactive keys")
    activity.add_argument(
        "--include-inactive",
        action="store_true",
        help="rotate inactive keys too (default)",
    )
    parser.add_argument(
        "--exclude-user-id",
        type=int,
        action="append",
        default=[],
        metavar="ID",
        help="leave this user's keys alone (repeatable)",
    )
    parser.add_argument(
        "--exclude-key-id",
        type=int,
        action="append",
        default=[],
        metavar="ID",
        help="leave this key alone (repeatable)",
    )
    parser.add_argument("--limit", type=int, default=None, metavar="N", help="stop after N keys")
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        metavar="N",
        help=f"rows per page (default {DEFAULT_BATCH_SIZE}, max {MAX_BATCH_SIZE})",
    )
    parser.add_argument(
        "--resume-after-id",
        type=int,
        default=0,
        metavar="ID",
        help="continue after this key id (the 'last id processed' of an earlier run)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="count only (default)")
    mode.add_argument("--execute", action="store_true", help="write the new keys")
    parser.add_argument(
        "--verify-sample",
        type=int,
        default=DEFAULT_VERIFY_SAMPLE,
        metavar="N",
        help=f"rows re-read and checked per batch (default {DEFAULT_VERIFY_SAMPLE})",
    )
    parser.add_argument("--report", metavar="PATH", help="write the summary as JSON")
    parser.add_argument(
        "--no-audit-log",
        action="store_true",
        help="do not add 'rotate' rows to api_key_audit_logs",
    )
    return parser


def options_from_args(args: argparse.Namespace) -> Options:
    if not (args.all or args.user_id or args.key_id):
        raise RefusedError("Nothing selected: pass --all, --user-id or --key-id.")
    if args.all and (args.user_id or args.key_id):
        raise RefusedError("--all cannot be combined with --user-id or --key-id.")
    if not 1 <= args.batch_size <= MAX_BATCH_SIZE:
        raise RefusedError(f"--batch-size must be between 1 and {MAX_BATCH_SIZE}.")
    if args.limit is not None and args.limit < 1:
        raise RefusedError("--limit must be at least 1.")
    if args.verify_sample < 0:
        raise RefusedError("--verify-sample cannot be negative.")
    return Options(
        all_keys=args.all,
        user_ids=tuple(args.user_id),
        key_ids=tuple(args.key_id),
        only_active=args.only_active,
        exclude_user_ids=frozenset(args.exclude_user_id),
        exclude_key_ids=frozenset(args.exclude_key_id),
        limit=args.limit,
        batch_size=args.batch_size,
        resume_after_id=args.resume_after_id,
        execute=args.execute,
        verify_sample=args.verify_sample,
        report=args.report,
        audit_log=not args.no_audit_log,
    )


def print_summary(summary: Summary, out: Callable[[str], None] = print) -> None:
    out(f"--- summary ({summary.mode}) ---")
    out(f"selected:          {summary.selected}")
    out(f"  active:          {summary.active}")
    out(f"  inactive:        {summary.inactive}")
    out(f"excluded:          {summary.excluded}")
    for label, count in sorted(summary.by_prefix.items()):
        out(f"  type {label}: {count}")
    out(f"undecryptable:     {summary.undecryptable}")
    if summary.mode == "execute":
        out(f"rotated:           {summary.rotated}")
        out(f"skipped_changed:   {summary.skipped_changed}")
        out(f"failed:            {summary.failed}")
        out(f"verified:          {summary.verified}")
        if summary.failed_ids:
            out(f"failed ids:        {summary.failed_ids}")
        if summary.skipped_changed_ids:
            out(f"skipped ids:       {summary.skipped_changed_ids}")
    else:
        out("dry run: nothing was changed (pass --execute to rotate)")
    out(f"last id processed: {summary.last_id_processed}")
    if summary.aborted:
        out(f"ABORTED: {summary.aborted}")


def write_report(summary: Summary, path: str) -> None:
    Path(path).write_text(json.dumps(summary.as_dict(), indent=2) + "\n")


def exit_code_for(summary: Summary) -> int:
    if summary.aborted:
        return EXIT_ABORTED
    if summary.failed:
        return EXIT_FAILURES
    return EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    client=None,
    out: Callable[[str], None] = print,
    invalidate: Callable[[list[_Rotated]], None] | None = None,
) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # Request logging would put key hashes (query strings) in the output.
    for noisy in ("httpx", "httpcore", "hpack"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    args = build_parser().parse_args(argv)
    try:
        opts = options_from_args(args)
        if client is None:
            from src.config.supabase_config import get_supabase_client

            client = get_supabase_client()
        summary = run(client, opts, out=out, invalidate=invalidate)
    except RefusedError as e:
        out(f"refused: {e}")
        return EXIT_REFUSED

    print_summary(summary, out)
    if opts.report:
        write_report(summary, opts.report)
        out(f"report written to {opts.report}")
    return exit_code_for(summary)


if __name__ == "__main__":
    sys.exit(main())
