"""Public contact / lead form for gatewayz.ai: POST /v1/contact.

Replaces the beta-landing ``send-contact-email`` Supabase edge function, which
ran in a Lovable-hosted project Gatewayz cannot administer (it never had a
Resend key, so no lead was ever emailed). Same request shape, so the landing
site only changes the URL it posts to.

Flow: validate -> bot trap -> rate limits -> save to ``contact_submissions``
(Gatewayz Supabase, service role) -> notify the inbox through Resend
(``src.services.email.send_email``). A lead is saved even when the email fails;
the response says whether the notification went out.

Rate limits are counted from ``contact_submissions`` itself, so they hold
across workers and restarts: 60 per hour overall, 5 per hour per client IP
(stored only as a sha256), 3 per day per email address.
"""

from __future__ import annotations

import hashlib
import html
import logging
import os
import re
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from src.config.supabase_config import get_supabase_client
from src.services.auth_rate_limiting import get_client_ip
from src.services.email import send_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/contact", tags=["contact"])

_DEFAULT_RECIPIENT = "hello@gatewayz.ai"
GLOBAL_PER_HOUR = 60
PER_IP_PER_HOUR = 5
PER_EMAIL_PER_DAY = 3

# Deliberately simple: one @, no spaces, a dot in the domain. Resend rejects the rest.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ContactRequest(BaseModel):
    firstName: str = Field(..., min_length=1, max_length=100)
    lastName: str = Field(..., min_length=1, max_length=100)
    email: str = Field(..., max_length=255)
    company: str | None = Field(default=None, max_length=200)
    subject: str = Field(..., min_length=1, max_length=500)
    message: str = Field(..., min_length=10, max_length=5000)
    pageUrl: str | None = Field(default=None, max_length=2000)
    userAgent: str | None = Field(default=None, max_length=500)
    # Hidden field people never see; bots that fill every input fill it too.
    website: str | None = Field(default=None, max_length=500)

    @field_validator("firstName", "lastName", "subject", "message", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v):
        if not isinstance(v, str) or not _EMAIL_RE.match(v.strip()):
            raise ValueError("invalid_email")
        return v.strip()


def _too_many(message: str) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail={"error": {"message": message, "type": "rate_limit_error", "code": "rate_limited"}},
    )


def _ip_hash(request: Request) -> str | None:
    try:
        ip = get_client_ip(request)
    except Exception:
        return None
    if not ip or ip == "unknown":
        return None
    return hashlib.sha256(ip.encode()).hexdigest()


def _count(client, since: datetime, column: str | None = None, value: str | None = None) -> int:
    """Rows since ``since`` (optionally where column == value). Fails open: a count
    error never blocks a real lead, it is logged instead."""
    try:
        q = (
            client.table("contact_submissions")
            .select("id", count="exact")
            .gte("created_at", since.isoformat())
        )
        if column:
            q = q.eq(column, value)
        return int(q.limit(1).execute().count or 0)
    except Exception as e:  # noqa: BLE001
        logger.warning("contact: rate-limit count failed (%s)", type(e).__name__)
        return 0


def _notification_html(body: ContactRequest) -> str:
    e = html.escape
    rows = [
        f"<p><strong>Name:</strong> {e(body.firstName)} {e(body.lastName)}</p>",
        f"<p><strong>Email:</strong> {e(body.email)}</p>",
    ]
    if body.company:
        rows.append(f"<p><strong>Company:</strong> {e(body.company)}</p>")
    rows += [
        f"<p><strong>Subject:</strong> {e(body.subject)}</p>",
        "<p><strong>Message:</strong></p>",
        f"<p>{e(body.message).replace(chr(10), '<br>')}</p>",
        "<hr>",
        f"<p><strong>Page:</strong> {e(body.pageUrl or '')}</p>",
        f"<p><strong>Submitted:</strong> {datetime.now(UTC).isoformat()}</p>",
    ]
    return "<h2>New contact form submission</h2>" + "".join(rows)


@router.post("")
def submit_contact(body: ContactRequest, request: Request) -> dict:
    # A filled hidden field means a bot: answer as if it worked, store nothing.
    if body.website:
        return {"success": True}

    client = get_supabase_client()
    now = datetime.now(UTC)
    hour_ago = now - timedelta(hours=1)
    ip_hash = _ip_hash(request)
    email_norm = body.email.lower()

    if _count(client, hour_ago) >= GLOBAL_PER_HOUR:
        raise _too_many("Too many requests, please try again later.")
    if ip_hash and _count(client, hour_ago, "ip_hash", ip_hash) >= PER_IP_PER_HOUR:
        raise _too_many("Too many requests from this network, please try again later.")
    if _count(client, now - timedelta(days=1), "email", email_norm) >= PER_EMAIL_PER_DAY:
        raise _too_many("Too many requests for this email, please try again later.")

    row = {
        "first_name": body.firstName,
        "last_name": body.lastName,
        "email": email_norm,
        "company": body.company or None,
        "subject": body.subject,
        "message": body.message,
        "page_url": body.pageUrl,
        "user_agent": (body.userAgent or request.headers.get("User-Agent") or "")[:500] or None,
        "ip_hash": ip_hash,
        "source": "gatewayz.ai",
    }
    try:
        saved = client.table("contact_submissions").insert(row).execute()
        submission_id = (saved.data or [{}])[0].get("id")
    except Exception as e:  # noqa: BLE001
        logger.error("contact: failed to save submission (%s)", type(e).__name__)
        raise HTTPException(
            status_code=500,
            detail={
                "error": {
                    "message": "Failed to save submission",
                    "type": "server_error",
                    "code": "save_failed",
                }
            },
        ) from e

    result = send_email(
        to=os.environ.get("CONTACT_RECIPIENT_EMAIL") or _DEFAULT_RECIPIENT,
        subject=f"Contact form: {body.subject}"[:200],
        html=_notification_html(body),
        reply_to=body.email,
        tags=[{"name": "category", "value": "contact_form"}],
    )

    if submission_id:
        try:
            client.table("contact_submissions").update(
                {"email_sent": result.sent, "email_error": result.error}
            ).eq("id", submission_id).execute()
        except Exception as e:  # noqa: BLE001
            logger.warning("contact: could not record email status (%s)", type(e).__name__)

    # No personal data in logs: the submission itself is in contact_submissions.
    logger.info(
        "contact: submission saved id=%s email_sent=%s err=%s",
        submission_id,
        result.sent,
        result.error,
    )
    return {"success": True, "saved": True, "email_sent": result.sent}
