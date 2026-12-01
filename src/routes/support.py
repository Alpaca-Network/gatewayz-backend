"""POST /v1/support/topup-request: a user asks the team to top up a provider account.

When one of our provider accounts runs out of credit, inference answers 402 with
``error.action = {"type": "notify_admins", "endpoint": "/v1/support/topup-request"}``
(``src.utils.errors.provider_budget_action``). This is that endpoint. The team is
already alerted automatically (``src.services.provider_budget_alerts``); this lets a
user add "I need this one" with a short note.

- Auth: the caller's API key (``get_current_user``), like the other user routes.
- Rate limits (database-backed, ``claim_provider_topup_request``): 1 per user per
  provider per hour, 10 per user per day.
- Delivery: one email to ``SPEND_GUARD_ALERT_EMAIL`` (Resend) with reply-to set to the
  user's email when known. Unset: an ERROR log line, ``notified: false``.
- Logs carry the user id and provider only, never the email address or message.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from src.config import Config
from src.security.deps import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/support", tags=["support"])

PER_PROVIDER_WINDOW_SECONDS = 3600
DAILY_LIMIT = 10
MESSAGE_MAX_CHARS = 500

_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,199}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
UNSPECIFIED_PROVIDER = "unspecified"


class TopupRequest(BaseModel):
    provider: str | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=200)
    message: str | None = Field(default=None, max_length=MESSAGE_MAX_CHARS)

    @field_validator("provider", mode="before")
    @classmethod
    def _provider(cls, v: Any) -> Any:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("provider must be a string")
        v = v.strip().lower()
        if not v:
            return None
        if not _PROVIDER_RE.match(v):
            raise ValueError("invalid provider")
        return v

    @field_validator("model", mode="before")
    @classmethod
    def _model(cls, v: Any) -> Any:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("model must be a string")
        v = v.strip()
        if not v:
            return None
        if not _MODEL_RE.match(v):
            raise ValueError("invalid model")
        return v

    @field_validator("message", mode="before")
    @classmethod
    def _message(cls, v: Any) -> Any:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("message must be a string")
        v = v.strip()
        return v or None


def _provider_for(body: TopupRequest) -> str:
    """The provider named, else the model's vendor prefix, else 'unspecified'."""
    if body.provider:
        return body.provider
    if body.model and "/" in body.model:
        prefix = body.model.split("/", 1)[0].strip().lower()
        if _PROVIDER_RE.match(prefix):
            return prefix
    return UNSPECIFIED_PROVIDER


def _provider_flagged(provider: str) -> bool | None:
    """True/False: is the provider currently flagged out of credit. None: unknown."""
    if provider == UNSPECIFIED_PROVIDER:
        return None
    try:
        from src.db.provider_budget_events import list_open_outages

        return any(
            str(row.get("provider") or "").lower() == provider for row in list_open_outages()
        )
    except Exception as e:  # noqa: BLE001 - the ping must still go out
        logger.warning("topup request: outage lookup failed (%s)", type(e).__name__)
        return None


def _too_many(message: str, code: str) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail={"error": {"message": message, "type": "rate_limit_error", "code": code}},
    )


def _user_email(user: dict[str, Any]) -> str | None:
    email = str(user.get("email") or "").strip()
    return email if _EMAIL_RE.match(email) else None


def _email_parts(
    user: dict[str, Any],
    provider: str,
    body: TopupRequest,
    flagged: bool | None,
) -> tuple[str, str, str]:
    """(subject, html, text) for the admin email."""
    e = html.escape
    flagged_text = {True: "yes", False: "no", None: "unknown"}[flagged]
    rows = [
        ("User id", str(user.get("id"))),
        ("User email", _user_email(user) or "not on file"),
        ("Provider", provider),
        ("Model", body.model or "not given"),
        ("Provider currently flagged out of credit", flagged_text),
        ("Sent", datetime.now(UTC).isoformat()),
    ]
    message = body.message or ""
    html_rows = "".join(f"<li><strong>{e(k)}:</strong> {e(v)}</li>" for k, v in rows)
    html_body = (
        "<p><strong>A user asked the team to top up a provider account.</strong></p>"
        f"<ul>{html_rows}</ul>"
        + (f"<p><strong>Message:</strong></p><p>{e(message)}</p>" if message else "")
        + "<p>Current outages: GET /admin/provider-outages</p>"
    )
    text_body = "\n".join(
        [
            "A user asked the team to top up a provider account.",
            "",
            *[f"{k}: {v}" for k, v in rows],
            *(["", "Message:", message] if message else []),
            "",
            "Current outages: GET /admin/provider-outages",
        ]
    )
    subject = f"[Gatewayz] Top-up request: {provider}"
    return subject, html_body, text_body


@router.post("/topup-request")
async def request_provider_topup(
    body: TopupRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    from src.db import provider_topup_requests as db

    user_id = user.get("id")
    if user_id is None:
        raise HTTPException(status_code=401, detail="Authentication required")

    provider = _provider_for(body)
    flagged = await asyncio.to_thread(_provider_flagged, provider)

    try:
        status, request_id = await asyncio.to_thread(
            db.claim_request,
            int(user_id),
            provider,
            body.model,
            bool(flagged),
            PER_PROVIDER_WINDOW_SECONDS,
            DAILY_LIMIT,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("topup request: rate-limit claim failed (%s)", type(e).__name__)
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "message": "Could not record your request. Please try again later.",
                    "type": "server_error",
                    "code": "topup_request_unavailable",
                }
            },
        ) from e

    if status == db.STATUS_PROVIDER_LIMIT:
        raise _too_many(
            "You already pinged the team about this provider in the last hour.",
            "topup_request_provider_limit",
        )
    if status == db.STATUS_DAILY_LIMIT:
        raise _too_many(
            f"You can send up to {DAILY_LIMIT} top-up requests per day.",
            "topup_request_daily_limit",
        )

    recipient = (Config.SPEND_GUARD_ALERT_EMAIL or "").strip()
    notified = False
    if not recipient:
        logger.error(
            "topup request: SPEND_GUARD_ALERT_EMAIL not set, request %s (user %s, provider %s) "
            "not emailed",
            request_id,
            user_id,
            provider,
        )
    else:
        from src.services.email import send_email

        subject, html_body, text_body = _email_parts(user, provider, body, flagged)
        try:
            outcome = await asyncio.to_thread(
                send_email,
                to=recipient,
                subject=subject,
                html=html_body,
                text=text_body,
                tags=[{"name": "category", "value": "provider_topup_request"}],
                reply_to=_user_email(user),
            )
            notified = bool(getattr(outcome, "sent", False))
            if not notified:
                logger.error(
                    "topup request: email failed for request %s: %s",
                    request_id,
                    getattr(outcome, "error", None),
                )
        except Exception as e:  # noqa: BLE001 - the request is recorded either way
            logger.error("topup request: email failed (%s)", type(e).__name__)

    if request_id is not None:
        await asyncio.to_thread(db.mark_email_sent, request_id, notified)

    logger.info(
        "topup request: id=%s user=%s provider=%s flagged=%s notified=%s",
        request_id,
        user_id,
        provider,
        flagged,
        notified,
    )
    return {"success": True, "notified": notified}
