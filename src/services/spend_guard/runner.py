"""The spend guard job: provider reconciliation + unbacked usage, then alerts.

Scheduled every ``SPEND_GUARD_INTERVAL_MINUTES`` (default 15) by
``src/services/scheduled_sync.py`` on every API replica; the database-backed
dedupe keeps that to one alert per (kind, subject) per cooldown.

Synchronous (Supabase client + httpx); the scheduler runs it in a thread.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from src.config import Config
from src.services.spend_guard import alerts, kill_switch
from src.services.spend_guard.detectors import (
    FINDING_ALERT,
    FINDING_ERROR,
    FINDING_OK,
    FINDING_UNVERIFIABLE,
    AccountFinding,
    ProviderFinding,
    evaluate_accounts,
    parse_exempt_ids,
    reconcile_provider,
)
from src.services.spend_guard.provider_costs import (
    UNVERIFIABLE_PROVIDERS,
    build_fetchers,
    fetch_report,
)

logger = logging.getLogger(__name__)

ACCOUNT_WINDOW = timedelta(hours=24)
# Requests from the last few minutes may not be charged yet (the charge can run
# in a background task after the response); leave them for the next run.
ACCOUNT_WINDOW_SETTLE = timedelta(minutes=5)
TOP_ACCOUNTS = 20

STATE_ACCOUNTS = "accounts"
STATE_UNVERIFIABLE = "providers_unverifiable"


def _state_scope(provider: str) -> str:
    return f"provider:{provider}"


def _money(value: float | None) -> str:
    return f"${(value or 0.0):,.2f}"


def _provider_gap_alert(finding: ProviderFinding, threshold: float) -> alerts.SpendAlert:
    lines = []
    for w in finding.windows:
        lines.append(
            f"{w.label} [{w.start} .. {w.end}]: provider reported {_money(w.provider_usd)}, "
            f"Gatewayz recorded {_money(w.gatewayz_provider_cost_usd)} provider cost "
            f"({_money(w.gatewayz_billed_usd)} billed), gap {_money(w.gap_usd)}"
        )
    lines.append(
        f"Threshold {_money(threshold)}. Spend on this provider account that did not go "
        "through Gatewayz billing: check for a leaked or shared provider key."
    )
    return alerts.SpendAlert(
        kind=alerts.KIND_PROVIDER_GAP,
        subject=finding.provider,
        title=(
            f"{finding.provider}: {_money(finding.worst_gap_usd)} of provider spend "
            "not recorded by Gatewayz"
        ),
        amount_usd=round(finding.worst_gap_usd, 6),
        lines=lines,
        details=finding.to_dict(),
    )


def _provider_error_alert(finding: ProviderFinding) -> alerts.SpendAlert:
    return alerts.SpendAlert(
        kind=alerts.KIND_PROVIDER_ERROR,
        subject=finding.provider,
        title=f"{finding.provider}: spend reconciliation failed ({finding.reason})",
        amount_usd=None,
        lines=[
            f"Reason: {finding.reason}",
            "Provider spend for this account cannot be checked until this is fixed.",
        ],
        details=finding.to_dict(),
    )


def _account_lines(f: AccountFinding) -> list[str]:
    return [
        f"Usage in the last 24h: {_money(f.usage_usd)} billed "
        f"(~{_money(f.provider_cost_estimate_usd)} provider cost)",
        f"  charged: {_money(f.charged_usd)}; served without a charge: "
        f"{_money(f.uncharged_served_usd)} ({f.uncharged_served_count} requests); "
        f"unbilled shortfall: {_money(f.shortfall_usd)} ({f.shortfall_count} charges)",
        f"Paid money: {_money(f.paid_usd)} lifetime, {_money(f.usage_before_usd)} "
        f"used before the window, {_money(f.paid_cover_usd)} left to cover it",
        f"Not backed by paid money: {_money(f.unbacked_usd)}",
    ]


def _unbacked_alert(f: AccountFinding, threshold: float) -> alerts.SpendAlert:
    return alerts.SpendAlert(
        kind=alerts.KIND_UNBACKED,
        subject=f"user:{f.user_id}",
        title=(
            f"account {f.user_id}: {_money(f.unbacked_usd)} of usage in 24h "
            "not backed by paid money"
        ),
        amount_usd=f.unbacked_usd,
        lines=[*_account_lines(f), f"Threshold {_money(threshold)}."],
        details=f.to_dict(),
    )


def _unbilled_alert(f: AccountFinding) -> alerts.SpendAlert:
    return alerts.SpendAlert(
        kind=alerts.KIND_UNBILLED,
        subject=f"user:{f.user_id}",
        title=(
            f"account {f.user_id}: {_money(f.unbilled_usd)} of usage served in 24h "
            "without a matching charge"
        ),
        amount_usd=f.unbilled_usd,
        lines=_account_lines(f),
        details=f.to_dict(),
    )


def _save_state(scope: str, payload: dict[str, Any], now: datetime) -> None:
    from src.db import spend_guard as db

    try:
        db.save_state(scope, payload, now)
    except Exception as e:  # noqa: BLE001 - the snapshot is for the admin page only
        logger.warning("Spend guard: could not save state %s: %s", scope, type(e).__name__)


def _run_kill_switch(provider: str, triggers: list) -> kill_switch.KillOutcome | None:
    if not triggers:
        return None
    try:
        return kill_switch.act(provider, triggers)
    except Exception as e:  # noqa: BLE001 - the alerts below still go out
        logger.error("Spend guard: kill switch for %s crashed: %s", provider, type(e).__name__)
        return kill_switch.KillOutcome(provider, "error", triggers)


def _kill_note(kill: kill_switch.KillOutcome | None) -> str | None:
    if kill is None:
        return None
    if kill.state == kill_switch.OUTCOME_DISARMED:
        return kill_switch.switch_off_line()
    if kill.state == kill_switch.OUTCOME_ENGAGED:
        return "Kill switch FIRED: see the separate kill switch alert."
    if kill.state == kill_switch.OUTCOME_ALREADY_ACTIVE:
        return "Kill switch: the emergency stop for this provider is already on."
    if kill.state == kill_switch.OUTCOME_REARM_HOLD:
        return "Kill switch: not acting, an admin cleared the stop recently (re-arm hold)."
    return "Kill switch: FAILED to run, check the logs and disable the key by hand."


def run_provider_reconciliation(
    now: datetime, fetchers: list | None = None
) -> list[ProviderFinding]:
    from src.db import spend_guard as db

    markup = float(Config.PRICING_MARKUP)
    threshold = float(Config.SPEND_GUARD_GAP_USD)
    findings: list[ProviderFinding] = []
    covered = set()
    for fetcher in fetchers if fetchers is not None else build_fetchers():
        covered.add(fetcher.slug)
        report = fetch_report(fetcher, now)
        recorded: dict[str, float] | None = {}
        for window in report.windows:
            try:
                by_provider = db.provider_recorded_cost(window.start, window.end)
            except Exception as e:  # noqa: BLE001
                logger.error(
                    "Spend guard: recorded cost read failed for %s: %s",
                    fetcher.slug,
                    type(e).__name__,
                )
                recorded = None
                break
            recorded[window.label] = by_provider.get(fetcher.slug, {}).get("billed_usd", 0.0)
        finding = reconcile_provider(report, recorded, markup, threshold)
        findings.append(finding)

        triggers = kill_switch.evaluate_triggers(report, finding)
        kill = _run_kill_switch(finding.provider, triggers)
        finding.kill_switch = kill.state if kill else None
        note = _kill_note(kill)

        if finding.status == FINDING_ALERT:
            gap_alert = _provider_gap_alert(finding, threshold)
            if note and any(t.kind == kill_switch.TRIGGER_GAP for t in triggers):
                gap_alert.lines.append(note)
            alerts.deliver(gap_alert)
        elif finding.status == FINDING_ERROR and report.status != FINDING_UNVERIFIABLE:
            alerts.deliver(_provider_error_alert(finding))
        for trigger in triggers:
            if trigger.kind == kill_switch.TRIGGER_CEILING:
                ceiling_alert = kill_switch.ceiling_alert(trigger)
                if note:
                    ceiling_alert.lines.append(note)
                alerts.deliver(ceiling_alert)
        _save_state(_state_scope(finding.provider), finding.to_dict(), now)

    # Providers with no cost API: listed as unverifiable, with what Gatewayz
    # recorded for them in the last 24h so the exposure is visible.
    try:
        recorded_24h = db.provider_recorded_cost(now - timedelta(hours=24), now)
    except Exception as e:  # noqa: BLE001
        logger.error("Spend guard: recorded cost read failed: %s", type(e).__name__)
        recorded_24h = None
    slugs = set(UNVERIFIABLE_PROVIDERS) | set(recorded_24h or {})
    for slug in sorted(slugs - covered):
        finding = ProviderFinding(
            provider=slug,
            status=FINDING_UNVERIFIABLE,
            reason=UNVERIFIABLE_PROVIDERS.get(slug, "no provider cost API integrated"),
            gatewayz_billed_24h_usd=(
                round(recorded_24h.get(slug, {}).get("billed_usd", 0.0), 6)
                if recorded_24h is not None
                else None
            ),
        )
        findings.append(finding)
    _save_state(
        STATE_UNVERIFIABLE,
        {"providers": [f.to_dict() for f in findings if f.provider not in covered]},
        now,
    )
    return findings


def _suspend_hook(user_id: int):
    def _hook(alert: alerts.SpendAlert) -> None:
        from src.db import spend_guard as db

        try:
            outcome = db.suspend_account_keys(user_id)
        except Exception as e:  # noqa: BLE001
            alert.lines.append(f"Auto-suspend FAILED: {type(e).__name__}")
            alert.details["auto_suspend"] = {"ok": False, "error": type(e).__name__}
            return
        keys = outcome.get("keys") or []
        revoked = int(outcome.get("revoked") or 0)
        ok = revoked >= len(keys)
        names = ", ".join(f"#{k.get('id')} {k.get('key_name') or ''}".strip() for k in keys)
        alert.lines.append(
            f"Auto-suspend {'done' if ok else 'INCOMPLETE'}: {revoked} of {len(keys)} active "
            f"API keys deactivated ({names or 'none active'}); legacy key cleared."
        )
        alert.details["auto_suspend"] = {"ok": ok, "revoked": revoked, "keys": keys}

    return _hook


def run_account_checks(now: datetime) -> tuple[list[AccountFinding], dict[str, int]]:
    from src.db import spend_guard as db

    end = now - ACCOUNT_WINDOW_SETTLE
    start = end - ACCOUNT_WINDOW
    rows = db.account_usage(start, end)
    threshold = float(Config.SPEND_GUARD_UNBACKED_USD)
    findings = evaluate_accounts(
        rows,
        markup=float(Config.PRICING_MARKUP),
        unbacked_threshold_usd=threshold,
        unbilled_min_usd=float(Config.SPEND_GUARD_UNBILLED_MIN_USD),
        exempt_ids=parse_exempt_ids(Config.SPEND_GUARD_EXEMPT_USER_IDS),
    )
    counts = {
        "accounts_over_unbacked": sum(1 for f in findings if f.unbacked_alert),
        "accounts_with_unbilled": sum(1 for f in findings if f.unbilled_alert),
        "account_alerts_sent": 0,
        "suspended": 0,
    }
    for f in findings:
        if f.unbacked_alert:
            hook = _suspend_hook(f.user_id) if Config.SPEND_GUARD_AUTO_SUSPEND else None
            result = alerts.deliver(_unbacked_alert(f, threshold), before_send=hook)
            if result.claimed:
                counts["account_alerts_sent"] += 1
                counts["suspended"] += 1 if hook else 0
        if f.unbilled_alert:
            if alerts.deliver(_unbilled_alert(f)).claimed:
                counts["account_alerts_sent"] += 1

    top_unbilled = sorted(findings, key=lambda x: x.unbilled_usd, reverse=True)[:TOP_ACCOUNTS]
    _save_state(
        STATE_ACCOUNTS,
        {
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "accounts_checked": len(findings),
            "over_unbacked_threshold": counts["accounts_over_unbacked"],
            "with_unbilled_usage": counts["accounts_with_unbilled"],
            "top_unbacked": [f.to_dict() for f in findings[:TOP_ACCOUNTS]],
            "top_unbilled": [f.to_dict() for f in top_unbilled if f.unbilled_usd > 0],
        },
        now,
    )
    return findings, counts


def run_registry_check(now: datetime) -> dict[str, Any]:
    from src.services.spend_guard.provider_registry_check import run_provider_registry_check

    return run_provider_registry_check(now)


def emergency_stop_snapshot() -> list[str]:
    from src.services.spend_guard import emergency_stop

    return emergency_stop.snapshot()["stopped_providers"]


def run_spend_guard_once(now: datetime | None = None) -> dict[str, Any]:
    """One full run. Returns a summary; ``ok`` is False whenever anything is
    wrong *or could not be checked* (an error), never only when it alerted."""
    now = now or datetime.now(UTC)
    summary: dict[str, Any] = {"ran_at": now.isoformat(), "errors": []}

    try:
        provider_findings = run_provider_reconciliation(now)
        summary["providers"] = {f.provider: f.status for f in provider_findings}
    except Exception as e:  # noqa: BLE001
        logger.error("Spend guard: provider reconciliation crashed: %s", type(e).__name__)
        summary["providers"] = {}
        summary["errors"].append(f"providers: {type(e).__name__}")

    try:
        account_findings, counts = run_account_checks(now)
        summary["accounts_checked"] = len(account_findings)
        summary.update(counts)
    except Exception as e:  # noqa: BLE001
        logger.error("Spend guard: account checks failed: %s", type(e).__name__)
        summary["errors"].append(f"accounts: {type(e).__name__}")

    try:
        registry = run_registry_check(now)
        summary["provider_registry_violations"] = registry["active_violations"]
    except Exception as e:  # noqa: BLE001
        logger.error("Spend guard: provider registry check failed: %s", type(e).__name__)
        summary["errors"].append(f"provider_registry: {type(e).__name__}")

    statuses = summary["providers"].values()
    summary["provider_alerts"] = sum(1 for s in statuses if s == FINDING_ALERT)
    summary["provider_errors"] = sum(1 for s in statuses if s == FINDING_ERROR)
    summary["providers_verified_ok"] = sum(1 for s in statuses if s == FINDING_OK)
    summary["providers_unverifiable"] = sum(1 for s in statuses if s == FINDING_UNVERIFIABLE)
    summary["provider_stops"] = sorted(emergency_stop_snapshot())
    summary["ok"] = (
        not summary["errors"]
        and not summary["provider_stops"]
        and summary["provider_alerts"] == 0
        and summary["provider_errors"] == 0
        and summary.get("accounts_over_unbacked", 0) == 0
        and summary.get("accounts_with_unbilled", 0) == 0
        and summary.get("provider_registry_violations", 0) == 0
    )
    logger.info(
        "Spend guard run: providers ok=%s alert=%s error=%s unverifiable=%s; "
        "accounts=%s over_unbacked=%s with_unbilled=%s alerts_sent=%s errors=%s",
        summary["providers_verified_ok"],
        summary["provider_alerts"],
        summary["provider_errors"],
        summary["providers_unverifiable"],
        summary.get("accounts_checked"),
        summary.get("accounts_over_unbacked", 0),
        summary.get("accounts_with_unbilled", 0),
        summary.get("account_alerts_sent", 0),
        summary["errors"],
    )
    return summary
