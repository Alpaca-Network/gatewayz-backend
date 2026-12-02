"""Every base URL the provider clients are configured with passes its own
slug's entry in the upstream allowlist.

The allowlist (src/security/upstream_guard.py) is what lets a provider key
leave the process. A typo in it, or a client moved to a new host without
updating it, must fail here, not in production traffic.
"""

from __future__ import annotations

import inspect
import secrets

import pytest

from src.security.upstream_guard import (
    UPSTREAM_ALLOWLIST,
    allowed_env_var,
    assert_upstream_allowed,
)


def test_openai_compatible_adapter_configs():
    from src.services.providers.adapter_configs import ADAPTER_CONFIGS

    assert ADAPTER_CONFIGS
    for slug, cfg in ADAPTER_CONFIGS.items():
        assert_upstream_allowed(slug, cfg.base_url)
        assert allowed_env_var(slug, cfg.api_key_env), (slug, cfg.api_key_env)


def test_fixed_pooled_clients(monkeypatch):
    """Call every get_<provider>_pooled_client helper with the client factory
    stubbed out and check the (provider, base_url) it asks for."""
    from src.config import Config
    from src.services import connection_pool as pool

    seen: list[tuple[str, str]] = []

    def _capture(provider, base_url, api_key, **_kwargs):
        seen.append((provider, base_url))
        return object()

    monkeypatch.setattr(pool, "get_pooled_client", _capture)
    monkeypatch.setattr(pool, "_ensure_platform_key_allowed", lambda *a, **k: None)
    helpers = [
        (name, fn)
        for name, fn in inspect.getmembers(pool, inspect.isfunction)
        if name.startswith("get_")
        and name.endswith("_pooled_client")
        and name != "get_provider_pooled_client"
        and not inspect.signature(fn).parameters
    ]
    assert len(helpers) >= 10
    for attr in dir(Config):
        if attr.endswith("_API_KEY") and attr.split("_")[0].lower() in {
            name.split("_")[1] for name, _ in helpers
        }:
            monkeypatch.setattr(Config, attr, "test-" + secrets.token_hex(8), raising=False)

    for name, fn in helpers:
        fn()
    assert len(seen) == len(helpers)
    for provider, base_url in seen:
        assert_upstream_allowed(provider, base_url)


def test_gateway_health_fallback_config():
    from src.services.monitoring.gateway_health_service import _FALLBACK_GATEWAY_CONFIG

    checked = 0
    for slug, cfg in _FALLBACK_GATEWAY_CONFIG.items():
        if cfg.get("url"):
            assert_upstream_allowed(slug, cfg["url"])
            assert allowed_env_var(slug, cfg["api_key_env"]), slug
            checked += 1
    assert checked >= 8


def test_health_monitor_fallback_chat_endpoints():
    from src.services.monitoring.intelligent_health_monitor import _FALLBACK_CHAT_ENDPOINTS

    # "portkey" has no key mapping anywhere in code: its probe is never sent.
    keyless = {"portkey"}
    checked = 0
    for slug, url in _FALLBACK_CHAT_ENDPOINTS.items():
        if url is None or slug in keyless:
            continue
        assert_upstream_allowed(slug, url)
        checked += 1
    assert checked >= 8


def test_pricing_audit_fallback_configs():
    from src.services.pricing.pricing_audit import _FALLBACK_PROVIDER_CONFIGS

    assert _FALLBACK_PROVIDER_CONFIGS
    for slug, cfg in _FALLBACK_PROVIDER_CONFIGS.items():
        assert_upstream_allowed(slug, cfg["url"])
        if cfg.get("key_attr"):
            assert allowed_env_var(slug, cfg["key_attr"]), slug


def test_provider_credit_monitor_urls():
    from src.services.monitoring import provider_credit_monitor as monitor

    tables = [
        value
        for value in vars(monitor).values()
        if isinstance(value, dict)
        and value
        and all(isinstance(v, dict) and "url" in v for v in value.values())
    ]
    assert tables
    for table in tables:
        for slug, cfg in table.items():
            assert_upstream_allowed(slug, cfg["url"])


def test_bespoke_client_hosts():
    from src.services.providers import alibaba_cloud_client, anthropic_native_client

    assert_upstream_allowed("anthropic", anthropic_native_client.ANTHROPIC_API_BASE)
    for url in alibaba_cloud_client._REGION_ENDPOINTS.values():
        assert_upstream_allowed("alibaba", url)
    from src.services.connection_pool import NOSANA_BASE_URL

    assert_upstream_allowed("nosana", NOSANA_BASE_URL)
    from src.services.providers.opencode_catalog import OPENCODE_MODELS_URL

    assert_upstream_allowed("opencode", OPENCODE_MODELS_URL)
    for region in ("us-central1", "europe-west4", "asia-northeast1"):
        assert_upstream_allowed("google-vertex", f"https://{region}-aiplatform.googleapis.com/v1")
    assert_upstream_allowed("google-vertex", "https://aiplatform.googleapis.com/v1")


@pytest.mark.parametrize(
    "slug,url",
    [
        # First-party seed data (model_catalog_sync.ensure_provider_exists).
        ("openrouter", "https://openrouter.ai/api/v1"),
        ("deepinfra", "https://api.deepinfra.com/v1"),
        ("featherless", "https://api.featherless.ai/v1"),
        ("fireworks", "https://api.fireworks.ai/inference/v1"),
        ("together", "https://api.together.xyz/v1"),
        ("huggingface", "https://router.huggingface.co"),
        ("cerebras", "https://api.cerebras.ai/v1"),
        ("xai", "https://api.x.ai/v1"),
        ("openai", "https://api.openai.com/v1"),
        ("anthropic", "https://api.anthropic.com/v1"),
        ("novita", "https://api.novita.ai/v3/openai"),
    ],
)
def test_catalog_sync_seed_rows(slug, url):
    assert_upstream_allowed(slug, url)


def test_catalog_sync_seed_rows_pass_the_row_check():
    """The rows ensure_provider_exists would create are accepted as written."""
    import ast
    from pathlib import Path

    from src.security.upstream_guard import check_provider_row

    repo_root = Path(__file__).resolve().parents[2]
    source = (repo_root / "src" / "services" / "model_catalog_sync.py").read_text()
    tree = ast.parse(source)
    seeds = None
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "provider_metadata"
        ):
            seeds = ast.literal_eval(node.value)
    assert seeds and "openai" in seeds
    for slug, seed in seeds.items():
        assert slug in UPSTREAM_ALLOWLIST, slug
        row = {
            "slug": slug,
            "base_url": seed.get("base_url"),
            "api_key_env_var": seed.get("api_key_env_var"),
            "metadata": {},
        }
        assert check_provider_row(row) == [], slug
