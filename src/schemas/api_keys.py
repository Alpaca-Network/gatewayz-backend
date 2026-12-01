from datetime import datetime

from pydantic import BaseModel


class CreateApiKeyRequest(BaseModel):
    key_name: str
    environment_tag: str = "live"
    scope_permissions: dict[str, list[str]] | None = None
    expiration_days: int | None = None
    max_requests: int | None = None
    ip_allowlist: list[str] | None = None
    domain_referrers: list[str] | None = None
    action: str = "create"
    # "validator" = no-logging mode (src/services/key_purpose.py); None/"general" = normal.
    purpose: str | None = None
    # Dollar spending cap (src/services/billing/key_spend_limit.py). None = no cap.
    spend_limit_usd: float | None = None
    # "daily" | "monthly" | "total"; defaults to "monthly".
    spend_limit_period: str | None = None


class ApiKeyResponse(BaseModel):
    id: int
    # Masked ("gw_live_...a1b2"). The full key is only in the create/rotate response.
    api_key: str
    last4: str | None = None
    key_name: str
    environment_tag: str
    scope_permissions: dict[str, list[str]]
    is_active: bool
    is_primary: bool
    expiration_date: str | None = None
    days_remaining: int | None = None
    max_requests: int | None = None
    requests_used: int
    requests_remaining: int | None = None
    usage_percentage: float | None = None
    ip_allowlist: list[str]
    domain_referrers: list[str]
    created_at: str | None = None
    updated_at: str | None = None
    last_used_at: str | None = None
    purpose: str = "general"
    spend_limit_usd: float | None = None
    spend_limit_period: str = "monthly"
    # Spent in the current period; only computed for a key with a cap.
    spend_used_usd: float | None = None


class ListApiKeysResponse(BaseModel):
    status: str
    total_keys: int
    keys: list[ApiKeyResponse]


class DeleteApiKeyRequest(BaseModel):
    confirmation: str = "DELETE"


class DeleteApiKeyResponse(BaseModel):
    status: str
    message: str
    deleted_key_id: int
    timestamp: str


class UpdateApiKeyRequest(BaseModel):
    key_name: str | None = None
    scope_permissions: dict[str, list[str]] | None = None
    expiration_days: int | None = None
    max_requests: int | None = None
    ip_allowlist: list[str] | None = None
    domain_referrers: list[str] | None = None
    is_active: bool | None = None
    action: str | None = None
    environment_tag: str | None = None
    # "validator" turns no-logging mode on; "general" turns it off; None leaves it.
    purpose: str | None = None
    # A number sets the dollar cap; an explicit null clears it; omitted leaves it.
    spend_limit_usd: float | None = None
    # "daily" | "monthly" | "total"; None/omitted leaves it.
    spend_limit_period: str | None = None


class UpdateApiKeyResponse(BaseModel):
    status: str
    message: str
    updated_key: ApiKeyResponse
    timestamp: datetime
    # Only set by action="rotate": the new key, shown this once.
    new_api_key: str | None = None


class ApiKeyUsageResponse(BaseModel):
    api_key: str
    key_name: str
    total_requests: int
    total_tokens: int
    total_cost: float
    requests_today: int
    tokens_today: int
    cost_today: float
    last_request_time: str | None = None
    is_active: bool
