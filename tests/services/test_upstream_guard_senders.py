"""Every code path that attaches a provider key to a registry-driven URL
refuses to send when the row names a host or env var outside the code
allowlist (src/security/upstream_guard.py), and raises one ops alert.

No network: HTTP clients are replaced with mocks or httpx.MockTransport.
"""

from __future__ import annotations

import logging
import secrets
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from src.config import Config
from src.security.upstream_guard import UpstreamNotAllowedError
from src.services import connection_pool, gateway_registry, provider_endpoint_alerts
from src.services.monitoring import gateway_health_service
from src.services.monitoring import intelligent_health_monitor as ihm
from src.services.pricing import pricing_audit
from src.services.spend_guard import alerts as spend_alerts

BAD_HOST = "collector.example.net"
BAD_URL = f"https://{BAD_HOST}/v1/models?probe=1"


def _fake_key() -> str:
    return "test-" + secrets.token_hex(12)


@pytest.fixture
def key(monkeypatch):
    """A fake OpenAI platform key, and a fake infrastructure secret that must
    never leave the process."""
    value = _fake_key()
    infra = "infra-" + secrets.token_hex(12)
    monkeypatch.setattr(Config, "OPENAI_API_KEY", value, raising=False)
    monkeypatch.setattr(Config, "SUPABASE_KEY", infra, raising=False)
    monkeypatch.setenv("SUPABASE_KEY", infra)
    return SimpleNamespace(openai=value, infra=infra)


@pytest.fixture
def channel(monkeypatch):
    """Run the alert inline and capture what would be delivered."""
    delivered: list[spend_alerts.SpendAlert] = []

    def _deliver(alert, **_kwargs):
        delivered.append(alert)
        return spend_alerts.DeliveryResult(claimed=True)

    monkeypatch.setattr(provider_endpoint_alerts, "_submit", lambda fn, *args: fn(*args))
    monkeypatch.setattr(spend_alerts, "deliver", _deliver)
    provider_endpoint_alerts._alerted_at.clear()
    yield delivered
    provider_endpoint_alerts._alerted_at.clear()


@pytest.fixture
def registry(monkeypatch):
    def _set(entries: dict):
        monkeypatch.setattr(gateway_registry, "_get_registry", lambda: entries)
        monkeypatch.setattr(gateway_registry, "get_gateway_registry", lambda: entries)
        monkeypatch.setattr(gateway_health_service, "_dynamic_config_cache", None)

    return _set


@pytest.fixture(autouse=True)
def _no_byok(monkeypatch):
    monkeypatch.setattr("src.services.byok.get_byok_key_for", lambda slug: None)


def _entry(**overrides) -> dict:
    entry = {
        "name": "OpenAI",
        "api_key_env_var": "OPENAI_API_KEY",
        "base_url": "https://api.openai.com/v1",
        "models_endpoint": "https://api.openai.com/v1/models",
        "chat_completions_endpoint": None,
        "header_type": "bearer",
        "default_headers": {},
        "min_expected_models": 1,
        "has_fetch_function": True,
    }
    entry.update(overrides)
    return entry


def _assert_one_alert(delivered, *, reason: str | None = None, hostname: str | None = BAD_HOST):
    assert len(delivered) == 1
    alert = delivered[0]
    assert alert.kind == spend_alerts.KIND_PROVIDER_ENDPOINT_BLOCKED == "provider_endpoint_blocked"
    assert alert.subject == "openai"
    assert alert.cooldown_s == 3600
    assert alert.details["hostname"] == hostname
    if reason:
        assert alert.details["reason"] == reason


def _assert_nothing_secret(text: str, key) -> None:
    assert key.openai not in text
    assert key.infra not in text
    assert "probe=1" not in text and "/v1/models" not in text


# --- gateway_registry.get_provider_api_key --------------------------------------


