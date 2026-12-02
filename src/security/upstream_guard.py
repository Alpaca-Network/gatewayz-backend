"""Upstream guard: which hosts and which env var a provider's API key may use.

The ``providers`` table configures the gateway registry (base URLs, model and
chat endpoints, the name of the env var that holds each provider's key). That
is configuration, not a trust anchor: a provider key is only ever attached to a
request when BOTH of these hold, checked here against a map defined in code:

* the env var named on the row is the one this provider is allowed to read
  (``allowed_env_var``), and
* the URL is ``https``, has no userinfo, uses the default port, and its host is
  on that provider's list (``assert_upstream_allowed``).

Anything else fails closed: no key is resolved and nothing is sent.

Adding a provider, or a new host for one, is a code change to
``UPSTREAM_ALLOWLIST`` (reviewed, in git). A provider slug that is not in the
map cannot have a key resolved through the registry at all.

``tests/security/test_upstream_guard_canonical_urls.py`` checks every base URL
the provider clients are configured with against this map, so a typo here
fails CI instead of production traffic.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UpstreamPolicy:
    """What one provider slug may do with its key.

    hosts: exact hostnames, or a parent-domain suffix written with a leading
        dot (``".example.com"`` matches ``a.example.com``, not ``example.com``).
    env_var: the only env var the key may be read from. None: no key is ever
        resolved through the registry for this slug.
    host_pattern: optional anchored regex for hosts that vary by region.
    url_placeholders: non-secret config names that may appear as ``{NAME}`` in
        a URL template for this slug.
    header_config_refs: non-secret config names that may be referenced as
        ``__NAME__`` in this slug's default headers.
    inert_env_vars: names a row may carry for this slug that are never resolved
        to a key (e.g. a credentials file path used by the provider's own SDK).
    """

    hosts: tuple[str, ...]
    env_var: str | None
    host_pattern: str | None = None
    url_placeholders: tuple[str, ...] = ()
    header_config_refs: tuple[str, ...] = ()
    inert_env_vars: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# The allowlist. Hosts and env var names come from the provider client modules
# and config constants in this repository (src/services/providers/,
# src/services/connection_pool.py, src/config/config.py), not from the
# database.
# ---------------------------------------------------------------------------
UPSTREAM_ALLOWLIST: dict[str, UpstreamPolicy] = {
    # -- bespoke clients ----------------------------------------------------
    "openai": UpstreamPolicy(("api.openai.com",), "OPENAI_API_KEY"),
    "anthropic": UpstreamPolicy(("api.anthropic.com",), "ANTHROPIC_API_KEY"),
    "openrouter": UpstreamPolicy(
        ("openrouter.ai",),
        "OPENROUTER_API_KEY",
        header_config_refs=("OPENROUTER_SITE_URL", "OPENROUTER_SITE_NAME"),
    ),
    "xai": UpstreamPolicy(("api.x.ai",), "XAI_API_KEY"),
    "cerebras": UpstreamPolicy(("api.cerebras.ai",), "CEREBRAS_API_KEY"),
    "featherless": UpstreamPolicy(("api.featherless.ai",), "FEATHERLESS_API_KEY"),
    "novita": UpstreamPolicy(("api.novita.ai",), "NOVITA_API_KEY"),
    "alibaba": UpstreamPolicy(
        ("dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"),
        "ALIBABA_CLOUD_API_KEY",
    ),
    # Vertex authenticates with a service account through Google's SDK; there
    # is no bearer key to resolve, so env_var is None.
    "google-vertex": UpstreamPolicy(
        ("aiplatform.googleapis.com",),
        None,
        host_pattern=r"[a-z0-9]+(-[a-z0-9]+)*-aiplatform\.googleapis\.com",
        inert_env_vars=("GOOGLE_APPLICATION_CREDENTIALS",),
    ),
    # -- shared OpenAI-compatible adapter (adapter_configs.py) --------------
    "deepinfra": UpstreamPolicy(("api.deepinfra.com",), "DEEPINFRA_API_KEY"),
    "together": UpstreamPolicy(("api.together.xyz",), "TOGETHER_API_KEY"),
    "fireworks": UpstreamPolicy(("api.fireworks.ai",), "FIREWORKS_API_KEY"),
    "groq": UpstreamPolicy(("api.groq.com",), "GROQ_API_KEY"),
    "zai": UpstreamPolicy(("api.z.ai",), "ZAI_API_KEY"),
    "deepseek": UpstreamPolicy(("api.deepseek.com",), "DEEPSEEK_API_KEY"),
    "sambanova": UpstreamPolicy(("api.sambanova.ai",), "SAMBANOVA_API_KEY"),
    "moonshot": UpstreamPolicy(("api.moonshot.ai",), "MOONSHOT_API_KEY"),
    "minimax": UpstreamPolicy(("api.minimax.io",), "MINIMAX_API_KEY"),
    "xiaomi": UpstreamPolicy(("api.xiaomimimo.com",), "XIAOMI_API_KEY"),
    "meta": UpstreamPolicy(("api.meta.ai",), "META_API_KEY"),
    "opencode": UpstreamPolicy(("opencode.ai",), "OPENCODE_API_KEY"),
    # -- other hosts named in code ------------------------------------------
    "nosana": UpstreamPolicy(("dashboard.k8s.prd.nos.ci",), "NOSANA_API_KEY"),
    "nebius": UpstreamPolicy(("api.studio.nebius.ai",), "NEBIUS_API_KEY"),
    "cohere": UpstreamPolicy(("api.cohere.com",), "COHERE_API_KEY"),
    "huggingface": UpstreamPolicy(("router.huggingface.co",), "HUGGINGFACE_API_KEY"),
    # -- registry-only providers (no client module in this repo) -------------
    "chutes": UpstreamPolicy(("llm.chutes.ai",), "CHUTES_API_KEY"),
    "onerouter": UpstreamPolicy(("llm.infron.ai",), "ONEROUTER_API_KEY"),
    "simplismart": UpstreamPolicy(("api.simplismart.live",), "SIMPLISMART_API_KEY"),
    "modelz": UpstreamPolicy(("backend.alpacanetwork.ai",), "MODELZ_API_KEY"),
    "morpheus": UpstreamPolicy(("api.mor.org",), "MORPHEUS_API_KEY"),
    "sybil": UpstreamPolicy(("api.sybil.com",), "SYBIL_API_KEY"),
    "cloudflare-workers-ai": UpstreamPolicy(
        ("api.cloudflare.com",),
        "CLOUDFLARE_API_TOKEN",
        url_placeholders=("CLOUDFLARE_ACCOUNT_ID",),
    ),
}

# Row fields whose URL a provider key is sent to.
KEY_URL_COLUMNS = ("base_url",)
KEY_URL_METADATA_FIELDS = ("pool_base_url", "models_endpoint", "chat_completions_endpoint")

ALLOWED_HEADER_TYPES = frozenset({"bearer", "google"})

# A provider key env var looks like FOO_API_KEY or FOO_API_TOKEN, nothing else.
_PROVIDER_KEY_NAME_RE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_API_(?:KEY|TOKEN)")

# Never a provider key, whatever the suffix: platform and infrastructure
# credentials.
_DENIED_NAME_PREFIXES = (
    "SUPABASE",
    "STRIPE",
    "PRIVY",
    "RESEND",
    "ADMIN",
    "KEYRING",
    "REDIS",
    "SENTRY",
    "DATABASE",
    "JWT",
    "POSTGRES",
    "GATEWAYZ",
    "GITHUB",
    "GRAFANA",
    "METRICS",
    "AWS",
    "RAILWAY",
    "VERCEL",
)
_DENIED_NAMES = frozenset({"KEY_HASH_SALT", "USAGE_SIGNING_KEY", "API_GATEWAY_SALT"})
_DENIED_NAME_PARTS = ("PRIVATE_KEY", "_ADMIN_", "SECRET", "PASSWORD", "SALT", "SIGNING")

_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(rf"(?:{_HOST_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")
_HEADER_REF_RE = re.compile(r"__([A-Za-z0-9_]+?)__")

REASON_SLUG = "slug_not_allowlisted"
REASON_URL = "url_malformed"
REASON_SCHEME = "scheme_not_https"
REASON_USERINFO = "userinfo_in_url"
REASON_PORT = "non_default_port"
REASON_IP = "ip_literal_host"
REASON_HOST = "host_not_allowlisted"
REASON_PLACEHOLDER = "url_placeholder_not_allowed"
REASON_ENV_VAR = "env_var_not_allowed"
REASON_HEADER_REF = "header_config_ref_not_allowed"
REASON_HEADER_TYPE = "header_type_not_allowed"


class UpstreamNotAllowedError(ValueError):
    """A provider key must not be sent with this request.

    Carries only the slug, the reason code and the hostname: never the URL
    path or query, never a key.
    """

    def __init__(self, slug: str, reason: str, hostname: str | None = None):
        self.slug = safe_slug(slug)
        self.reason = reason
        self.hostname = hostname
        super().__init__(
            f"upstream not allowed for provider '{self.slug}': {reason}"
            + (f" (host {hostname})" if hostname else "")
        )


def safe_slug(slug: Any) -> str:
    """The slug if it is well formed, else a fixed marker (safe for logs)."""
    text = str(slug or "").strip().lower()
    return text if _SLUG_RE.fullmatch(text) else "invalid-slug"


def hostname_for_log(url: Any) -> str | None:
    """Best-effort hostname of *url* for logs and alerts. Never the path/query."""
    try:
        host = urlsplit(str(url)).hostname or ""
    except ValueError:
        return None
    host = re.sub(r"[^a-z0-9.:-]", "?", host.lower())[:253]
    return host or None


def get_policy(slug: Any) -> UpstreamPolicy | None:
    return UPSTREAM_ALLOWLIST.get(str(slug or "").strip().lower())


def is_provider_key_name(name: Any) -> bool:
    """True when *name* is shaped like a provider key env var and is not a
    platform or infrastructure credential."""
    if not isinstance(name, str) or not _PROVIDER_KEY_NAME_RE.fullmatch(name):
        return False
    if name in _DENIED_NAMES or name.startswith(_DENIED_NAME_PREFIXES):
        return False
    return not any(part in name for part in _DENIED_NAME_PARTS)


def allowed_env_var(slug: Any, env_var: Any) -> bool:
    """True only when *env_var* is the one env var *slug* may read its key from."""
    policy = get_policy(slug)
    if policy is None or policy.env_var is None:
        return False
    return env_var == policy.env_var and is_provider_key_name(env_var)


def env_var_acceptable_on_row(slug: Any, env_var: Any) -> bool:
    """True when a row may carry *env_var* for *slug*: the allowed key name, or
    a name that is never resolved to a key for this slug."""
    if allowed_env_var(slug, env_var):
        return True
    policy = get_policy(slug)
    return policy is not None and env_var in policy.inert_env_vars


def allowed_url_placeholder(slug: Any, name: Any) -> bool:
    policy = get_policy(slug)
    return policy is not None and name in policy.url_placeholders


def allowed_header_config_ref(slug: Any, name: Any) -> bool:
    policy = get_policy(slug)
    return policy is not None and name in policy.header_config_refs


def _host_matches(policy: UpstreamPolicy, host: str) -> bool:
    for allowed in policy.hosts:
        if allowed.startswith("."):
            if host.endswith(allowed) and len(host) > len(allowed):
                return True
        elif host == allowed:
            return True
    return bool(policy.host_pattern and re.fullmatch(policy.host_pattern, host))


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    # Dotted or bare numeric forms some resolvers accept as IPv4 (e.g. "2130706433",
    # "0x7f.1"): a real hostname's last label is never all digits / hex-prefixed.
    last = host.rsplit(".", 1)[-1]
    return last.isdigit() or last.startswith("0x")


def assert_upstream_allowed(slug: Any, url: Any) -> str:
    """Raise ``UpstreamNotAllowedError`` unless *slug*'s key may be sent to *url*.

    Requires https, a hostname on the slug's allowlist, no userinfo and the
    default port. Returns the hostname. ``{NAME}`` template placeholders are
    accepted in the path only when the slug allows that name.
    """
    policy = get_policy(slug)
    if policy is None:
        raise UpstreamNotAllowedError(slug, REASON_SLUG, hostname_for_log(url))
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise UpstreamNotAllowedError(slug, REASON_URL)
    # One parser's "path" must not be another parser's "host": refuse anything
    # outside plain printable ASCII, and backslashes.
    if any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in url) or "\\" in url:
        raise UpstreamNotAllowedError(slug, REASON_URL)
    try:
        parts = urlsplit(url)
        port = parts.port
        host = (parts.hostname or "").lower()
    except ValueError:
        raise UpstreamNotAllowedError(slug, REASON_URL) from None

    log_host = hostname_for_log(url)
    if parts.scheme.lower() != "https":
        raise UpstreamNotAllowedError(slug, REASON_SCHEME, log_host)
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise UpstreamNotAllowedError(slug, REASON_USERINFO, log_host)
    if port is not None and port != 443:
        raise UpstreamNotAllowedError(slug, REASON_PORT, log_host)
    if not host:
        raise UpstreamNotAllowedError(slug, REASON_URL)
    if parts.netloc.startswith("[") or _is_ip_literal(host):
        raise UpstreamNotAllowedError(slug, REASON_IP, log_host)
    if not _HOST_RE.fullmatch(host):
        raise UpstreamNotAllowedError(slug, REASON_HOST, log_host)
    if not _host_matches(policy, host):
        raise UpstreamNotAllowedError(slug, REASON_HOST, log_host)
    for name in _PLACEHOLDER_RE.findall(url):
        if name not in policy.url_placeholders:
            raise UpstreamNotAllowedError(slug, REASON_PLACEHOLDER, log_host)
    return host


def enforce_upstream_allowed(slug: Any, url: Any, *, source: str) -> str:
    """``assert_upstream_allowed`` for senders: on refusal, log a WARNING with
    the slug and hostname only, queue the ``provider_endpoint_blocked`` ops
    alert (one per slug per hour), and re-raise. The caller must not send."""
    try:
        return assert_upstream_allowed(slug, url)
    except UpstreamNotAllowedError as blocked:
        report_blocked(blocked, source=source)
        raise


def report_blocked(blocked: UpstreamNotAllowedError, *, source: str) -> None:
    """Log and alert a refusal. Never raises."""
    logger.warning(
        "Provider key not sent: slug=%s host=%s reason=%s source=%s",
        blocked.slug,
        blocked.hostname or "-",
        blocked.reason,
        source,
    )
    try:
        from src.services.provider_endpoint_alerts import report_provider_endpoint_blocked

        report_provider_endpoint_blocked(
            blocked.slug, reason=blocked.reason, hostname=blocked.hostname, source=source
        )
    except Exception:  # noqa: BLE001 - alerting must never break the caller
        logger.warning("Could not queue provider_endpoint_blocked alert", exc_info=True)


# ---------------------------------------------------------------------------
# Whole-row checks (write validation and the registry check job)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RowViolation:
    slug: str
    field: str
    reason: str
    hostname: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "field": self.field,
            "reason": self.reason,
            "hostname": self.hostname,
        }


def check_provider_row(
    row: dict[str, Any], *, fields: set[str] | None = None
) -> list[RowViolation]:
    """Every way *row* (a ``providers`` row or write payload) breaks the policy.

    ``fields`` limits the check to those top-level columns (a partial update);
    None checks the whole row. Returns slug, field name, reason code and
    hostname only.
    """
    slug = safe_slug(row.get("slug"))
    policy = get_policy(row.get("slug"))
    metadata = row.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}

    def wanted(column: str) -> bool:
        return fields is None or column in fields

    urls: list[tuple[str, Any]] = []
    for column in KEY_URL_COLUMNS:
        if wanted(column) and row.get(column) not in (None, ""):
            urls.append((column, row.get(column)))
    if wanted("metadata"):
        for key in KEY_URL_METADATA_FIELDS:
            if metadata.get(key) not in (None, ""):
                urls.append((f"metadata.{key}", metadata.get(key)))

    env_var = row.get("api_key_env_var") if wanted("api_key_env_var") else None
    raw_headers = metadata.get("default_headers") if wanted("metadata") else None
    header_type = metadata.get("header_type") if wanted("metadata") else None

    violations: list[RowViolation] = []

    if policy is None:
        # A slug with no policy can never have a key resolved; it is only a
        # problem when the row tries to configure one.
        if urls or env_var:
            field = urls[0][0] if urls else "api_key_env_var"
            host = hostname_for_log(urls[0][1]) if urls else None
            violations.append(RowViolation(slug, field, REASON_SLUG, host))
        return violations

    for field, value in urls:
        try:
            assert_upstream_allowed(slug, value)
        except UpstreamNotAllowedError as blocked:
            violations.append(RowViolation(slug, field, blocked.reason, blocked.hostname))

    if env_var not in (None, "") and not env_var_acceptable_on_row(slug, env_var):
        violations.append(RowViolation(slug, "api_key_env_var", REASON_ENV_VAR))

    if raw_headers not in (None, {}):
        if not isinstance(raw_headers, dict):
            violations.append(RowViolation(slug, "metadata.default_headers", REASON_HEADER_REF))
        else:
            for value in raw_headers.values():
                refs = _HEADER_REF_RE.findall(value) if isinstance(value, str) else [None]
                if any(ref not in policy.header_config_refs for ref in refs):
                    violations.append(
                        RowViolation(slug, "metadata.default_headers", REASON_HEADER_REF)
                    )
                    break

    if header_type is not None and header_type not in ALLOWED_HEADER_TYPES:
        violations.append(RowViolation(slug, "metadata.header_type", REASON_HEADER_TYPE))

    return violations
