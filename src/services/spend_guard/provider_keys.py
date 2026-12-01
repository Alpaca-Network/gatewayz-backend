"""Disable Gatewayz's own inference key at the provider (kill switch actions).

- ``anthropic``: Admin API (``ANTHROPIC_ADMIN_KEY``).
  ``GET /v1/organizations/api_keys`` lists keys (``data[]`` of
  ``{id, name, status, partial_key_hint, workspace_id, ...}``, paged with
  ``after_id`` / ``has_more`` / ``last_id``); ``POST
  /v1/organizations/api_keys/{id}`` with ``{"status": "inactive"}``
  deactivates one. Reversible (status back to ``active``), but a key that
  leaked should be rotated, not re-activated.
- ``openai``: organization Admin API (``OPENAI_ADMIN_KEY``).
  ``GET /v1/organization/projects/{project_id}/api_keys`` lists a project's
  keys (``data[]`` of ``{id, name, redacted_value, owner, ...}``, paged with
  ``after`` / ``has_more`` / ``last_id``); ``DELETE
  .../api_keys/{key_id}`` deletes one. There is no "disable" for project
  keys, so this is irreversible: restoring means a new key.

Which key: the configured id (``SPEND_GUARD_ANTHROPIC_KEY_ID`` /
``SPEND_GUARD_OPENAI_KEY_ID``) when set and consistent with the key Gatewayz
uses, else the single key whose hint / redacted value (prefix ... suffix)
matches ``ANTHROPIC_API_KEY`` / ``OPENAI_API_KEY``. No match, or more than one:
nothing is disabled and the result says why (never a guess).

The inference key, the admin keys and the hints are never logged, returned or
put in an alert: results carry the provider key id and name only. HTTP errors
carry the status code only, never the response body.

API shapes follow the providers' published Admin API docs; nothing here was
exercised against a live organization (see docs/SPEND_GUARD.md).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 20.0
MAX_PAGES = 20

ANTHROPIC_API_KEYS_URL = "https://api.anthropic.com/v1/organizations/api_keys"
ANTHROPIC_ADMIN_VERSION = "2023-06-01"
OPENAI_PROJECTS_URL = "https://api.openai.com/v1/organization/projects"

ACTION_DEACTIVATED = "deactivated"
ACTION_DELETED = "deleted"
ACTION_ALREADY_OFF = "already_inactive"
ACTION_NOT_CONFIGURED = "not_configured"
ACTION_FAILED = "failed"

HttpRequest = Callable[..., httpx.Response]

RESTORE = {
    "anthropic": (
        "Create a new key in the Anthropic Console, set ANTHROPIC_API_KEY to it and "
        "redeploy, then clear the stop. Do not re-activate the disabled key: treat it as leaked."
    ),
    "openai": (
        "Create a new project key in the OpenAI dashboard, set OPENAI_API_KEY (and "
        "SPEND_GUARD_OPENAI_KEY_ID if used) and redeploy, then clear the stop. The old key "
        "was deleted and cannot be restored."
    ),
}
RESTORE_OTHER = "Rotate the provider key by hand, redeploy, then clear the stop."


class ProviderKeyError(Exception):
    """An admin API call failed or returned a shape we do not understand."""


@dataclass
class DisableResult:
    provider: str
    ok: bool
    action: str
    key_id: str | None = None
    key_name: str | None = None
    detail: str | None = None
    restore: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _default_http(method: str, url: str, **kwargs) -> httpx.Response:
    return httpx.request(method, url, timeout=HTTP_TIMEOUT_SECONDS, **kwargs)


def _call(http: HttpRequest, method: str, url: str, **kwargs) -> dict[str, Any]:
    try:
        response = http(method, url, **kwargs)
    except httpx.HTTPError as e:
        raise ProviderKeyError(f"request failed: {type(e).__name__}") from e
    status = response.status_code
    if status in (401, 403):
        raise ProviderKeyError(f"admin credential rejected (HTTP {status})")
    if status >= 400:
        raise ProviderKeyError(f"HTTP {status}")
    try:
        body = response.json()
    except ValueError as e:
        raise ProviderKeyError("response was not JSON") from e
    if not isinstance(body, dict):
        raise ProviderKeyError("response was not a JSON object")
    return body


def hint_matches(hint: Any, key: str | None) -> bool:
    """True when a provider hint like ``sk-ant-api03-R2D...igAA`` fits ``key``.

    Needs a prefix of 6+ and a suffix of 3+ characters, so a short or
    malformed hint never matches.
    """
    if not key or not isinstance(hint, str):
        return False
    for sep in ("...", "…"):
        if sep in hint:
            prefix, _, suffix = hint.partition(sep)
            break
    else:
        return False
    if len(prefix) < 6 or len(suffix) < 3 or len(prefix) + len(suffix) >= len(key):
        return False
    return key.startswith(prefix) and key.endswith(suffix)


def _pick(keys: list[dict[str, Any]], hint_field: str, key: str | None) -> dict[str, Any]:
    matches = [k for k in keys if hint_matches(k.get(hint_field), key)]
    if not matches:
        raise ProviderKeyError("no provider key matches the key Gatewayz uses")
    if len(matches) > 1:
        raise ProviderKeyError(
            f"{len(matches)} provider keys match the key Gatewayz uses; set the key id"
        )
    return matches[0]


class _Disabler:
    slug = ""

    def _result(
        self,
        action: str,
        *,
        ok: bool = False,
        key_id: str | None = None,
        name: str | None = None,
        detail: str | None = None,
    ) -> DisableResult:
        return DisableResult(
            provider=self.slug,
            ok=ok,
            action=action,
            key_id=key_id,
            key_name=name,
            detail=detail,
            restore=RESTORE.get(self.slug, RESTORE_OTHER),
        )


class AnthropicKeyDisabler(_Disabler):
    slug = "anthropic"

    def __init__(
        self,
        admin_key: str | None,
        inference_key: str | None,
        key_id: str | None = None,
        http: HttpRequest | None = None,
    ):
        self._admin_key = admin_key
        self._inference_key = inference_key
        self._key_id = (key_id or "").strip() or None
        self._http = http or _default_http

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._admin_key or "",
            "anthropic-version": ANTHROPIC_ADMIN_VERSION,
            "content-type": "application/json",
        }

    def _list(self) -> list[dict[str, Any]]:
        keys: list[dict[str, Any]] = []
        after: str | None = None
        for _ in range(MAX_PAGES):
            params: dict[str, Any] = {"limit": 1000}
            if after:
                params["after_id"] = after
            body = _call(
                self._http, "GET", ANTHROPIC_API_KEYS_URL, headers=self._headers(), params=params
            )
            data = body.get("data")
            if not isinstance(data, list):
                raise ProviderKeyError("api_keys response has no data list")
            keys.extend(k for k in data if isinstance(k, dict))
            after = body.get("last_id")
            if not body.get("has_more") or not after:
                return keys
        raise ProviderKeyError(f"more than {MAX_PAGES} pages of api keys")

    def _target(self) -> dict[str, Any]:
        if self._key_id:
            body = _call(
                self._http,
                "GET",
                f"{ANTHROPIC_API_KEYS_URL}/{self._key_id}",
                headers=self._headers(),
            )
            if self._inference_key and not hint_matches(
                body.get("partial_key_hint"), self._inference_key
            ):
                logger.error(
                    "Spend guard: SPEND_GUARD_ANTHROPIC_KEY_ID does not match "
                    "ANTHROPIC_API_KEY; matching by hint instead"
                )
            else:
                return body
        return _pick(self._list(), "partial_key_hint", self._inference_key)

    def disable(self) -> DisableResult:
        missing = []
        if not self._admin_key:
            missing.append("ANTHROPIC_ADMIN_KEY")
        if not self._inference_key and not self._key_id:
            missing.append("ANTHROPIC_API_KEY or SPEND_GUARD_ANTHROPIC_KEY_ID")
        if missing:
            return self._result(ACTION_NOT_CONFIGURED, detail=f"not set: {', '.join(missing)}")
        try:
            target = self._target()
            key_id = str(target.get("id") or "")
            if not key_id:
                raise ProviderKeyError("api key has no id")
            name = target.get("name")
            if target.get("status") == "inactive":
                return self._result(ACTION_ALREADY_OFF, ok=True, key_id=key_id, name=name)
            body = _call(
                self._http,
                "POST",
                f"{ANTHROPIC_API_KEYS_URL}/{key_id}",
                headers=self._headers(),
                json={"status": "inactive"},
            )
            if body.get("status") != "inactive":
                raise ProviderKeyError("update did not report status inactive")
            return self._result(ACTION_DEACTIVATED, ok=True, key_id=key_id, name=name)
        except ProviderKeyError as e:
            return self._result(ACTION_FAILED, detail=str(e))


class OpenAIKeyDisabler(_Disabler):
    slug = "openai"

    def __init__(
        self,
        admin_key: str | None,
        inference_key: str | None,
        project_id: str | None,
        key_id: str | None = None,
        http: HttpRequest | None = None,
    ):
        self._admin_key = admin_key
        self._inference_key = inference_key
        self._project_id = (project_id or "").strip() or None
        self._key_id = (key_id or "").strip() or None
        self._http = http or _default_http

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._admin_key or ''}"}

    def _keys_url(self) -> str:
        return f"{OPENAI_PROJECTS_URL}/{self._project_id}/api_keys"

    def _list(self) -> list[dict[str, Any]]:
        keys: list[dict[str, Any]] = []
        after: str | None = None
        for _ in range(MAX_PAGES):
            params: dict[str, Any] = {"limit": 100}
            if after:
                params["after"] = after
            body = _call(
                self._http, "GET", self._keys_url(), headers=self._headers(), params=params
            )
            data = body.get("data")
            if not isinstance(data, list):
                raise ProviderKeyError("api_keys response has no data list")
            keys.extend(k for k in data if isinstance(k, dict))
            after = body.get("last_id")
            if not body.get("has_more") or not after:
                return keys
        raise ProviderKeyError(f"more than {MAX_PAGES} pages of api keys")

    def _target(self) -> dict[str, Any]:
        if self._key_id:
            body = _call(
                self._http, "GET", f"{self._keys_url()}/{self._key_id}", headers=self._headers()
            )
            if self._inference_key and not hint_matches(
                body.get("redacted_value"), self._inference_key
            ):
                logger.error(
                    "Spend guard: SPEND_GUARD_OPENAI_KEY_ID does not match "
                    "OPENAI_API_KEY; matching by redacted value instead"
                )
            else:
                return body
        return _pick(self._list(), "redacted_value", self._inference_key)

    def disable(self) -> DisableResult:
        missing = [
            name
            for name, value in (
                ("OPENAI_ADMIN_KEY", self._admin_key),
                ("SPEND_GUARD_OPENAI_PROJECT_ID", self._project_id),
            )
            if not value
        ]
        if not self._inference_key and not self._key_id:
            missing.append("OPENAI_API_KEY or SPEND_GUARD_OPENAI_KEY_ID")
        if missing:
            return self._result(ACTION_NOT_CONFIGURED, detail=f"not set: {', '.join(missing)}")
        try:
            target = self._target()
            key_id = str(target.get("id") or "")
            if not key_id:
                raise ProviderKeyError("api key has no id")
            body = _call(
                self._http, "DELETE", f"{self._keys_url()}/{key_id}", headers=self._headers()
            )
            if body.get("deleted") is not True:
                raise ProviderKeyError("delete did not report deleted=true")
            return self._result(ACTION_DELETED, ok=True, key_id=key_id, name=target.get("name"))
        except ProviderKeyError as e:
            return self._result(ACTION_FAILED, detail=str(e))


def build_disablers(http: HttpRequest | None = None) -> dict[str, Any]:
    from src.config import Config

    return {
        "anthropic": AnthropicKeyDisabler(
            Config.ANTHROPIC_ADMIN_KEY,
            Config.ANTHROPIC_API_KEY,
            Config.SPEND_GUARD_ANTHROPIC_KEY_ID,
            http,
        ),
        "openai": OpenAIKeyDisabler(
            Config.OPENAI_ADMIN_KEY,
            Config.OPENAI_API_KEY,
            Config.SPEND_GUARD_OPENAI_PROJECT_ID,
            Config.SPEND_GUARD_OPENAI_KEY_ID,
            http,
        ),
    }


def disable_provider_key(provider: str, disablers: dict[str, Any] | None = None) -> DisableResult:
    """Run the provider's disabler; never raises, never returns a secret."""
    disablers = disablers if disablers is not None else build_disablers()
    disabler = disablers.get(provider)
    if disabler is None:
        return DisableResult(
            provider=provider,
            ok=False,
            action=ACTION_NOT_CONFIGURED,
            detail="no provider admin API integrated for this provider",
            restore=RESTORE_OTHER,
        )
    try:
        return disabler.disable()
    except Exception as e:  # noqa: BLE001
        # No exc_info: the frames hold request headers (the admin key).
        logger.error("Spend guard: %s key disable crashed: %s", provider, type(e).__name__)
        return DisableResult(
            provider=provider,
            ok=False,
            action=ACTION_FAILED,
            detail=f"unexpected {type(e).__name__}",
            restore=RESTORE.get(provider, RESTORE_OTHER),
        )
