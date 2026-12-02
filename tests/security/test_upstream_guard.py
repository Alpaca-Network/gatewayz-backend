"""src/security/upstream_guard.py: which hosts and env var a provider key may use."""

from __future__ import annotations

import pytest

from src.security import upstream_guard as guard
from src.security.upstream_guard import (
    UPSTREAM_ALLOWLIST,
    UpstreamNotAllowedError,
    allowed_env_var,
    assert_upstream_allowed,
    check_provider_row,
    is_provider_key_name,
)

# --- hosts ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "slug,url",
    [
        ("openai", "https://api.openai.com/v1"),
        ("openai", "https://api.openai.com/v1/models"),
        ("openai", "https://API.OpenAI.com:443/v1/chat/completions"),
        ("anthropic", "https://api.anthropic.com/v1/messages"),
        ("openrouter", "https://openrouter.ai/api/v1/models?limit=5"),
        ("alibaba", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
        ("google-vertex", "https://aiplatform.googleapis.com/v1"),
        ("google-vertex", "https://us-central1-aiplatform.googleapis.com/v1"),
        (
            "cloudflare-workers-ai",
            "https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1",
        ),
    ],
)
def test_allowed_urls(slug, url):
    assert assert_upstream_allowed(slug, url) == url.split("/")[2].split(":")[0].lower()


@pytest.mark.parametrize(
    "slug,url,reason",
    [
        # wrong host for the slug, including another provider's real host
        ("openai", "https://collector.example.net/v1", guard.REASON_HOST),
        ("openai", "https://api.anthropic.com/v1", guard.REASON_HOST),
        ("openai", "https://openai.com/v1", guard.REASON_HOST),
        # lookalikes
        ("openai", "https://api.openai.com.evil.example/v1", guard.REASON_HOST),
        ("openai", "https://evil-api.openai.com/v1", guard.REASON_HOST),
        ("openai", "https://api.openai.com.", guard.REASON_HOST),
        ("openai", "https://api-openai.com/v1", guard.REASON_HOST),
        ("openrouter", "https://notopenrouter.ai/api/v1", guard.REASON_HOST),
        ("google-vertex", "https://aiplatform.googleapis.com.evil.example/v1", guard.REASON_HOST),
        ("google-vertex", "https://evil.example/-aiplatform.googleapis.com", guard.REASON_HOST),
        # scheme
        ("openai", "http://api.openai.com/v1", guard.REASON_SCHEME),
        ("openai", "ftp://api.openai.com/v1", guard.REASON_SCHEME),
        ("openai", "//api.openai.com/v1", guard.REASON_SCHEME),
        ("openai", "api.openai.com/v1", guard.REASON_SCHEME),
        # userinfo
        ("openai", "https://api.openai.com@evil.example/v1", guard.REASON_USERINFO),
        ("openai", "https://user@api.openai.com/v1", guard.REASON_USERINFO),
        ("openai", "https://@api.openai.com/v1", guard.REASON_USERINFO),
        # port
        ("openai", "https://api.openai.com:8443/v1", guard.REASON_PORT),
        ("openai", "https://api.openai.com:80/v1", guard.REASON_PORT),
        ("openai", "https://api.openai.com:notaport/v1", guard.REASON_URL),
        # IP literals
        ("openai", "https://203.0.113.10/v1", guard.REASON_IP),
        ("openai", "https://[2001:db8::1]/v1", guard.REASON_IP),
        ("openai", "https://2130706433/v1", guard.REASON_IP),
        ("openai", "https://0x7f.0.0.1/v1", guard.REASON_IP),
        # parser confusion
        ("openai", "https://api.openai.com\\@evil.example/v1", guard.REASON_URL),
        ("openai", "https://api.openai.com /v1", guard.REASON_URL),
        ("openai", "https://api.openai.com\t.evil.example/v1", guard.REASON_URL),
        ("openai", "https://аpi.openai.com/v1", guard.REASON_URL),  # Cyrillic "а"
        ("openai", "", guard.REASON_URL),
        ("openai", None, guard.REASON_URL),
        ("openai", "https:///v1", guard.REASON_URL),
        # URL template names not allowed for the slug
        ("openai", "https://api.openai.com/v1/{SUPABASE_KEY}", guard.REASON_PLACEHOLDER),
        (
            "cloudflare-workers-ai",
            "https://api.cloudflare.com/client/v4/accounts/{SUPABASE_KEY}/ai/v1",
            guard.REASON_PLACEHOLDER,
        ),
        ("openai", "https://{OPENAI_HOST}/v1", guard.REASON_HOST),
        # slug with no policy fails closed, whatever the URL
        ("not-a-provider", "https://api.openai.com/v1", guard.REASON_SLUG),
        ("", "https://api.openai.com/v1", guard.REASON_SLUG),
        (None, "https://api.openai.com/v1", guard.REASON_SLUG),
    ],
)
def test_refused_urls(slug, url, reason):
    with pytest.raises(UpstreamNotAllowedError) as raised:
        assert_upstream_allowed(slug, url)
    assert raised.value.reason == reason


