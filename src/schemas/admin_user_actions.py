"""Request schemas for the superadmin user actions (src/routes/admin_user_actions.py)."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.@+-]{1,63}$")


class AdminUpdateUserRequest(BaseModel):
    """PUT /admin/users/{user_id}. Only these three fields can be changed here."""

    model_config = ConfigDict(extra="forbid")

    username: str | None = None
    email: EmailStr | None = None
    is_active: bool | None = None

    @field_validator("username")
    @classmethod
    def _username(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not _USERNAME_RE.match(v):
            raise ValueError(
                "username must be 2-64 characters: letters, digits, spaces and _ . @ + -"
            )
        return v

    @field_validator("email")
    @classmethod
    def _email(cls, v: str | None) -> str | None:
        return v.strip().lower() if v else v

    @model_validator(mode="after")
    def _at_least_one(self) -> AdminUpdateUserRequest:
        if self.username is None and self.email is None and self.is_active is None:
            raise ValueError("Send at least one of username, email, is_active")
        return self


class AdminDisableTrialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: int = Field(..., ge=1)


class RateLimitDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests_per_minute: int = Field(..., ge=1, le=100_000)
    requests_per_hour: int = Field(..., ge=1, le=10_000_000)
    requests_per_day: int = Field(..., ge=1, le=100_000_000)
    tokens_per_minute: int = Field(..., ge=1, le=100_000_000)
    tokens_per_hour: int = Field(..., ge=1, le=10_000_000_000)
    tokens_per_day: int = Field(..., ge=1, le=100_000_000_000)


class RateLimitSystemThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_requests_per_minute: int = Field(..., ge=1, le=100_000)
    max_requests_per_hour: int = Field(..., ge=1, le=10_000_000)
    max_requests_per_day: int = Field(..., ge=1, le=100_000_000)
    max_tokens_per_minute: int = Field(..., ge=1, le=100_000_000)
    max_tokens_per_hour: int = Field(..., ge=1, le=10_000_000_000)
    max_tokens_per_day: int = Field(..., ge=1, le=100_000_000_000)


class RateLimitAlertThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    warning_percentage: int = Field(..., ge=1, le=100)
    critical_percentage: int = Field(..., ge=1, le=100)
    auto_ban_threshold: int = Field(..., ge=1, le=100)


class RateLimitEnforcementSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    grace_period_minutes: int = Field(..., ge=0, le=1440)
    auto_reset_hours: int = Field(..., ge=1, le=720)
    max_violations_before_ban: int = Field(..., ge=1, le=1000)


_WINDOWS = ("minute", "hour", "day")


class RateLimitSystemConfig(BaseModel):
    """PUT /admin/rate-limits/config body: the admin panel's SystemConfig."""

    model_config = ConfigDict(extra="forbid")

    default_rate_limits: RateLimitDefaults
    system_thresholds: RateLimitSystemThresholds
    alert_thresholds: RateLimitAlertThresholds
    enforcement_settings: RateLimitEnforcementSettings

    @model_validator(mode="after")
    def _consistent(self) -> RateLimitSystemConfig:
        d = self.default_rate_limits
        t = self.system_thresholds
        problems: list[str] = []
        for unit in ("requests", "tokens"):
            values = [getattr(d, f"{unit}_per_{w}") for w in _WINDOWS]
            if not (values[0] <= values[1] <= values[2]):
                problems.append(f"default {unit} limits must not shrink from minute to hour to day")
            caps = [getattr(t, f"max_{unit}_per_{w}") for w in _WINDOWS]
            if not (caps[0] <= caps[1] <= caps[2]):
                problems.append(f"{unit} thresholds must not shrink from minute to hour to day")
            for w in _WINDOWS:
                if getattr(d, f"{unit}_per_{w}") > getattr(t, f"max_{unit}_per_{w}"):
                    problems.append(f"default {unit}_per_{w} is above max_{unit}_per_{w}")
        a = self.alert_thresholds
        if a.warning_percentage >= a.critical_percentage:
            problems.append("warning_percentage must be below critical_percentage")
        if problems:
            raise ValueError("; ".join(problems))
        return self
