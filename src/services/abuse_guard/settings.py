"""Key abuse guard settings, read from the environment on every call.

All thresholds have defaults; a value that cannot be parsed falls back to the
default with a warning rather than stopping the application.
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict, dataclass
from typing import Any

logger = logging.getLogger(__name__)

# How often the scheduled job runs.
INTERVAL_MINUTES = 5
# A key that trips again while blocked, or within the window after its last
# block, is blocked for this long instead of ABUSE_GUARD_BLOCK_MINUTES.
ESCALATED_BLOCK_MINUTES = 24 * 60
ESCALATION_WINDOW_MINUTES = 24 * 60
# One alert per key per rule per hour.
ALERT_COOLDOWN_SECONDS = 3600
MAX_MANUAL_BLOCK_MINUTES = 7 * 24 * 60

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class Thresholds:
    flood_fails_per_hour: int = 600
    flood_fail_share: float = 0.8
    token_burst_15m: int = 5_000_000
    request_burst_15m: int = 3000

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _number(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Abuse guard: %s is not a number, using default %s", name, default)
        return default
    if value != value or value < 0:  # NaN or negative
        logger.warning("Abuse guard: %s is out of range, using default %s", name, default)
        return default
    return value


def _flag(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


def enabled() -> bool:
    """Master switch for the scheduled job and the request gate."""
    return _flag("ABUSE_GUARD_ENABLED", True)


def auto_block() -> bool:
    return _flag("ABUSE_GUARD_AUTO_BLOCK", True)


def block_minutes() -> int:
    return max(1, int(_number("ABUSE_GUARD_BLOCK_MINUTES", 60)))


def thresholds() -> Thresholds:
    defaults = Thresholds()
    return Thresholds(
        flood_fails_per_hour=int(
            _number("ABUSE_GUARD_FLOOD_FAILS_PER_HOUR", defaults.flood_fails_per_hour)
        ),
        flood_fail_share=min(
            1.0, _number("ABUSE_GUARD_FLOOD_FAIL_SHARE", defaults.flood_fail_share)
        ),
        token_burst_15m=int(_number("ABUSE_GUARD_TOKEN_BURST_15M", defaults.token_burst_15m)),
        request_burst_15m=int(_number("ABUSE_GUARD_REQUEST_BURST_15M", defaults.request_burst_15m)),
    )


def exempt_key_ids() -> set[int]:
    """Key ids that are reported but never blocked (ABUSE_GUARD_EXEMPT_KEY_IDS)."""
    out: set[int] = set()
    for part in (os.environ.get("ABUSE_GUARD_EXEMPT_KEY_IDS") or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            logger.warning("Abuse guard: ignoring a non-numeric exempt key id")
    return out


def snapshot() -> dict[str, Any]:
    """Current settings for the admin page (no secrets are involved)."""
    return {
        "enabled": enabled(),
        "auto_block": auto_block(),
        "block_minutes": block_minutes(),
        "escalated_block_minutes": ESCALATED_BLOCK_MINUTES,
        "escalation_window_minutes": ESCALATION_WINDOW_MINUTES,
        "interval_minutes": INTERVAL_MINUTES,
        "alert_cooldown_seconds": ALERT_COOLDOWN_SECONDS,
        "thresholds": thresholds().to_dict(),
        "exempt_key_ids": sorted(exempt_key_ids()),
    }
