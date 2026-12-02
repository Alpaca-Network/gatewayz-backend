"""Key abuse rules over per-key activity rows (``abuse_guard_key_activity``).

Pure functions: no database, no clock.

- ``flood``          failed requests in 60 min >= flood_fails_per_hour AND the
                     failed share of all requests in 60 min >= flood_fail_share
- ``token_burst``    tokens in 15 min >= token_burst_15m
- ``request_burst``  requests in 15 min >= request_burst_15m
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from src.services.abuse_guard.settings import Thresholds

RULE_FLOOD = "flood"
RULE_TOKEN_BURST = "token_burst"
RULE_REQUEST_BURST = "request_burst"
# A block placed by an admin (POST /admin/abuse-guard/blocks/{api_key_id}).
RULE_MANUAL = "manual"

RULES: tuple[str, ...] = (RULE_FLOOD, RULE_TOKEN_BURST, RULE_REQUEST_BURST)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


@dataclass
class Detection:
    api_key_id: int
    user_id: int | None
    rules: list[str]
    requests_15m: int
    failed_15m: int
    tokens_15m: int
    requests_60m: int
    failed_60m: int
    tokens_60m: int
    fail_share_60m: float
    distinct_models_60m: int
    first_request_at: str | None
    last_request_at: str | None
    top_models: list[dict[str, Any]] = field(default_factory=list)
    observed_at: str | None = None
    exempt: bool = False

    def numbers(self) -> dict[str, Any]:
        """The measurements behind the detection (stored as the block reason)."""
        return {
            "rules": list(self.rules),
            "requests_15m": self.requests_15m,
            "failed_15m": self.failed_15m,
            "tokens_15m": self.tokens_15m,
            "requests_60m": self.requests_60m,
            "failed_60m": self.failed_60m,
            "tokens_60m": self.tokens_60m,
            "fail_share_60m": self.fail_share_60m,
            "distinct_models_60m": self.distinct_models_60m,
            "first_request_at": self.first_request_at,
            "last_request_at": self.last_request_at,
            "top_models": list(self.top_models),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "api_key_id": self.api_key_id,
            "user_id": self.user_id,
            "exempt": self.exempt,
            "observed_at": self.observed_at,
            **self.numbers(),
        }


def tripped_rules(
    *,
    requests_15m: int,
    tokens_15m: int,
    requests_60m: int,
    failed_60m: int,
    thresholds: Thresholds,
) -> list[str]:
    rules: list[str] = []
    share = failed_60m / requests_60m if requests_60m > 0 else 0.0
    if (
        failed_60m > 0
        and failed_60m >= thresholds.flood_fails_per_hour
        and share >= thresholds.flood_fail_share
    ):
        rules.append(RULE_FLOOD)
    if tokens_15m > 0 and tokens_15m >= thresholds.token_burst_15m:
        rules.append(RULE_TOKEN_BURST)
    if requests_15m > 0 and requests_15m >= thresholds.request_burst_15m:
        rules.append(RULE_REQUEST_BURST)
    return rules


def _top_models(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:3]:
        if isinstance(item, dict) and item.get("model") is not None:
            out.append({"model": str(item["model"]), "requests": _int(item.get("requests"))})
    return out


def evaluate(
    rows: list[dict[str, Any]],
    thresholds: Thresholds,
    exempt_key_ids: set[int] | frozenset[int] = frozenset(),
) -> list[Detection]:
    """Detections for the rows that trip at least one rule, busiest key first."""
    detections: list[Detection] = []
    for row in rows or []:
        key_id = row.get("api_key_id")
        if key_id is None:
            continue
        requests_60m = _int(row.get("requests_60m"))
        failed_60m = _int(row.get("failed_60m"))
        requests_15m = _int(row.get("requests_15m"))
        tokens_15m = _int(row.get("tokens_15m"))
        rules = tripped_rules(
            requests_15m=requests_15m,
            tokens_15m=tokens_15m,
            requests_60m=requests_60m,
            failed_60m=failed_60m,
            thresholds=thresholds,
        )
        if not rules:
            continue
        user_id = row.get("user_id")
        detections.append(
            Detection(
                api_key_id=int(key_id),
                user_id=int(user_id) if user_id is not None else None,
                rules=rules,
                requests_15m=requests_15m,
                failed_15m=_int(row.get("failed_15m")),
                tokens_15m=tokens_15m,
                requests_60m=requests_60m,
                failed_60m=failed_60m,
                tokens_60m=_int(row.get("tokens_60m")),
                fail_share_60m=round(failed_60m / requests_60m, 4) if requests_60m else 0.0,
                distinct_models_60m=_int(row.get("distinct_models_60m")),
                first_request_at=row.get("first_request_at"),
                last_request_at=row.get("last_request_at"),
                top_models=_top_models(row.get("top_models")),
                observed_at=row.get("observed_at"),
                exempt=int(key_id) in exempt_key_ids,
            )
        )
    detections.sort(key=lambda d: (d.requests_60m, d.tokens_15m), reverse=True)
    return detections