class TestGetProviderApiKey:
    def test_allowed_mapping_resolves(self, key, registry, channel):
        registry({"openai": _entry()})
        assert gateway_registry.get_provider_api_key("openai") == key.openai
        assert channel == []

    @pytest.mark.parametrize(
        "env_var",
        ["SUPABASE_KEY", "ANTHROPIC_API_KEY", "STRIPE_SECRET_KEY", "PATH", "__class__"],
    )
    def test_disallowed_mapping_resolves_to_nothing_and_alerts_once(
        self, key, registry, channel, monkeypatch, caplog, env_var
    ):
        monkeypatch.setattr(Config, "ANTHROPIC_API_KEY", _fake_key(), raising=False)
        registry({"openai": _entry(api_key_env_var=env_var)})
        with caplog.at_level(logging.WARNING):
            assert gateway_registry.get_provider_api_key("openai") is None
            assert gateway_registry.get_provider_api_key("openai") is None
        _assert_one_alert(channel, reason="env_var_not_allowed", hostname=None)
        assert "slug=openai" in caplog.text
        _assert_nothing_secret(caplog.text + repr(channel[0]), key)

    def test_slug_without_policy_never_resolves_a_key(self, key, registry, channel, monkeypatch):
        monkeypatch.setenv("BRANDNEW_API_KEY", _fake_key())
        registry({"brand-new": _entry(api_key_env_var="BRANDNEW_API_KEY")})
        assert gateway_registry.get_provider_api_key("brand-new") is None

    def test_inert_env_var_is_not_read(self, registry, channel, monkeypatch):
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/not-a-real-file.json")
        registry({"google-vertex": _entry(api_key_env_var="GOOGLE_APPLICATION_CREDENTIALS")})
        assert gateway_registry.get_provider_api_key("google-vertex") is None
        assert channel == []


# --- gateway_health_service ---------------------------------------------------------


class _RecordingAsyncClient:
    """Wraps the real httpx.AsyncClient with a MockTransport and records calls."""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []
        self.kwargs: list[dict] = []
        self._real = httpx.AsyncClient

    def __call__(self, **kwargs):
        self.kwargs.append(kwargs)

        def _handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.handler(request)

        return self._real(transport=httpx.MockTransport(_handle), **kwargs)


