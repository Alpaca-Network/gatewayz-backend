"""Sign-up guard admin endpoints (src/services/signup_guard.py).

GET /admin/signup-guard: settings, decision counts by reason over the last 24
hours and 7 days, and the email domains and client-address hashes with the
most sign-ups. Addresses appear only as keyed hashes.

GET /admin/signup-guard/retro: read-only counts of existing accounts that the
domain rules would have gated. Changes nothing.

POST /admin/signup-guard/users/{user_id}/grant-trial: give a gated account the
standard sign-up grant (once; a ledger entry is written for the credits).

GET/POST /admin/signup-guard/blocked-domains and
DELETE /admin/signup-guard/blocked-domains/{domain}: the operator-managed list.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field

from src.security.deps import require_admin_or_env_key
from src.services import signup_guard

logger = logging.getLogger(__name__)

router = APIRouter()

_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
# Namespace for the idempotency key of the trial ledger entry (one per account).
_GRANT_NAMESPACE = uuid.UUID("6f1f4f0e-5a0b-4c58-9d1e-2b7a53c1a9d4")


def _actor(admin_user: dict[str, Any]) -> str:
    actor = admin_user.get("email") or admin_user.get("id") or admin_user.get("auth") or "admin"
    return f"admin:{actor}"


def _clean_domain(value: str) -> str:
    domain = signup_guard.normalize_domain(value.rsplit("@", 1)[-1])
    if "." not in domain or not _DOMAIN_RE.match(domain):
        raise HTTPException(status_code=422, detail="Not a valid domain")
    return domain


@router.get("/admin/signup-guard", tags=["admin"])
async def get_signup_guard(
    top: int = Query(10, ge=1, le=100, description="How many domains and address hashes to list"),
    _admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    from src.db import signup_guard as db

    now = datetime.now(UTC)
    try:
        last_24h, last_7d = await asyncio.gather(
            asyncio.to_thread(db.summary, now - timedelta(hours=24), top),
            asyncio.to_thread(db.summary, now - timedelta(days=7), top),
        )
    except Exception as e:  # noqa: BLE001
        logger.error("signup guard summary read failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Sign-up decisions unavailable")
    return {
        "success": True,
        "data": {
            "config": signup_guard.config_snapshot(),
            "last_24h": last_24h,
            "last_7d": last_7d,
        },
    }


@router.get("/admin/signup-guard/retro", tags=["admin"])
async def get_signup_guard_retro(
    top: int = Query(50, ge=1, le=500, description="How many domains to list"),
    _admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    """Counts of existing accounts each rule would have gated. Read-only."""
    from src.db import signup_guard as db
    from src.utils.security_validators import BLOCKED_EMAIL_DOMAINS, TEMPORARY_EMAIL_DOMAINS

    s = signup_guard.settings()
    try:
        table = await asyncio.to_thread(signup_guard.table_blocked_domains, True)
        blocked = sorted(
            TEMPORARY_EMAIL_DOMAINS | BLOCKED_EMAIL_DOMAINS | set(s.env_blocked_domains) | table
        )
        report = await asyncio.to_thread(
            db.retro,
            blocked,
            sorted(signup_guard.major_domains(s)),
            sorted(signup_guard.PLACEHOLDER_EMAIL_DOMAINS),
            s.max_per_domain_per_day,
            top,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("signup guard retro read failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Retro report unavailable")
    return {
        "success": True,
        "data": {
            **report,
            "domain_day_cap": s.max_per_domain_per_day,
            "blocked_domains_checked": len(blocked),
            "not_computable": {
                "ip_velocity": "no client address was recorded for existing accounts",
                "no_verified_identity": (
                    "linked identities of existing accounts are not stored; "
                    "placeholder_email is the nearest measure"
                ),
            },
            "read_only": True,
        },
    }


@router.post("/admin/signup-guard/users/{user_id}/grant-trial", tags=["admin"])
async def grant_trial(
    request: Request,
    user_id: int = Path(..., ge=1),
    admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    """Give a gated account the standard sign-up grant. Safe to repeat."""
    from src.config import usage_limits
    from src.db import signup_guard as db
    from src.db import users as users_db
    from src.db.audit import record_audit
    from src.db.credit_transactions import TransactionType

    actor = _actor(admin_user)
    try:
        decision = await asyncio.to_thread(db.get_decision, user_id)
    except Exception as e:  # noqa: BLE001
        logger.error("signup guard decision read failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Sign-up decisions unavailable")
    if decision is None:
        raise HTTPException(status_code=404, detail="No sign-up decision for this account")
    if decision.get("decision") != signup_guard.DECISION_GATED:
        raise HTTPException(status_code=409, detail="This account was not gated at sign-up")
    if decision.get("trial_granted_at"):
        return {
            "success": True,
            "data": {
                "user_id": user_id,
                "granted": False,
                "already_granted": True,
                "trial_granted_at": decision.get("trial_granted_at"),
            },
        }

    try:
        claimed = await asyncio.to_thread(db.claim_trial_grant, user_id, actor)
    except Exception as e:  # noqa: BLE001
        logger.error("signup guard grant claim failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Sign-up decisions unavailable")
    if not claimed:
        # Another request granted it between the read and the claim.
        return {
            "success": True,
            "data": {"user_id": user_id, "granted": False, "already_granted": True},
        }

    amount = float(usage_limits.TRIAL_CREDITS_AMOUNT)
    ledger_entry = False
    if amount > 0:
        try:
            await asyncio.to_thread(
                lambda: users_db.add_credits_to_user(
                    user_id=user_id,
                    credits=amount,
                    transaction_type=TransactionType.TRIAL,
                    description="Sign-up trial granted by an admin",
                    metadata={"source": "signup_guard", "sign_up_reason": decision.get("reason")},
                    created_by=actor,
                    request_id=str(uuid.uuid5(_GRANT_NAMESPACE, f"signup-trial:{user_id}")),
                )
            )
            ledger_entry = True
        except Exception as e:  # noqa: BLE001 - undo the claim so it can be retried
            logger.error("signup guard trial grant failed: %s", type(e).__name__)
            try:
                await asyncio.to_thread(db.release_trial_grant, user_id)
            except Exception as release_error:  # noqa: BLE001
                logger.error("signup guard grant release failed: %s", type(release_error).__name__)
            raise HTTPException(status_code=503, detail="Credit grant failed; nothing was granted")

    signup_guard.forget_user(user_id)
    record_audit(
        admin_user,
        action="signup_guard.trial_granted",
        target_type="user",
        target_id=user_id,
        request=request,
        metadata={"credits": amount, "sign_up_reason": decision.get("reason")},
    )
    logger.warning("Signup guard: trial granted to user %s by an admin", user_id)
    return {
        "success": True,
        "data": {
            "user_id": user_id,
            "granted": True,
            "already_granted": False,
            "credits_granted": amount,
            "ledger_entry": ledger_entry,
        },
    }


@router.get("/admin/signup-guard/blocked-domains", tags=["admin"])
async def list_blocked_domains(
    _admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    from src.db import signup_guard as db

    try:
        rows = await asyncio.to_thread(db.list_blocked_domains)
    except Exception as e:  # noqa: BLE001
        logger.error("signup guard domain read failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Blocked domains unavailable")
    return {
        "success": True,
        "data": {
            "domains": rows,
            "env_domains": list(signup_guard.settings().env_blocked_domains),
        },
    }


class BlockedDomainRequest(BaseModel):
    domain: str = Field(..., min_length=3, max_length=253, description="Email domain to block")
    reason: str | None = Field(None, max_length=500, description="Why (kept on the row)")


@router.post("/admin/signup-guard/blocked-domains", tags=["admin"])
async def add_blocked_domain(
    request: Request,
    body: BlockedDomainRequest = Body(...),
    admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    """Block a domain and its subdomains from the free sign-up grant."""
    from src.db import signup_guard as db
    from src.db.audit import record_audit

    domain = _clean_domain(body.domain)
    if domain in signup_guard.major_domains():
        raise HTTPException(status_code=422, detail="A major email provider cannot be blocked")
    actor = _actor(admin_user)
    try:
        row = await asyncio.to_thread(db.add_blocked_domain, domain, body.reason, actor)
    except Exception as e:  # noqa: BLE001
        logger.error("signup guard domain write failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Blocked domains unavailable")
    await asyncio.to_thread(signup_guard.table_blocked_domains, True)
    record_audit(
        admin_user,
        action="signup_guard.domain_blocked",
        target_type="email_domain",
        target_id=domain,
        request=request,
        metadata={"reason": body.reason},
    )
    return {"success": True, "data": row}


@router.delete("/admin/signup-guard/blocked-domains/{domain}", tags=["admin"])
async def remove_blocked_domain(
    request: Request,
    domain: str = Path(..., min_length=3, max_length=253),
    admin_user: dict[str, Any] = Depends(require_admin_or_env_key),
) -> dict[str, Any]:
    from src.db import signup_guard as db
    from src.db.audit import record_audit

    domain = _clean_domain(domain)
    try:
        removed = await asyncio.to_thread(db.remove_blocked_domain, domain)
    except Exception as e:  # noqa: BLE001
        logger.error("signup guard domain delete failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Blocked domains unavailable")
    if not removed:
        raise HTTPException(status_code=404, detail="Domain is not on the list")
    await asyncio.to_thread(signup_guard.table_blocked_domains, True)
    record_audit(
        admin_user,
        action="signup_guard.domain_unblocked",
        target_type="email_domain",
        target_id=domain,
        request=request,
    )
    return {"success": True, "data": {"domain": domain, "removed": removed}}
