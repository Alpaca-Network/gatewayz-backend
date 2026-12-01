"""Provider cost-API fetchers and the provider registry for the spend guard.

Each fetcher asks a provider's own organization cost API how much was spent
in one or more time windows. The runner then compares that with what Gatewayz
recorded for requests it served on that provider over the *same* windows.

Coverage:

- ``anthropic``: Usage and Cost Analytics API,
  ``GET /v1/organizations/analytics/cost`` (beta header
  ``analytics-usage-cost-2026-08-24``), with an Admin API key
  (``ANTHROPIC_ADMIN_KEY``, ``sk-ant-admin...``). Amounts are decimal strings
  in cents. Data typically lands within 4 hours (up to 24), so windows end at
  the response's ``data_refreshed_at`` (rounded down to the hour), never at
  "now": comparing a lagging provider number with a complete Gatewayz number
  would hide a leak.
- ``openai``: Costs API, ``GET /v1/organization/costs``, with an Admin key
  (``OPENAI_ADMIN_KEY``). Daily buckets only, amounts in dollars
  (``amount.value``). One window: since the previous UTC midnight.
- Every other provider: no cost API integrated, reported as ``unverifiable``.
  The spend guard never reports those as ok.

API shapes were checked against the providers' published docs; the parts
that could not be confirmed are marked ``UNVERIFIED`` below and parsed
defensively (unknown shapes raise ``ProviderCostError`` -> status ``error``,
never a silent zero).

No credential is ever logged or returned: errors carry the HTTP status only,
never the response body.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

logger = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 20.0
MAX_PAGES = 20

ANTHROPIC_COST_URL = "https://api.anthropic.com/v1/organizations/analytics/cost"
ANTHROPIC_VERSION = "2026-10-21"
ANTHROPIC_ANALYTICS_BETA = "analytics-usage-cost-2026-08-24"

OPENAI_COSTS_URL = "https://api.openai.com/v1/organization/costs"

STATUS_REPORTED = "reported"
STATUS_UNVERIFIABLE = "unverifiable"
STATUS_ERROR = "error"

# Provider slugs (providers.slug) Gatewayz routes to that have no cost API
# wired into the spend guard. Any other slug seen with recorded cost is added
# at run time, so a new provider is never silently skipped.
UNVERIFIABLE_PROVIDERS: dict[str, str] = dict.fromkeys(
    (
        "google-vertex",
        "xai",
        "deepseek",
        "alibaba",
        "moonshot",
        "minimax",
        "xiaomi",
        "zai",
        "deepinfra",
        "novita",
        "together",
        "fireworks",
        "groq",
        "cerebras",
        "featherless",
        "openrouter",
        "opencode",
    ),
    "no provider cost API integrated",
)


class ProviderCostError(Exception):
    """A provider cost API call failed or returned a shape we do not understand."""


@dataclass(frozen=True)
class CostWindow:
    """Provider-reported spend over [start, end)."""

    label: str
    start: datetime
    end: datetime
    provider_usd: float


@dataclass
class ProviderCostReport:
    provider: str
    status: str
    windows: list[CostWindow] = field(default_factory=list)
    reason: str | None = None
    source: str | None = None
    data_refreshed_at: datetime | None = None
    # Provider-reported spend over (at most) the last day, for the optional
    # daily ceiling: Anthropic's 24h window, OpenAI's bucket for the current
    # UTC day. None when not reported.
    day_usd: float | None = None


HttpGet = Callable[[str, dict[str, str], list[tuple[str, str]]], httpx.Response]


def _default_http_get(url: str, headers: dict[str, str], params: list[tuple[str, str]]):
    return httpx.get(url, headers=headers, params=params, timeout=HTTP_TIMEOUT_SECONDS)


def _floor_hour(ts: datetime) -> datetime:
    return ts.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ProviderCostError(f"unexpected amount value type: {type(value).__name__}")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as e:
        raise ProviderCostError("unparseable amount value") from e


def _get_json(http_get: HttpGet, url: str, headers, params) -> dict[str, Any]:
    try:
        response = http_get(url, headers, params)
    except httpx.HTTPError as e:
        raise ProviderCostError(f"request failed: {type(e).__name__}") from e
    status = response.status_code
    if status in (401, 403):
        raise ProviderCostError(f"credential rejected (HTTP {status})")
    if status >= 400:
        raise ProviderCostError(f"HTTP {status}")
    try:
        body = response.json()
    except ValueError as e:
        raise ProviderCostError("response was not JSON") from e
    if not isinstance(body, dict):
        raise ProviderCostError("response was not a JSON object")
    return body


class AnthropicCostFetcher:
    slug = "anthropic"
    credential_env = "ANTHROPIC_ADMIN_KEY"
    source = "GET /v1/organizations/analytics/cost"

    def __init__(self, admin_key: str | None, http_get: HttpGet | None = None):
        self._key = admin_key
        self._http_get = http_get or _default_http_get

    def _query(self, start: datetime, end: datetime) -> tuple[Decimal, datetime | None]:
        """Total cost in USD over [start, end) and the response's data_refreshed_at.

        No ``time_bucket_width`` and no ``group_by[]``: per the docs each
        combination of group values is one row covering the whole range, so
        the rows (normally one) are summed. Pagination follows ``next_page``
        while ``has_more`` (UNVERIFIED for this endpoint: the docs say paging
        carries over from the legacy reports, which take ``page=<next_page>``).
        """
        headers = {
            "x-api-key": self._key or "",
            "anthropic-version": ANTHROPIC_VERSION,
            "anthropic-beta": ANTHROPIC_ANALYTICS_BETA,
        }
        base = [("starting_at", _iso(start)), ("ending_at", _iso(end)), ("limit", "1000")]
        total_cents = Decimal(0)
        refreshed: datetime | None = None
        page: str | None = None
        for _ in range(MAX_PAGES):
            params = base + ([("page", page)] if page else [])
            body = _get_json(self._http_get, ANTHROPIC_COST_URL, headers, params)
            rows = body.get("data")
            if not isinstance(rows, list):
                raise ProviderCostError("response has no data list")
            for row in rows:
                total_cents += _anthropic_row_cents(row)
            refreshed = _parse_ts(body.get("data_refreshed_at")) or refreshed
            page = body.get("next_page")
            if not body.get("has_more") or not page:
                break
        else:
            raise ProviderCostError(f"more than {MAX_PAGES} pages")
        return total_cents / Decimal(100), refreshed

    def fetch(self, now: datetime) -> ProviderCostReport:
        if not self._key:
            return ProviderCostReport(
                provider=self.slug,
                status=STATUS_UNVERIFIABLE,
                reason=f"{self.credential_env} not set",
                source=self.source,
            )
        end = _floor_hour(now)
        day_usd, refreshed = self._query(end - timedelta(hours=24), end)
        effective_end = end
        if refreshed is not None and _floor_hour(refreshed) < end:
            effective_end = _floor_hour(refreshed)
            day_usd, _ = self._query(effective_end - timedelta(hours=24), effective_end)
        hour_usd, _ = self._query(effective_end - timedelta(hours=1), effective_end)
        return ProviderCostReport(
            provider=self.slug,
            status=STATUS_REPORTED,
            source=self.source,
            data_refreshed_at=refreshed,
            day_usd=float(day_usd),
            windows=[
                CostWindow(
                    "1h", effective_end - timedelta(hours=1), effective_end, float(hour_usd)
                ),
                CostWindow(
                    "24h", effective_end - timedelta(hours=24), effective_end, float(day_usd)
                ),
            ],
        )


def _anthropic_row_cents(row: Any) -> Decimal:
    """Cents in one analytics/cost row: ``{"cost": {"currency": "USD", "amount": "41280.000000"}}``
    ("41280.000000" is $412.80 per the docs)."""
    if not isinstance(row, dict):
        raise ProviderCostError("cost row is not an object")
    cost = row.get("cost")
    if not isinstance(cost, dict) or "amount" not in cost:
        raise ProviderCostError("cost row has no cost.amount")
    currency = str(cost.get("currency") or "USD").upper()
    if currency != "USD":
        raise ProviderCostError(f"unexpected currency {currency}")
    return _to_decimal(cost["amount"])


class OpenAICostFetcher:
    slug = "openai"
    credential_env = "OPENAI_ADMIN_KEY"
    source = "GET /v1/organization/costs"

    def __init__(self, admin_key: str | None, http_get: HttpGet | None = None):
        self._key = admin_key
        self._http_get = http_get or _default_http_get

    def fetch(self, now: datetime) -> ProviderCostReport:
        """Spend since the previous UTC midnight (24-48h) in daily buckets.

        Response shape (from OpenAI's API reference; UNVERIFIED against a live
        call): ``{"object": "page", "data": [{"object": "bucket", "start_time":
        <unix>, "end_time": <unix>, "results": [{"object":
        "organization.costs.result", "amount": {"value": 0.06, "currency":
        "usd"}, ...}]}], "has_more": false, "next_page": null}`` with
        ``amount.value`` in dollars. ``bucket_width`` accepts only ``1d``.
        """
        if not self._key:
            return ProviderCostReport(
                provider=self.slug,
                status=STATUS_UNVERIFIABLE,
                reason=f"{self.credential_env} not set",
                source=self.source,
            )
        now = now.astimezone(UTC)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        headers = {"Authorization": f"Bearer {self._key}"}
        base = [
            ("start_time", str(int(start.timestamp()))),
            ("end_time", str(int(now.timestamp()))),
            ("bucket_width", "1d"),
            ("limit", "7"),
        ]
        today_start = int((start + timedelta(days=1)).timestamp())
        total = Decimal(0)
        today = Decimal(0)
        page: str | None = None
        for _ in range(MAX_PAGES):
            params = base + ([("page", page)] if page else [])
            body = _get_json(self._http_get, OPENAI_COSTS_URL, headers, params)
            buckets = body.get("data")
            if not isinstance(buckets, list):
                raise ProviderCostError("response has no data list")
            for bucket in buckets:
                amount = _openai_bucket_usd(bucket)
                total += amount
                if _bucket_start(bucket) >= today_start:
                    today += amount
            page = body.get("next_page")
            if not body.get("has_more") or not page:
                break
        else:
            raise ProviderCostError(f"more than {MAX_PAGES} pages")
        return ProviderCostReport(
            provider=self.slug,
            status=STATUS_REPORTED,
            source=self.source,
            day_usd=float(today),
            windows=[CostWindow("since_prev_utc_midnight", start, now, float(total))],
        )


def _bucket_start(bucket: dict[str, Any]) -> int:
    value = bucket.get("start_time")
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ProviderCostError("cost bucket has no numeric start_time")
    return int(value)


def _openai_bucket_usd(bucket: Any) -> Decimal:
    if not isinstance(bucket, dict):
        raise ProviderCostError("cost bucket is not an object")
    results = bucket.get("results")
    if not isinstance(results, list):
        raise ProviderCostError("cost bucket has no results list")
    total = Decimal(0)
    for result in results:
        amount = result.get("amount") if isinstance(result, dict) else None
        if not isinstance(amount, dict) or "value" not in amount:
            raise ProviderCostError("cost result has no amount.value")
        currency = str(amount.get("currency") or "usd").lower()
        if currency != "usd":
            raise ProviderCostError(f"unexpected currency {currency}")
        total += _to_decimal(amount["value"])
    return total


def build_fetchers(http_get: HttpGet | None = None) -> list:
    """The fetchers for every provider with a cost API, keyed from Config."""
    from src.config import Config

    return [
        AnthropicCostFetcher(Config.ANTHROPIC_ADMIN_KEY, http_get),
        OpenAICostFetcher(Config.OPENAI_ADMIN_KEY, http_get),
    ]


def fetch_report(fetcher, now: datetime) -> ProviderCostReport:
    """Run one fetcher; any failure becomes an ``error`` report, never a crash or a zero."""
    try:
        return fetcher.fetch(now)
    except ProviderCostError as e:
        return ProviderCostReport(
            provider=fetcher.slug, status=STATUS_ERROR, reason=str(e), source=fetcher.source
        )
    except Exception as e:  # noqa: BLE001 - one provider must not stop the others
        # No exc_info: the frames hold request headers (the admin key).
        logger.error("Spend guard: %s cost fetch crashed: %s", fetcher.slug, type(e).__name__)
        return ProviderCostReport(
            provider=fetcher.slug,
            status=STATUS_ERROR,
            reason=f"unexpected {type(e).__name__}",
            source=fetcher.source,
        )