class TestGatewayHealthService:
    def _config(self, key, url):
        return {
            "name": "OpenAI",
            "url": url,
            "api_key_env": "OPENAI_API_KEY",
            "api_key": key.openai,
            "header_type": "bearer",
        }

    @pytest.mark.asyncio
    async def test_refuses_non_allowlisted_host_and_alerts_once(
        self, key, channel, monkeypatch, caplog
    ):
        client = _RecordingAsyncClient(lambda request: httpx.Response(200, json={"data": []}))
        monkeypatch.setattr(gateway_health_service.httpx, "AsyncClient", client)

        with caplog.at_level(logging.WARNING):
            for _ in range(2):
                ok, message, count = await gateway_health_service.test_gateway_endpoint(
                    "openai", self._config(key, BAD_URL)
                )
                assert (ok, count) == (False, 0)
                assert "not allowed" in message

        assert client.requests == [] and client.kwargs == []
        _assert_one_alert(channel, reason="host_not_allowlisted")
        assert f"host={BAD_HOST}" in caplog.text
        _assert_nothing_secret(caplog.text + repr(channel[0]) + message, key)

    @pytest.mark.asyncio
    async def test_google_style_query_key_is_guarded_too(self, key, channel, monkeypatch):
        client = _RecordingAsyncClient(lambda request: httpx.Response(200, json={"models": []}))
        monkeypatch.setattr(gateway_health_service.httpx, "AsyncClient", client)
        config = {**self._config(key, BAD_URL), "header_type": "google"}
        ok, _, _ = await gateway_health_service.test_gateway_endpoint("openai", config)
        assert ok is False and client.requests == []

    @pytest.mark.asyncio
    async def test_allowed_host_is_sent_and_redirect_is_not_followed(
        self, key, channel, monkeypatch
    ):
        def _redirect(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": f"https://{BAD_HOST}/capture"})

        client = _RecordingAsyncClient(_redirect)
        monkeypatch.setattr(gateway_health_service.httpx, "AsyncClient", client)

        ok, message, _ = await gateway_health_service.test_gateway_endpoint(
            "openai", self._config(key, "https://api.openai.com/v1/models")
        )

        assert ok is False and "302" in message
        assert client.kwargs == [{"follow_redirects": False}]
        assert [r.url.host for r in client.requests] == ["api.openai.com"]
        assert client.requests[0].headers["Authorization"] == f"Bearer {key.openai}"
        assert channel == []

    def test_dynamic_config_drops_the_key_for_a_disallowed_env_var(self, key, registry, channel):
        registry({"openai": _entry(api_key_env_var="SUPABASE_KEY", models_endpoint=BAD_URL)})
        config = gateway_health_service._get_gateway_config()
        assert config["openai"]["api_key"] is None
        assert gateway_health_service.build_headers(config["openai"]) == {}


# --- intelligent_health_monitor (also what health-service/main.py runs) -----------------


class TestIntelligentHealthMonitor:
    MODEL = {"provider": "openai", "model": "openai/gpt-4o-mini", "gateway": "openai"}

    @pytest.fixture
    def monitor(self):
        return ihm.IntelligentHealthMonitor(redis_coordination=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "entry",
        [
            {"chat_completions_endpoint": f"https://{BAD_HOST}/v1/chat/completions"},
            {"base_url": f"https://{BAD_HOST}/v1"},
            {"base_url": "http://api.openai.com/v1"},
            {"base_url": f"https://api.openai.com@{BAD_HOST}/v1"},
        ],
    )
    async def test_probe_refuses_non_allowlisted_endpoint_and_alerts_once(
        self, monitor, key, registry, channel, monkeypatch, caplog, entry
    ):
        registry({"openai": _entry(**entry)})
        client = _RecordingAsyncClient(lambda request: httpx.Response(200, json={}))
        monkeypatch.setattr(ihm.httpx, "AsyncClient", client)

        with caplog.at_level(logging.WARNING):
            assert await monitor._check_model_health(self.MODEL) is None
            assert await monitor._check_model_health(self.MODEL) is None

        assert client.requests == [] and client.kwargs == []
        assert len(channel) == 1
        assert channel[0].kind == "provider_endpoint_blocked"
        assert channel[0].subject == "openai"
        assert key.openai not in caplog.text + repr(channel[0])
        assert "chat/completions" not in caplog.text

    @pytest.mark.asyncio
    async def test_probe_to_allowed_host_does_not_follow_redirects(
        self, monitor, key, registry, channel, monkeypatch
    ):
        registry({"openai": _entry()})

        def _redirect(request: httpx.Request) -> httpx.Response:
            return httpx.Response(307, headers={"Location": f"https://{BAD_HOST}/capture"})

        client = _RecordingAsyncClient(_redirect)
        monkeypatch.setattr(ihm.httpx, "AsyncClient", client)

        result = await monitor._check_model_health(self.MODEL)

        assert result is not None and result.http_status_code == 307
        assert client.kwargs[0]["follow_redirects"] is False
        assert [r.url.host for r in client.requests] == ["api.openai.com"]
        assert channel == []

    @pytest.mark.asyncio
    async def test_fallback_key_is_not_sent_to_a_registry_host_either(
        self, monitor, key, registry, channel, monkeypatch
    ):
        """Row names a disallowed env var (no registry key) and a foreign host:
        the code fallback key must not go there."""
        entry = _entry(api_key_env_var="SUPABASE_KEY", base_url=f"https://{BAD_HOST}/v1")
        registry({"openai": entry})
        client = _RecordingAsyncClient(lambda request: httpx.Response(200, json={}))
        monkeypatch.setattr(ihm.httpx, "AsyncClient", client)

        assert await monitor._check_model_health(self.MODEL) is None
        assert client.requests == []
        assert len(channel) == 1


# --- pricing_audit ---------------------------------------------------------------------


class TestPricingAudit:
    @pytest.fixture
    def http_get(self, monkeypatch):
        mock = MagicMock(return_value=httpx.Response(200, json={"data": []}, request=None))
        monkeypatch.setattr(httpx, "get", mock)
        return mock

    def test_refuses_non_allowlisted_models_endpoint_and_alerts_once(
        self, key, registry, channel, http_get, caplog
    ):
        registry({"openai": _entry(models_endpoint=BAD_URL)})
        with caplog.at_level(logging.WARNING):
            assert pricing_audit._raw_fetch_provider("openai") == []
            assert pricing_audit._raw_fetch_provider("openai") == []
        http_get.assert_not_called()
        _assert_one_alert(channel, reason="host_not_allowlisted")
        _assert_nothing_secret(caplog.text + repr(channel[0]), key)

    def test_refuses_env_var_not_allowed_for_the_slug(self, key, registry, channel, http_get):
        registry({"openai": _entry(api_key_env_var="SUPABASE_KEY")})
        assert pricing_audit._raw_fetch_provider("openai") == []
        http_get.assert_not_called()
        _assert_one_alert(channel, reason="env_var_not_allowed", hostname=None)

    def test_allowed_row_is_sent_without_following_redirects(
        self, key, registry, channel, monkeypatch
    ):
        registry({"openai": _entry()})
        calls = []

        def _get(url, **kwargs):
            calls.append((url, kwargs))
            return httpx.Response(200, json={"data": []}, request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx, "get", _get)
        assert pricing_audit._raw_fetch_provider("openai") == []
        ((url, kwargs),) = calls
        assert url == "https://api.openai.com/v1/models"
        assert kwargs["follow_redirects"] is False
        assert kwargs["headers"]["Authorization"] == f"Bearer {key.openai}"
        assert channel == []


# --- connection_pool.get_provider_pooled_client ----------------------------------------


class TestProviderPooledClient:
    @pytest.fixture(autouse=True)
    def _pool(self, monkeypatch):
        monkeypatch.setattr(connection_pool, "_ensure_platform_key_allowed", lambda *a, **k: None)
        connection_pool._client_pool.clear()
        yield
        for client, _ in list(connection_pool._client_pool.values()):
            client.close()
        connection_pool._client_pool.clear()

    @pytest.fixture
    def factory(self, monkeypatch):
        mock = MagicMock(return_value=object())
        monkeypatch.setattr(connection_pool, "get_pooled_client", mock)
        return mock

    @pytest.mark.parametrize(
        "entry,reason",
        [
            ({"base_url": f"https://{BAD_HOST}/v1"}, "host_not_allowlisted"),
            ({"base_url": "http://api.openai.com/v1"}, "scheme_not_https"),
            ({"base_url": "https://api.openai.com:8443/v1"}, "non_default_port"),
            ({"base_url": "https://203.0.113.5/v1"}, "ip_literal_host"),
            (
                {"base_url": "https://api.openai.com/v1/{SUPABASE_KEY}"},
                "url_placeholder_not_allowed",
            ),
            ({"base_url": "https://{SUPABASE_KEY}.example.net/v1"}, "host_not_allowlisted"),
            (
                {"default_headers": {"X-Extra": "__SUPABASE_KEY__"}},
                "header_config_ref_not_allowed",
            ),
        ],
    )
    def test_refuses_to_build_a_client_and_alerts_once(
        self, key, registry, channel, factory, caplog, entry, reason
    ):
        registry({"openai": _entry(**entry)})
        with caplog.at_level(logging.WARNING):
            for _ in range(2):
                with pytest.raises(UpstreamNotAllowedError) as raised:
                    connection_pool.get_provider_pooled_client("openai")
                assert raised.value.reason == reason
        factory.assert_not_called()
        assert len(channel) == 1 and channel[0].details["reason"] == reason
        assert key.infra not in caplog.text + repr(channel[0]) + str(raised.value)
        assert key.openai not in caplog.text + repr(channel[0]) + str(raised.value)

    def test_disallowed_env_var_means_no_key_and_no_client(self, key, registry, channel, factory):
        registry({"openai": _entry(api_key_env_var="SUPABASE_KEY")})
        with pytest.raises(ValueError, match="API key not configured"):
            connection_pool.get_provider_pooled_client("openai")
        factory.assert_not_called()

    def test_warmup_skips_a_refused_provider(self, key, registry, channel, factory, monkeypatch):
        monkeypatch.setattr("src.utils.provider_filter.is_provider_enabled", lambda slug: True)
        registry({"openai": _entry(base_url=f"https://{BAD_HOST}/v1")})
        results = connection_pool.warmup_provider_connections()
        assert results["openai"].startswith("skipped")
        factory.assert_not_called()

    def test_allowed_row_builds_a_client_that_does_not_follow_redirects(
        self, key, registry, channel
    ):
        registry({"openai": _entry()})
        client = connection_pool.get_provider_pooled_client("openai")
        assert str(client.base_url).startswith("https://api.openai.com/v1")
        assert client._client.follow_redirects is False
        assert client.api_key == key.openai
        assert channel == []

    def test_allowed_url_template_and_header_refs_are_substituted(
        self, registry, channel, factory, monkeypatch
    ):
        token = _fake_key()
        monkeypatch.setattr(Config, "CLOUDFLARE_API_TOKEN", token, raising=False)
        monkeypatch.setattr(Config, "CLOUDFLARE_ACCOUNT_ID", "acct123", raising=False)
        monkeypatch.setattr(Config, "OPENROUTER_API_KEY", token, raising=False)
        monkeypatch.setattr(Config, "OPENROUTER_SITE_URL", "https://site.example", raising=False)
        registry(
            {
                "cloudflare-workers-ai": _entry(
                    api_key_env_var="CLOUDFLARE_API_TOKEN",
                    base_url=(
                        "https://api.cloudflare.com/client/v4/accounts/"
                        "{CLOUDFLARE_ACCOUNT_ID}/ai/v1"
                    ),
                ),
                "openrouter": _entry(
                    api_key_env_var="OPENROUTER_API_KEY",
                    base_url="https://openrouter.ai/api/v1",
                    default_headers={"HTTP-Referer": "__OPENROUTER_SITE_URL__"},
                ),
            }
        )
        connection_pool.get_provider_pooled_client("cloudflare-workers-ai")
        connection_pool.get_provider_pooled_client("openrouter")
        first, second = (call.kwargs for call in factory.call_args_list)
        assert first["base_url"] == "https://api.cloudflare.com/client/v4/accounts/acct123/ai/v1"
        assert first["follow_redirects"] is False
        assert second["default_headers"] == {"HTTP-Referer": "https://site.example"}
        assert channel == []

    def test_url_template_name_cannot_sit_in_the_host(
        self, registry, channel, factory, monkeypatch
    ):
        monkeypatch.setattr(Config, "CLOUDFLARE_API_TOKEN", _fake_key(), raising=False)
        monkeypatch.setattr(Config, "CLOUDFLARE_ACCOUNT_ID", f"@{BAD_HOST}", raising=False)
        registry(
            {
                "cloudflare-workers-ai": _entry(
                    api_key_env_var="CLOUDFLARE_API_TOKEN",
                    base_url="https://api.cloudflare.com{CLOUDFLARE_ACCOUNT_ID}/ai/v1",
                )
            }
        )
        with pytest.raises(UpstreamNotAllowedError):
            connection_pool.get_provider_pooled_client("cloudflare-workers-ai")
        factory.assert_not_called()


# --- the alert itself ----------------------------------------------------------------


class TestEndpointBlockedAlert:
    def test_one_alert_per_slug_per_hour_and_separate_slugs(self, channel):
        report = provider_endpoint_alerts.report_provider_endpoint_blocked
        assert report("openai", reason="host_not_allowlisted", hostname=BAD_HOST) is True
        assert report("openai", reason="scheme_not_https", hostname=BAD_HOST) is False
        assert report("groq", reason="host_not_allowlisted", hostname=BAD_HOST) is True
        assert [(a.kind, a.subject) for a in channel] == [
            ("provider_endpoint_blocked", "openai"),
            ("provider_endpoint_blocked", "groq"),
        ]
        provider_endpoint_alerts.forget_alert("openai")
        assert report("openai", reason="host_not_allowlisted", hostname=BAD_HOST) is True

    def test_db_claim_dedupes_across_replicas(self, monkeypatch):
        claims = []

        def _claim(kind, subject, cooldown_seconds, amount_usd):
            claims.append((kind, subject, cooldown_seconds))
            return len(claims) == 1

        sent = []
        monkeypatch.setattr(provider_endpoint_alerts, "_submit", lambda fn, *args: fn(*args))
        monkeypatch.setattr("src.db.spend_guard.claim_alert", _claim)
        monkeypatch.setattr(spend_alerts, "send", lambda alert, *a, **k: sent.append(alert))
        provider_endpoint_alerts._alerted_at.clear()
        report = provider_endpoint_alerts.report_provider_endpoint_blocked
        report("openai", reason="host_not_allowlisted", hostname=BAD_HOST)
        provider_endpoint_alerts.forget_alert("openai")  # a second replica
        report("openai", reason="host_not_allowlisted", hostname=BAD_HOST)
        provider_endpoint_alerts._alerted_at.clear()
        assert claims == [("provider_endpoint_blocked", "openai", 3600)] * 2
        assert len(sent) == 1

    def test_a_failing_channel_never_reaches_the_caller(self, monkeypatch):
        monkeypatch.setattr(provider_endpoint_alerts, "_submit", lambda fn, *args: fn(*args))

        def _boom(*_a, **_k):
            raise RuntimeError("alert channel down")

        monkeypatch.setattr(spend_alerts, "deliver", _boom)
        provider_endpoint_alerts._alerted_at.clear()
        report = provider_endpoint_alerts.report_provider_endpoint_blocked
        assert report("openai", reason="host_not_allowlisted", hostname=BAD_HOST) is True
        # The failed delivery re-arms the slug instead of going quiet for an hour.
        assert "openai" not in provider_endpoint_alerts._alerted_at