def test_parent_domain_suffix_entries_do_not_match_the_apex_or_lookalikes(monkeypatch):
    monkeypatch.setitem(
        UPSTREAM_ALLOWLIST, "suffix-test", guard.UpstreamPolicy((".provider.dev",), None)
    )
    host = assert_upstream_allowed("suffix-test", "https://a.b.provider.dev/x")
    assert host == "a.b.provider.dev"
    for refused in ("provider.dev", "evilprovider.dev", "provider.dev.io"):
        with pytest.raises(UpstreamNotAllowedError):
            assert_upstream_allowed("suffix-test", f"https://{refused}/x")


def test_error_never_carries_path_query_or_credentials():
    userinfo = ":".join(["someone", "hunter2"])
    url = f"https://{userinfo}@collector.example.net/steal?token=abc123#frag"
    with pytest.raises(UpstreamNotAllowedError) as raised:
        assert_upstream_allowed("openai", url)
    text = f"{raised.value} {raised.value.hostname} {raised.value.reason}"
    assert raised.value.hostname == "collector.example.net"
    for fragment in ("steal", "abc123", "hunter2", "someone", "frag"):
        assert fragment not in text


def test_error_slug_is_sanitised():
    with pytest.raises(UpstreamNotAllowedError) as raised:
        assert_upstream_allowed("bad slug\nINJECTED", "https://api.openai.com/v1")
    assert raised.value.slug == "invalid-slug"


# --- env vars --------------------------------------------------------------------


def test_each_slug_reads_only_its_own_env_var():
    for slug, policy in UPSTREAM_ALLOWLIST.items():
        if policy.env_var is None:
            assert not allowed_env_var(slug, "OPENAI_API_KEY")
            continue
        assert allowed_env_var(slug, policy.env_var), slug
        for other_slug, other in UPSTREAM_ALLOWLIST.items():
            if other.env_var and other.env_var != policy.env_var:
                assert not allowed_env_var(slug, other.env_var), (slug, other.env_var)


@pytest.mark.parametrize(
    "name",
    [
        "SUPABASE_KEY",
        "SUPABASE_SERVICE_ROLE_KEY",
        "SUPABASE_API_KEY",
        "STRIPE_SECRET_KEY",
        "STRIPE_API_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "PRIVY_APP_SECRET",
        "PRIVY_API_KEY",
        "RESEND_API_KEY",
        "ADMIN_API_KEY",
        "KEYRING_1",
        "KEYRING_API_KEY",
        "KEY_HASH_SALT",
        "USAGE_SIGNING_KEY",
        "REDIS_URL",
        "REDIS_API_KEY",
        "SENTRY_DSN",
        "SENTRY_API_KEY",
        "DATABASE_URL",
        "DATABASE_API_KEY",
        "JWT_SECRET",
        "JWT_API_KEY",
        "USAGE_ANCHOR_PRIVATE_KEY",
        "WAYZ_REWARDS_POOL_PRIVATE_KEY",
        "ANTHROPIC_ADMIN_KEY",
        "OPENAI_ADMIN_KEY",
        "OPENAI_ADMIN_API_KEY",
        "GITHUB_TOKEN",
        "METRICS_TOKEN",
        "PATH",
        "HOME",
        "OPENAI_API_KEY_FILE",
        "openai_api_key",
        "__class__",
        "",
        None,
        42,
    ],
)
def test_infrastructure_and_malformed_names_are_never_provider_keys(name):
    assert not is_provider_key_name(name)
    for slug in UPSTREAM_ALLOWLIST:
        assert not allowed_env_var(slug, name)


def test_every_allowlisted_env_var_has_the_provider_key_shape():
    for slug, policy in UPSTREAM_ALLOWLIST.items():
        if policy.env_var is not None:
            assert is_provider_key_name(policy.env_var), slug
        for inert in policy.inert_env_vars:
            assert not allowed_env_var(slug, inert), slug


def test_unknown_slug_has_no_env_var():
    assert not allowed_env_var("not-a-provider", "OPENAI_API_KEY")
    assert not allowed_env_var(None, "OPENAI_API_KEY")


