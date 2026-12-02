"""The key abuse guard job: detect, block, alert.

Scheduled every ``settings.INTERVAL_MINUTES`` (5) on every API replica by
``src/services/scheduled_sync.py`` (``register_job``), and callable on demand
(``run_abuse_guard_once``). Several replicas running at once are safe: the
block is placed atomically per key in the database and the alert is deduped
there (``spend_guard_claim_alert``).

Alerts go through the spend guard channel (log + Sentry + email to
``SPEND_GUARD_ALERT_EMAIL``), once per key per rule per hour. They carry the
key id and its last four characters, never the key.

Synchronous (Supabase client); the scheduler runs it in a thread.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from src.services.abuse_guard import blocks, settings
from src.services.abuse_guard.detector import (
    RULE_FLOOD,
    RULE_REQUEST_BURST,
    RULE_TOKEN_BURST,
    Detection,
    evaluate,
)
from src.services.spend_guard import alerts

logger = logging.getLogger(__name__)

KIND_KEY_ABUSE = "key_abuse_detected"
STATE_SCOPE = "abuse_guard"
JOB_NAME = "abuse_guard"

ACTION_BLOCKED = "blocked"
ACTION_ESCALATED = "escalated"
ACTION_ALREADY_BLOCKED = "already_blocked"
ACTION_EXEMPT = "exempt"
ACTION_AUTO_BLOCK_OFF = "auto_block_off"
ACTION_BLOCK_FAILED = "block_failed"

_status: dict[str, Any] = {"last_run_time": None, "last_summary": None, "last_error": None}


def lift_path(api_key_id: int) -> str:
    return f"/admin/abuse-guard/blocks/{api_key_id}/lift"


def detect(now: datetime | None = None) -> list[Detection]:
    """Current detections. Reads only: no block, no alert."""
    from src.db import abuse_guard as db

    th = settings.thresholds()
    rows = db.key_activity(th.flood_fails_per_hour, th.token_burst_15m, th.request_burst_15m)
    return evaluate(rows, th, settings.exempt_key_ids())


def _rule_line(d: Detection, rule: str) -> str:
    th = settings.thresholds()
    if rule == RULE_FLOOD:
        return (
            f"Rule flood: {d.failed_60m:,} failed of {d.requests_60m:,} requests in 60 min "
            f"({d.fail_share_60m:.0%} failed; thresholds {th.flood_fails_per_hour:,} failed "
            f"and {th.flood_fail_share:.0%})"
        )
    if rule == RULE_TOKEN_BURST:
        return (
            f"Rule token_burst: {d.tokens_15m:,} tokens in 15 min "
            f"(threshold {th.token_burst_15m:,})"
        )
    if rule == RULE_REQUEST_BURST:
        return (
            f"Rule request_burst: {d.requests_15m:,} requests in 15 min "
            f"(threshold {th.request_burst_15m:,})"
        )
    return f"Rule {rule}"


def _action_line(outcome: dict[str, Any]) -> str:
    action = outcome["action"]
    until = outcome.get("expires_at")
    if action == ACTION_ESCALATED:
        return (
            f"Action: block ESCALATED to {settings.ESCALATED_BLOCK_MINUTES // 60}h "
            f"(until {until}): the key tripped again while blocked or within "
            f"{settings.ESCALATION_WINDOW_MINUTES // 60}h of its last block."
        )
    if action == ACTION_BLOCKED:
        return f"Action: key temporarily blocked for {outcome.get('minutes')} min (until {until})."
    if action == ACTION_ALREADY_BLOCKED:
        return f"Action: key is already blocked (until {until})."
    if action == ACTION_EXEMPT:
        return "Action: none. The key is on ABUSE_GUARD_EXEMPT_KEY_IDS (reported, never blocked)."
    if action == ACTION_AUTO_BLOCK_OFF:
        return "Action: none. ABUSE_GUARD_AUTO_BLOCK is off."
    return "Action: block FAILED, check the logs and block the key by hand."


def build_alert(
    d: Detection, rule: str, last4: str | None, outcome: dict[str, Any]
) -> alerts.SpendAlert:
    """The alert for one key and one rule. Key id and last four only."""
    action = outcome["action"]
    tail = f"...{last4}" if last4 else "unknown"
    models = ", ".join(f"{m['model']} ({m['requests']:,})" for m in d.top_models[:3]) or "none"
    lines = [
        f"API key id {d.api_key_id} (last 4: {tail}), user id {d.user_id}",
        _rule_line(d, rule),
        f"Last 15 min: {d.requests_15m:,} requests, {d.failed_15m:,} failed, "
        f"{d.tokens_15m:,} tokens",
        f"Last 60 min: {d.requests_60m:,} requests, {d.failed_60m:,} failed, "
        f"{d.tokens_60m:,} tokens, {d.distinct_models_60m} models",
        f"First / last request in the window: {d.first_request_at} / {d.last_request_at}",
        f"Top models: {models}",
        _action_line(outcome),
    ]
    if outcome.get("redis_written") is False:
        lines.append(
            "The block could not be written to Redis; it is enforced from the database "
            "and re-written on the next run."
        )
    if action in (ACTION_BLOCKED, ACTION_ESCALATED, ACTION_ALREADY_BLOCKED):
        lines.append(f"Lift the block: POST {lift_path(d.api_key_id)} (admin).")
    lines.append(
        "To report this key without blocking it, add its id to ABUSE_GUARD_EXEMPT_KEY_IDS."
    )
    escalated = bool(outcome.get("escalated"))
    return alerts.SpendAlert(
        kind=KIND_KEY_ABUSE,
        # A first block and an escalation are separate notices.
        subject=f"key:{d.api_key_id}:{rule}" + (":escalated" if escalated else ""),
        title=(
            f"API key {d.api_key_id} ({tail}): {rule}"
            + (", block escalated to 24h" if action == ACTION_ESCALATED else "")
        ),
        amount_usd=None,
        lines=lines,
        details={
            **d.to_dict(),
            "rule": rule,
            "key_last4": last4,
            "action": action,
            "block": {k: outcome.get(k) for k in ("block_id", "expires_at", "escalated")},
            "lift": f"POST {lift_path(d.api_key_id)}",
        },
        cooldown_s=settings.ALERT_COOLDOWN_SECONDS,
    )


def _place_block(d: Detection) -> dict[str, Any]:
    """Block the key for a detection. Returns the outcome; never raises."""
    from src.db import abuse_guard as db

    minutes = settings.block_minutes()
    try:
        block = db.place_block(
            d.api_key_id,
            d.user_id,
            d.rules[0],
            d.numbers(),
            minutes,
            escalated_minutes=settings.ESCALATED_BLOCK_MINUTES,
            escalation_window_minutes=settings.ESCALATION_WINDOW_MINUTES,
            observed_at=d.observed_at,
        )
    except Exception as e:  # noqa: BLE001 - the alert below still goes out
        logger.error("Abuse guard: could not block key id %s: %s", d.api_key_id, type(e).__name__)
        return {"action": ACTION_BLOCK_FAILED, "error": type(e).__name__}

    placed = bool(block.get("placed"))
    escalated = bool(block.get("escalated"))
    if not placed:
        action = ACTION_ALREADY_BLOCKED
    elif escalated:
        action = ACTION_ESCALATED
    else:
        action = ACTION_BLOCKED
    outcome: dict[str, Any] = {
        "action": action,
        "block_id": block.get("block_id"),
        "expires_at": block.get("expires_at"),
        "escalated": escalated,
        "minutes": settings.ESCALATED_BLOCK_MINUTES if escalated else minutes,
    }
    if block.get("active", True):
        outcome["redis_written"] = blocks.write_redis(d.api_key_id, block.get("expires_at"))
    if placed:
        db.write_key_audit(
            d.user_id,
            d.api_key_id,
            db.AUDIT_BLOCK_PLACED,
            {
                "source": "abuse_guard",
                "rule": d.rules[0],
                "rules": list(d.rules),
                "block_id": block.get("block_id"),
                "expires_at": block.get("expires_at"),
                "escalated": escalated,
                "requests_15m": d.requests_15m,
                "tokens_15m": d.tokens_15m,
                "requests_60m": d.requests_60m,
                "failed_60m": d.failed_60m,
            },
        )
        logger.warning(
            "Abuse guard: key id %s blocked until %s (rule=%s, escalated=%s)",
            d.api_key_id,
            block.get("expires_at"),
            d.rules[0],
            escalated,
        )
    return outcome


def act(d: Detection, last4: str | None = None) -> dict[str, Any]:
    """Block (unless exempt or auto-block is off) and alert for one detection."""
    if d.exempt:
        outcome: dict[str, Any] = {"action": ACTION_EXEMPT}
    elif not settings.auto_block():
        outcome = {"action": ACTION_AUTO_BLOCK_OFF}
    else:
        outcome = _place_block(d)
    sent = 0
    for rule in d.rules:
        try:
            if alerts.deliver(build_alert(d, rule, last4, outcome)).claimed:
                sent += 1
        except Exception as e:  # noqa: BLE001 - one failed alert must not stop the run
            logger.error("Abuse guard: alert delivery failed: %s", type(e).__name__)
    outcome["alerts_sent"] = sent
    return outcome


def sync_active_blocks_to_redis() -> int:
    """Re-write every block in force to Redis (repairs a flushed or late Redis)."""
    from src.db import abuse_guard as db

    latest: dict[int, float] = {}
    for row in db.active_blocks():
        expiry = blocks.to_epoch(row.get("expires_at"))
        key_id = row.get("api_key_id")
        if expiry is None or key_id is None:
            continue
        latest[int(key_id)] = max(expiry, latest.get(int(key_id), 0.0))
    return sum(1 for key_id, expiry in latest.items() if blocks.write_redis(key_id, expiry))


def run_abuse_guard_once(now: datetime | None = None) -> dict[str, Any]:
    """One full run. ``ok`` is False when something could not be checked or a
    block failed, never only because a key was detected."""
    from src.db import abuse_guard as db

    now = now or datetime.now(UTC)
    summary: dict[str, Any] = {"ran_at": now.isoformat(), "errors": [], "detections": []}
    counts = {
        "detected": 0,
        "blocked": 0,
        "escalated": 0,
        "exempt": 0,
        "alerts_sent": 0,
        "block_failures": 0,
    }

    detections: list[Detection] = []
    try:
        detections = detect(now)
    except Exception as e:  # noqa: BLE001
        logger.error("Abuse guard: activity read failed: %s", type(e).__name__)
        summary["errors"].append(f"activity: {type(e).__name__}")

    info: dict[int, dict[str, Any]] = {}
    if detections:
        try:
            info = db.key_info([d.api_key_id for d in detections])
        except Exception as e:  # noqa: BLE001 - the alert goes out without the last four
            logger.warning("Abuse guard: key lookup failed: %s", type(e).__name__)

    for d in detections:
        key = info.get(d.api_key_id) or {}
        if d.user_id is None and key.get("user_id") is not None:
            d.user_id = int(key["user_id"])
        outcome = act(d, key.get("last4"))
        counts["detected"] += 1
        counts["alerts_sent"] += outcome.get("alerts_sent", 0)
        counts["blocked"] += outcome["action"] in (ACTION_BLOCKED, ACTION_ESCALATED)
        counts["escalated"] += outcome["action"] == ACTION_ESCALATED
        counts["exempt"] += outcome["action"] == ACTION_EXEMPT
        counts["block_failures"] += outcome["action"] == ACTION_BLOCK_FAILED
        summary["detections"].append({**d.to_dict(), "key_last4": key.get("last4"), **outcome})

    try:
        summary["blocks_synced_to_redis"] = sync_active_blocks_to_redis()
    except Exception as e:  # noqa: BLE001
        logger.warning("Abuse guard: block sync to Redis failed: %s", type(e).__name__)
        summary["errors"].append(f"block_sync: {type(e).__name__}")

    summary.update(counts)
    summary["ok"] = not summary["errors"] and counts["block_failures"] == 0
    try:
        from src.db import spend_guard as state_db

        state_db.save_state(STATE_SCOPE, summary, now)
    except Exception as e:  # noqa: BLE001 - the snapshot is for the admin page only
        logger.warning("Abuse guard: could not save state: %s", type(e).__name__)
    logger.info(
        "Abuse guard run: detected=%s blocked=%s escalated=%s exempt=%s alerts_sent=%s errors=%s",
        counts["detected"],
        counts["blocked"],
        counts["escalated"],
        counts["exempt"],
        counts["alerts_sent"],
        summary["errors"],
    )
    return summary


async def run_scheduled_abuse_guard() -> None:
    """Run one pass in a worker thread and record the job run."""
    from src.services.ops.job_runs import record_job_run

    now = datetime.now(UTC)
    _status["last_run_time"] = now
    try:
        summary = await asyncio.to_thread(run_abuse_guard_once, now)
        _status["last_summary"] = summary
        _status["last_error"] = None
        record_job_run(
            JOB_NAME,
            ok=bool(summary.get("ok")),
            error=None if summary.get("ok") else "abuse guard run had errors",
            summary={k: v for k, v in summary.items() if k != "detections"},
            duration_ms=int((datetime.now(UTC) - now).total_seconds() * 1000),
        )
    except Exception as e:  # noqa: BLE001
        _status["last_error"] = type(e).__name__
        logger.error("Abuse guard run EXCEPTION: %s", type(e).__name__)
        record_job_run(
            JOB_NAME,
            ok=False,
            error=type(e).__name__,
            duration_ms=int((datetime.now(UTC) - now).total_seconds() * 1000),
        )


def register_job(scheduler: Any) -> bool:
    """Add the job to an APScheduler instance. False when the guard is off or
    the job could not be added (never raises: the caller's own jobs must start)."""
    if not settings.enabled():
        logger.info("Abuse guard DISABLED: ABUSE_GUARD_ENABLED=false")
        return False
    try:
        from apscheduler.triggers.interval import IntervalTrigger

        scheduler.add_job(
            run_scheduled_abuse_guard,
            trigger=IntervalTrigger(minutes=settings.INTERVAL_MINUTES),
            id=JOB_NAME,
            name="Key Abuse Guard Job",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(UTC) + timedelta(seconds=90),
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Abuse guard job could not be scheduled: %s", type(e).__name__)
        return False
    logger.info("Abuse guard job scheduled (interval: %s min)", settings.INTERVAL_MINUTES)
    return True


def get_status() -> dict[str, Any]:
    """In-process status of the job (this replica only)."""
    last = _status["last_run_time"]
    return {
        "last_run_time": last.isoformat() if last else None,
        "last_summary": _status["last_summary"],
        "last_error": _status["last_error"],
    }
