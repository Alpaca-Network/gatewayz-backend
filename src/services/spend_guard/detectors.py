"""Pure spend guard detectors: numbers in, findings out. No I/O.

Units
-----
``chat_completion_requests.cost_usd`` and ``credit_transactions`` usage are
what the customer was billed: provider cost times ``PRICING_MARKUP`` (see
``src/services/pricing/pricing.py``). The provider reconciliation divides the
recorded amount by the markup to get Gatewayz's view of the provider cost.
That is an estimate: a failover re-price (``_loss_proof_cost_split``) or a
markup change inside the window shifts it slightly, which the dollar threshold
absorbs.

Unbacked usage
--------------
For each account with usage in the last 24h:

- ``usage`` = ledger charges + served requests with a cost and no matching
  charge + the unbilled part of balance-draining charges (all at billed price);
- ``paid`` = lifetime settled payments (Stripe and crypto ``payments`` rows),
  excluding rows described as ``Test...`` (written by automated tests).
  Subscription allowance grants do not count: their ledger rows carry no
  Stripe invoice id, so they cannot be tied to money received
  (migration 20261201130000);
- ``cover`` = max(0, paid - lifetime usage before the window): paid money not
  already used up before the window;
- ``unbacked`` = max(0, usage - cover).

So trial, bonus, coupon, admin-granted and subscription-allowance credit, and
anything served without a charge, count as unbacked; usage paid for with money
does not.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from src.services.spend_guard.provider_costs import (
    STATUS_ERROR,
    STATUS_REPORTED,
    STATUS_UNVERIFIABLE,
    ProviderCostReport,
)

FINDING_OK = "ok"
FINDING_ALERT = "alert"
FINDING_UNVERIFIABLE = STATUS_UNVERIFIABLE
FINDING_ERROR = STATUS_ERROR


def _markup(markup: float) -> float:
    return markup if markup and markup > 0 else 1.0


@dataclass
class WindowFinding:
    label: str
    start: str
    end: str
    provider_usd: float
    gatewayz_billed_usd: float
    gatewayz_provider_cost_usd: float
    gap_usd: float
    over_threshold: bool


@dataclass
class ProviderFinding:
    provider: str
    status: str
    reason: str | None = None
    source: str | None = None
    data_refreshed_at: str | None = None
    windows: list[WindowFinding] = field(default_factory=list)
    gatewayz_billed_24h_usd: float | None = None
    provider_day_usd: float | None = None
    # Kill switch state for this run (kill_switch.OUTCOME_*), None when no trigger.
    kill_switch: str | None = None

    @property
    def worst_gap_usd(self) -> float:
        return max((w.gap_usd for w in self.windows), default=0.0)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["worst_gap_usd"] = round(self.worst_gap_usd, 6)
        return data


def reconcile_provider(
    report: ProviderCostReport,
    recorded_billed_usd: dict[str, float] | None,
    markup: float,
    gap_threshold_usd: float,
) -> ProviderFinding:
    """Compare one provider's reported spend with Gatewayz's recorded cost.

    ``recorded_billed_usd`` maps each window label to the billed amount
    Gatewayz recorded for this provider over that window, or is None when the
    Gatewayz side could not be read (-> ``error``). A provider that did not
    report (no key, no API) is ``unverifiable``; one whose API failed is
    ``error``. Only a provider whose numbers were actually compared can be ``ok``.
    """
    finding = ProviderFinding(
        provider=report.provider,
        status=FINDING_ERROR,
        reason=report.reason,
        source=report.source,
        data_refreshed_at=(
            report.data_refreshed_at.isoformat() if report.data_refreshed_at else None
        ),
        provider_day_usd=report.day_usd,
    )
    if report.status == STATUS_UNVERIFIABLE:
        finding.status = FINDING_UNVERIFIABLE
        return finding
    if report.status != STATUS_REPORTED:
        finding.status = FINDING_ERROR
        return finding
    if recorded_billed_usd is None:
        finding.status = FINDING_ERROR
        finding.reason = "could not read Gatewayz recorded cost"
        return finding
    if not report.windows:
        finding.status = FINDING_ERROR
        finding.reason = "provider reported no windows"
        return finding

    m = _markup(markup)
    for window in report.windows:
        billed = float(recorded_billed_usd.get(window.label, 0.0))
        provider_cost = billed / m
        gap = float(window.provider_usd) - provider_cost
        finding.windows.append(
            WindowFinding(
                label=window.label,
                start=window.start.isoformat(),
                end=window.end.isoformat(),
                provider_usd=round(float(window.provider_usd), 6),
                gatewayz_billed_usd=round(billed, 6),
                gatewayz_provider_cost_usd=round(provider_cost, 6),
                gap_usd=round(gap, 6),
                over_threshold=gap > gap_threshold_usd,
            )
        )
    finding.status = FINDING_ALERT if any(w.over_threshold for w in finding.windows) else FINDING_OK
    return finding


def parse_exempt_ids(raw: str | None) -> frozenset[int]:
    ids = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return frozenset(ids)


@dataclass
class AccountFinding:
    user_id: int
    charged_usd: float
    uncharged_served_usd: float
    uncharged_served_count: int
    shortfall_usd: float
    shortfall_count: int
    usage_usd: float
    usage_before_usd: float
    paid_usd: float
    paid_cover_usd: float
    unbacked_usd: float
    unbilled_usd: float
    provider_cost_estimate_usd: float
    exempt: bool
    unbacked_alert: bool
    unbilled_alert: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _f(row: dict[str, Any], key: str) -> float:
    value = row.get(key)
    return float(value) if value is not None else 0.0


def evaluate_accounts(
    rows: list[dict[str, Any]],
    markup: float,
    unbacked_threshold_usd: float,
    unbilled_min_usd: float,
    exempt_ids: frozenset[int],
) -> list[AccountFinding]:
    """Rows from ``spend_guard_account_usage`` -> findings, most unbacked first."""
    m = _markup(markup)
    findings = []
    for row in rows:
        if row.get("user_id") is None:
            continue
        user_id = int(row["user_id"])
        charged = _f(row, "charged_usd")
        uncharged = _f(row, "uncharged_served_usd")
        shortfall = _f(row, "shortfall_usd")
        usage = charged + uncharged + shortfall
        before = _f(row, "usage_before_usd")
        paid = _f(row, "paid_usd")
        cover = max(0.0, paid - before)
        unbacked = max(0.0, usage - cover)
        unbilled = uncharged + shortfall
        exempt = user_id in exempt_ids
        findings.append(
            AccountFinding(
                user_id=user_id,
                charged_usd=round(charged, 6),
                uncharged_served_usd=round(uncharged, 6),
                uncharged_served_count=int(row.get("uncharged_served_count") or 0),
                shortfall_usd=round(shortfall, 6),
                shortfall_count=int(row.get("shortfall_count") or 0),
                usage_usd=round(usage, 6),
                usage_before_usd=round(before, 6),
                paid_usd=round(paid, 6),
                paid_cover_usd=round(cover, 6),
                unbacked_usd=round(unbacked, 6),
                unbilled_usd=round(unbilled, 6),
                provider_cost_estimate_usd=round(usage / m, 6),
                exempt=exempt,
                unbacked_alert=not exempt and unbacked > unbacked_threshold_usd,
                unbilled_alert=not exempt and unbilled > unbilled_min_usd,
            )
        )
    findings.sort(key=lambda f: (f.unbacked_usd, f.unbilled_usd), reverse=True)
    return findings
