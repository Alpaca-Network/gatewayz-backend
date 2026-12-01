"""Spend guard kill switch: disable a provider key when its spend is measurably
not Gatewayz's.

Triggers (only on numbers the provider actually reported, never on an
``error`` or ``unverifiable`` finding):

- ``provider_gap``: the reconciliation gap (provider-reported spend minus
  Gatewayz-recorded provider cost) in any window exceeds
  ``SPEND_GUARD_KILL_GAP_USD`` (default $10);
- ``provider_daily_ceiling``: the provider-reported spend over the last day
  exceeds ``SPEND_GUARD_DAILY_CEILING_<PROVIDER>_USD`` (optional).

With ``SPEND_GUARD_KILL_SWITCH`` off (default) a trigger only alerts. On:

1. ``spend_guard_engage_provider_stop`` claims the stop; exactly one caller
   across replicas gets ``engaged``. Already active or inside the re-arm hold
   after an admin clear: nothing happens (no second disable, no loop).
2. The emergency stop goes on in this process at once (other replicas within
   ``emergency_stop.REFRESH_SECONDS``): Gatewayz stops using its own key.
3. The provider key is disabled through the provider's Admin API.
4. One alert (log + Sentry + email) says what was disabled and how to restore.

If the database is unreachable the switch still acts (stop in memory, key
disabled, alert sent): a duplicate action later is better than a running leak.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from src.config import Config
from src.services.spend_guard import alerts, emergency_stop
from src.services.spend_guard.detectors import FINDING_ALERT, FINDING_OK, ProviderFinding
from src.services.spend_guard.provider_costs import STATUS_REPORTED, ProviderCostReport

logger = logging.getLogger(__name__)

TRIGGER_GAP = "provider_gap"
TRIGGER_CEILING = "provider_daily_ceiling"

KIND_KILL = "provider_kill_switch"
KIND_CEILING = "provider_daily_ceiling"

CLEAR_PATH = "POST /admin/spend-guard/provider-stops/{provider}/clear"

OUTCOME_ENGAGED = "engaged"
OUTCOME_ALREADY_ACTIVE = "already_active"
OUTCOME_REARM_HOLD = "rearm_hold"
OUTCOME_DISARMED = "switch_off"


@dataclass
class Trigger:
    kind: str
    provider: str
    amount_usd: float
    threshold_usd: float
    description: str


@dataclass
class KillOutcome:
    provider: str
    state: str
    triggers: list[Trigger] = field(default_factory=list)
    disable: dict[str, Any] | None = None
    persisted: bool = True


def _money(value: float | None) -> str:
    return f"${(value or 0.0):,.2f}"


def daily_ceiling(provider: str) -> float | None:
    attr = f"SPEND_GUARD_DAILY_CEILING_{provider.upper().replace('-', '_')}_USD"
    value = getattr(Config, attr, None)
    try:
        value = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return value if value and value > 0 else None


def evaluate_triggers(report: ProviderCostReport, finding: ProviderFinding) -> list[Trigger]:
    """Kill triggers for one provider. Empty unless the provider reported numbers."""
    if report.status != STATUS_REPORTED or finding.status not in (FINDING_OK, FINDING_ALERT):
        return []
    triggers = []
    kill_gap = float(Config.SPEND_GUARD_KILL_GAP_USD)
    worst = max(finding.windows, key=lambda w: w.gap_usd, default=None)
    if worst is not None and worst.gap_usd > kill_gap:
        triggers.append(
            Trigger(
                kind=TRIGGER_GAP,
                provider=finding.provider,
                amount_usd=round(worst.gap_usd, 6),
                threshold_usd=kill_gap,
                description=(
                    f"{worst.label} gap {_money(worst.gap_usd)}: provider reported "
                    f"{_money(worst.provider_usd)}, Gatewayz recorded "
                    f"{_money(worst.gatewayz_provider_cost_usd)} (kill threshold "
                    f"{_money(kill_gap)})"
                ),
            )
        )
    ceiling = daily_ceiling(finding.provider)
    if ceiling is not None and report.day_usd is not None and report.day_usd > ceiling:
        triggers.append(
            Trigger(
                kind=TRIGGER_CEILING,
                provider=finding.provider,
                amount_usd=round(float(report.day_usd), 6),
                threshold_usd=ceiling,
                description=(
                    f"provider-reported spend over the last day {_money(report.day_usd)} "
                    f"exceeds the daily ceiling {_money(ceiling)}"
                ),
            )
        )
    return triggers


def _restore_lines(provider: str, restore: str | None) -> list[str]:
    rotate = restore or "Rotate the provider key and redeploy."
    clear = CLEAR_PATH.format(provider=provider)
    hours = float(Config.SPEND_GUARD_KILL_REARM_HOURS)
    return [
        "To restore: find the source of the spend in the provider console (usage by key).",
        f"Then: {rotate}",
        f"Clear the stop (admin): {clear}. The switch stays disarmed for {hours:g}h after.",
    ]


def _kill_alert(outcome: KillOutcome) -> alerts.SpendAlert:
    provider = outcome.provider
    disable = outcome.disable or {}
    key_desc = "key"
    if disable.get("key_id"):
        key_desc = f"key {disable['key_id']}"
        if disable.get("key_name"):
            key_desc += f" ({disable['key_name']})"
    if disable.get("ok"):
        provider_line = f"Provider side: {key_desc} {disable.get('action')}."
        title = f"{provider}: kill switch fired, Gatewayz provider {key_desc} disabled"
    else:
        provider_line = (
            f"Provider side: key NOT disabled ({disable.get('action')}: "
            f"{disable.get('detail')}). Disable it by hand now."
        )
        title = f"{provider}: kill switch fired, provider key NOT disabled (manual action needed)"
    lines = [f"Trigger: {t.description}" for t in outcome.triggers]
    lines += [
        provider_line,
        f"Gatewayz side: emergency stop on; requests that would use the Gatewayz {provider} "
        "key fail with HTTP 503 provider_disabled (other providers keep serving).",
    ]
    if not outcome.persisted:
        lines.append(
            "WARNING: the stop could not be saved to the database; only this replica "
            "is stopped until it is."
        )
    lines += _restore_lines(provider, disable.get("restore"))
    return alerts.SpendAlert(
        kind=KIND_KILL,
        subject=provider,
        title=title,
        amount_usd=max((t.amount_usd for t in outcome.triggers), default=None),
        lines=lines,
        details={
            "provider": provider,
            "triggers": [t.__dict__ for t in outcome.triggers],
            "disable": disable,
            "stop_persisted": outcome.persisted,
        },
    )


def ceiling_alert(trigger: Trigger) -> alerts.SpendAlert:
    return alerts.SpendAlert(
        kind=KIND_CEILING,
        subject=trigger.provider,
        title=(
            f"{trigger.provider}: {_money(trigger.amount_usd)} spent in a day, over the "
            f"{_money(trigger.threshold_usd)} ceiling"
        ),
        amount_usd=trigger.amount_usd,
        lines=[trigger.description],
        details=trigger.__dict__,
    )


def switch_off_line() -> str:
    return (
        "Kill switch is off (SPEND_GUARD_KILL_SWITCH=false): nothing was disabled. "
        "Above the kill threshold this would disable the provider key."
    )


def act(
    provider: str,
    triggers: list[Trigger],
    *,
    disablers: dict[str, Any] | None = None,
    send_fn=None,
) -> KillOutcome | None:
    """Engage the stop and disable the key (switch on), once. None without triggers."""
    if not triggers:
        return None
    if not Config.SPEND_GUARD_KILL_SWITCH:
        return KillOutcome(provider, OUTCOME_DISARMED, triggers)
    if emergency_stop.is_provider_stopped(provider):
        return KillOutcome(provider, OUTCOME_ALREADY_ACTIVE, triggers)

    from src.db import spend_guard as db

    primary = triggers[0]
    details = {"triggers": [t.__dict__ for t in triggers]}
    persisted = True
    try:
        state = db.engage_provider_stop(provider, primary.kind, primary.amount_usd, details)
    except Exception as e:  # noqa: BLE001 - act anyway; see module docstring
        logger.error(
            "Spend guard: could not save the %s stop (%s); acting anyway",
            provider,
            type(e).__name__,
        )
        state, persisted = OUTCOME_ENGAGED, False

    if state == OUTCOME_ALREADY_ACTIVE:
        emergency_stop.mark_stopped(provider, {"trigger_kind": primary.kind})
        return KillOutcome(provider, state, triggers)
    if state != OUTCOME_ENGAGED:
        logger.warning("Spend guard: %s kill switch in re-arm hold; not acting", provider)
        return KillOutcome(provider, state, triggers)

    emergency_stop.mark_stopped(provider, {"trigger_kind": primary.kind})

    from src.services.spend_guard.provider_keys import disable_provider_key

    result = disable_provider_key(provider, disablers).to_dict()
    outcome = KillOutcome(provider, OUTCOME_ENGAGED, triggers, result, persisted)
    if persisted:
        try:
            db.record_stop_outcome(provider, result)
        except Exception as e:  # noqa: BLE001 - the alert carries it anyway
            logger.warning(
                "Spend guard: could not save %s stop outcome: %s", provider, type(e).__name__
            )
    (send_fn or alerts.send)(_kill_alert(outcome))
    return outcome