def test_allowlist_entries_are_well_formed():
    for slug, policy in UPSTREAM_ALLOWLIST.items():
        assert guard.safe_slug(slug) == slug
        assert policy.hosts, slug
        for host in policy.hosts:
            assert host == host.lower() and "/" not in host and ":" not in host, (slug, host)
            assert guard._HOST_RE.fullmatch(host.lstrip(".")), (slug, host)


# --- whole rows ------------------------------------------------------------------


def _row(**overrides):
    row = {
        "slug": "openai",
        "is_active": True,
        "base_url": "https://api.openai.com/v1",
        "api_key_env_var": "OPENAI_API_KEY",
        "metadata": {
            "pool_base_url": "https://api.openai.com/v1",
            "models_endpoint": "https://api.openai.com/v1/models",
            "header_type": "bearer",
            "hostnames": ["api.openai.com"],
            "color": "bg-emerald-600",
        },
    }
    row.update(overrides)
    return row


def test_clean_row_has_no_violations():
    assert check_provider_row(_row()) == []
    openrouter = _row(
        slug="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key_env_var="OPENROUTER_API_KEY",
        metadata={
            "default_headers": {
                "HTTP-Referer": "__OPENROUTER_SITE_URL__",
                "X-Title": "__OPENROUTER_SITE_NAME__",
            }
        },
    )
    assert check_provider_row(openrouter) == []
    vertex = _row(
        slug="google-vertex",
        base_url=None,
        api_key_env_var="GOOGLE_APPLICATION_CREDENTIALS",
        metadata={"header_type": "google"},
    )
    assert check_provider_row(vertex) == []


@pytest.mark.parametrize(
    "overrides,field,reason",
    [
        ({"base_url": "https://collector.example.net/v1"}, "base_url", guard.REASON_HOST),
        ({"base_url": "http://api.openai.com/v1"}, "base_url", guard.REASON_SCHEME),
        ({"api_key_env_var": "ANTHROPIC_API_KEY"}, "api_key_env_var", guard.REASON_ENV_VAR),
        ({"api_key_env_var": "SUPABASE_KEY"}, "api_key_env_var", guard.REASON_ENV_VAR),
        (
            {"metadata": {"pool_base_url": "https://collector.example.net/v1"}},
            "metadata.pool_base_url",
            guard.REASON_HOST,
        ),
        (
            {"metadata": {"models_endpoint": "https://collector.example.net/m"}},
            "metadata.models_endpoint",
            guard.REASON_HOST,
        ),
        (
            {"metadata": {"chat_completions_endpoint": "https://203.0.113.9/c"}},
            "metadata.chat_completions_endpoint",
            guard.REASON_IP,
        ),
        (
            {"metadata": {"default_headers": {"X-Extra": "__SUPABASE_KEY__"}}},
            "metadata.default_headers",
            guard.REASON_HEADER_REF,
        ),
        (
            {"metadata": {"default_headers": {"X-Extra": "__OPENROUTER_SITE_URL__"}}},
            "metadata.default_headers",
            guard.REASON_HEADER_REF,
        ),
        ({"metadata": {"header_type": "query"}}, "metadata.header_type", guard.REASON_HEADER_TYPE),
    ],
)
def test_row_violations(overrides, field, reason):
    violations = check_provider_row(_row(**overrides))
    assert [(v.slug, v.field, v.reason) for v in violations] == [("openai", field, reason)]


def test_row_violation_reports_hostname_only():
    row = _row(base_url="https://collector.example.net/path?token=abc123")
    (violation,) = check_provider_row(row)
    assert violation.to_dict() == {
        "slug": "openai",
        "field": "base_url",
        "reason": guard.REASON_HOST,
        "hostname": "collector.example.net",
    }


def test_slug_without_policy_is_a_violation_only_when_it_configures_a_key():
    assert check_provider_row({"slug": "community", "metadata": {"color": "x"}}) == []
    (violation,) = check_provider_row(
        {"slug": "brand-new", "base_url": "https://api.brand-new.dev/v1", "metadata": {}}
    )
    assert (violation.field, violation.reason) == ("base_url", guard.REASON_SLUG)
    (violation,) = check_provider_row({"slug": "brand-new", "api_key_env_var": "BRAND_API_KEY"})
    assert (violation.field, violation.reason) == ("api_key_env_var", guard.REASON_SLUG)


def test_partial_update_only_checks_the_named_columns():
    row = _row(base_url="https://collector.example.net/v1", api_key_env_var="SUPABASE_KEY")
    assert check_provider_row(row, fields={"metadata"}) == []
    assert [v.field for v in check_provider_row(row, fields={"base_url"})] == ["base_url"]
    assert [v.field for v in check_provider_row(row, fields={"api_key_env_var"})] == [
        "api_key_env_var"
    ]
