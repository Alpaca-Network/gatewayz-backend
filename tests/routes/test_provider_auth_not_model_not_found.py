"""A provider rejecting Gatewayz's OWN key is not "model not found".

Production 2026-12-01. Anthropic and OpenAI rejected our platform keys (401:
"invalid x-api-key", "Incorrect API key provided"). The logs said

    [WARN] Provider error: provider=anthropic ... error=Client error '401 Unauthorized'
    [ERRO] [ChatHandler] Request failed: 502 ... provider_error

and the caller got

    400 Model 'anthropic/claude-haiku-4-5-20251001' not found

on /v1/messages and /v1/chat/completions, for models that are in the catalog.

Mechanism: ChatHandler turned the 401 into a generic 502, the route's failover
loop moved on to the next provider in the chain (openrouter for anthropic/* and
openai/*), that provider answered 404 for the id, ChatHandler turned THAT into
400 model_not_found, and the failover loop raised the last error it saw.

Now: a rejected platform key is a 503 provider_unavailable with an ops alert,
and a fallback's "not found" never replaces an earlier, different failure.
BYOK keys keep their behaviour: a customer's own key is theirs to fix.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
import pytest
from fastapi import BackgroundTasks, HTTPException

import src.services.provider_auth_alerts as auth_alerts
import src.services.provider_failover as pf
from src.handlers.chat_handler import ChatInferenceHandler
from src.routes.chat_dispatch import dispatch_non_streaming, dispatch_streaming
from src.services.provider_failover import (
    PROVIDER_CREDENTIALS_UNAVAILABLE_MESSAGE,
    ProviderCredentialsUnavailable,
    is_model_not_found_error,
    select_failover_error,
)

EXPECTED_MESSAGE = (
    "This model is temporarily unavailable: the upstream provider rejected Gatewayz's "
    "credentials. The team has been alerted; please retry later or use a different model."
)
# Built at runtime: an obvious fake, kept out of secret scanners' way.
KEY_FRAGMENT = "-".join(["sk", "proj", "fake0000"])


# --------------------------------------------------------------------------
# Upstream errors, in the shapes the provider clients actually raise
# --------------------------------------------------------------------------


def _anthropic_401() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(
        401,
        request=request,
        json={
            "type": "error",
            "error": {"type": "authentication_error", "message": "invalid x-api-key"},
        },
    )
    return httpx.HTTPStatusError(
        "Client error '401 Unauthorized' for url 'https://api.anthropic.com/v1/messages'",
        request=request,
        response=response,
    )


def _openai_401() -> openai.AuthenticationError:
    body = {
        "error": {
            "message": f"Incorrect API key provided: {KEY_FRAGMENT}.",
            "type": "invalid_request_error",
            "code": "invalid_api_key",
        }
    }
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(401, request=request, json=body)
    return openai.AuthenticationError(f"Error code: 401 - {body}", response=response, body=body)


def _fallback_404() -> openai.NotFoundError:
    body = {"error": {"message": "No endpoints found for this model.", "code": 404}}
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    response = httpx.Response(404, request=request, json=body)
    return openai.NotFoundError(f"Error code: 404 - {body}", response=response, body=body)


AUTH_ERRORS = {"anthropic": _anthropic_401, "openai": _openai_401}
MSGS = [{"role": "user", "content": "hi"}]
MODELS = {
    "anthropic": "anthropic/claude-haiku-4-5-20251001",
    "openai": "openai/gpt-5.6-terra",
}


@pytest.fixture(autouse=True)
def _no_real_alerts():
    """Nothing in these tests may email, page or touch the database."""
    with (
        patch.object(pf, "alert_provider_auth_failure"),
        patch.object(auth_alerts, "report_provider_auth_failed") as report,
    ):
        yield report


def _routing(failures: dict[str, Exception]) -> dict:
    """PROVIDER_ROUTING with each named provider's client raising its failure."""
    from src.handlers import provider_registry

    def make(provider):
        def _raise(*_args, **_kwargs):
            raise failures[provider]

        return _raise

    fakes = {
        name: {"request": make(name), "stream": make(name), "process": lambda r: r}
        for name in failures
    }
    return {**provider_registry.PROVIDER_ROUTING, **fakes}


def _handler(byok_token=None) -> ChatInferenceHandler:
    handler = ChatInferenceHandler(api_key=None, request=None)
    handler.user = {"id": 1, "key_id": 7}
    handler.is_anonymous = False
    handler.request_id = "req_test"
    handler._bind_byok = lambda provider: byok_token
    handler._unbind_byok = lambda token: None
    return handler


def _assert_provider_unavailable(exc: HTTPException) -> None:
    assert exc.status_code == 503, (exc.status_code, exc.detail)
    error = exc.detail["error"]
    assert error["code"] == "provider_unavailable"
    assert error["type"] == "api_error"
    assert error["message"] == EXPECTED_MESSAGE
    assert not is_model_not_found_error(exc)
    text = str(exc.detail)
    assert KEY_FRAGMENT not in text
    assert "x-api-key" not in text
    assert "not found" not in text.lower()


def test_the_message_is_the_one_promised():
    assert PROVIDER_CREDENTIALS_UNAVAILABLE_MESSAGE == EXPECTED_MESSAGE


# --------------------------------------------------------------------------
# ChatHandler: the request path both /v1/chat/completions and /v1/messages use
# --------------------------------------------------------------------------


@pytest.mark.parametrize("provider", sorted(AUTH_ERRORS))
def test_handler_turns_a_rejected_platform_key_into_503(provider, _no_real_alerts):
    from src.handlers import provider_registry

    routing = _routing({provider: AUTH_ERRORS[provider]()})
    with patch.object(provider_registry, "PROVIDER_ROUTING", routing):
        with pytest.raises(HTTPException) as caught:
            _handler()._call_provider(provider, MODELS[provider], MSGS)

    assert isinstance(caught.value, ProviderCredentialsUnavailable)
    _assert_provider_unavailable(caught.value)
    _no_real_alerts.assert_called_once_with(provider, MODELS[provider])


@pytest.mark.parametrize("provider", sorted(AUTH_ERRORS))
def test_streaming_handler_turns_a_rejected_platform_key_into_503(provider, _no_real_alerts):
    from src.handlers import provider_registry

    routing = _routing({provider: AUTH_ERRORS[provider]()})

    async def consume():
        stream = _handler()._call_provider_stream(
            provider, MODELS[provider], [{"role": "user", "content": "hi"}]
        )
        async for _ in stream:
            pass

    with patch.object(provider_registry, "PROVIDER_ROUTING", routing):
        with pytest.raises(HTTPException) as caught:
            asyncio.run(consume())

    _assert_provider_unavailable(caught.value)
    _no_real_alerts.assert_called_once_with(provider, MODELS[provider])


def test_a_customers_own_byok_key_keeps_its_existing_answer(_no_real_alerts):
    from src.handlers import provider_registry

    routing = _routing({"openai": _openai_401()})
    token = object()
    with (
        patch.object(provider_registry, "PROVIDER_ROUTING", routing),
        patch("src.services.byok.byok_key_used", return_value=True),
    ):
        with pytest.raises(HTTPException) as caught:
            _handler(byok_token=token)._call_provider(
                "openai", MODELS["openai"], [{"role": "user", "content": "hi"}]
            )

    assert not isinstance(caught.value, ProviderCredentialsUnavailable)
    assert caught.value.status_code == 502  # unchanged: the BYOK path's existing status
    _no_real_alerts.assert_not_called()


def test_a_byok_stream_rejection_is_left_to_the_route_as_before(_no_real_alerts):
    from src.handlers import provider_registry

    upstream = _openai_401()
    routing = _routing({"openai": upstream})

    async def consume():
        async for _ in _handler(byok_token=object())._call_provider_stream(
            "openai", MODELS["openai"], []
        ):
            pass

    with (
        patch.object(provider_registry, "PROVIDER_ROUTING", routing),
        patch("src.services.byok.byok_key_used", return_value=True),
    ):
        with pytest.raises(openai.AuthenticationError):
            asyncio.run(consume())
    _no_real_alerts.assert_not_called()


def test_a_bound_but_unused_byok_key_means_the_rejected_key_was_ours(_no_real_alerts):
    """The client read the platform key even though a customer key was bound."""
    from src.handlers import provider_registry

    routing = _routing({"openai": _openai_401()})
    with (
        patch.object(provider_registry, "PROVIDER_ROUTING", routing),
        patch("src.services.byok.byok_key_used", return_value=False),
    ):
        with pytest.raises(HTTPException) as caught:
            _handler(byok_token=object())._call_provider("openai", MODELS["openai"], [])
    _assert_provider_unavailable(caught.value)


# --------------------------------------------------------------------------
# The route's failover loops: the reproduction of the production bug
# --------------------------------------------------------------------------


def _dispatch_kwargs(model: str, *, anonymous: bool = False, **overrides):
    base = {
        "is_anonymous": anonymous,
        "provider_chain": [model.split("/")[0], "openrouter"],
        "messages": [{"role": "user", "content": "hi"}],
        "original_model": model,
        "optional": {},
        "model": model,
        "provider": model.split("/")[0],
        "api_key": "test-key",
        "background_tasks": BackgroundTasks(),
        "request": None,
        "user": {"id": 1},
        "trial": {"is_trial": False},
    }
    base.update(overrides)
    return base


def _real_handler_call(failures: dict[str, Exception]):
    """ChatInferenceHandler.process reduced to its provider call: the real
    _call_provider, so the errors are exactly the ones the handler raises."""

    async def fake_process(self, internal_request):
        self.user = {"id": 1}
        self.is_anonymous = False
        self.request_id = "req_test"
        with (
            patch.object(ChatInferenceHandler, "_bind_byok", lambda s, p: None),
            patch.object(ChatInferenceHandler, "_unbind_byok", staticmethod(lambda t: None)),
        ):
            self._call_provider(internal_request.provider, internal_request.model, [])

    return fake_process


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", sorted(AUTH_ERRORS))
async def test_chat_completions_non_stream_is_503_not_model_not_found(provider):
    from src.handlers import provider_registry

    failures = {provider: AUTH_ERRORS[provider](), "openrouter": _fallback_404()}
    routing = _routing(failures)
    with (
        patch.object(provider_registry, "PROVIDER_ROUTING", routing),
        patch.object(ChatInferenceHandler, "process", new=_real_handler_call(failures)),
    ):
        with pytest.raises(HTTPException) as caught:
            await dispatch_non_streaming(**_dispatch_kwargs(MODELS[provider]))

    _assert_provider_unavailable(caught.value)


@pytest.mark.asyncio
async def test_the_fallbacks_404_alone_is_what_used_to_reach_the_caller():
    """Pins the mechanism: the fallback's own answer IS model_not_found."""
    from src.handlers import provider_registry

    routing = _routing({"openrouter": _fallback_404()})
    with patch.object(provider_registry, "PROVIDER_ROUTING", routing):
        with pytest.raises(HTTPException) as caught:
            _handler()._call_provider("openrouter", MODELS["anthropic"], [])
    assert caught.value.status_code == 400
    assert is_model_not_found_error(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", sorted(AUTH_ERRORS))
async def test_chat_completions_stream_is_503_not_model_not_found(provider):
    from src.handlers import provider_registry

    failures = {provider: AUTH_ERRORS[provider](), "openrouter": _fallback_404()}
    routing = _routing(failures)

    async def fake_process_stream(self, internal_request):
        self.user = {"id": 1}
        self.is_anonymous = False
        self.request_id = "req_test"
        self._bind_byok = lambda p: None
        self._unbind_byok = lambda t: None
        async for chunk in self._call_provider_stream(
            internal_request.provider, internal_request.model, []
        ):
            yield chunk

    kwargs = _dispatch_kwargs(MODELS[provider])
    for key in ("model", "provider"):
        kwargs.pop(key)
    kwargs.update(
        api_key_id=1,
        request_id="req_test",
        rl_pre=None,
        tracker=None,
        environment_tag="test",
        session_id=None,
        rate_limit_mgr=None,
        client_ip=None,
    )
    with (
        patch.object(provider_registry, "PROVIDER_ROUTING", routing),
        patch.object(ChatInferenceHandler, "process_stream", new=fake_process_stream),
    ):
        response = await dispatch_streaming(**kwargs)
        body = "".join([chunk async for chunk in response.body_iterator])

    # A stream reports provider failures as an SSE error chunk.
    errors = [
        json.loads(line[len("data: ") :])["error"]
        for line in body.splitlines()
        if line.startswith("data: {") and '"error"' in line
    ]
    assert errors == [
        {
            "message": EXPECTED_MESSAGE,
            "type": "api_error",
            "code": "provider_unavailable",
            "status": 503,
        }
    ]
    assert "not found" not in body.lower()
    assert KEY_FRAGMENT not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", sorted(AUTH_ERRORS))
async def test_anonymous_non_stream_is_503_not_model_not_found(provider, _no_real_alerts):
    import src.routes.chat_dispatch as dispatch

    failures = {provider: AUTH_ERRORS[provider](), "openrouter": _fallback_404()}
    with patch.object(dispatch, "PROVIDER_ROUTING", _routing(failures)):
        with pytest.raises(HTTPException) as caught:
            await dispatch_non_streaming(**_dispatch_kwargs(MODELS[provider], anonymous=True))

    _assert_provider_unavailable(caught.value)
    _no_real_alerts.assert_called_once()


@pytest.mark.asyncio
async def test_a_model_no_provider_carries_is_still_model_not_found():
    """The carve-out: when every attempt says "not found", that is the answer."""
    from src.handlers import provider_registry

    failures = {"anthropic": _fallback_404(), "openrouter": _fallback_404()}
    routing = _routing(failures)
    with (
        patch.object(provider_registry, "PROVIDER_ROUTING", routing),
        patch.object(ChatInferenceHandler, "process", new=_real_handler_call(failures)),
    ):
        with pytest.raises(HTTPException) as caught:
            await dispatch_non_streaming(**_dispatch_kwargs(MODELS["anthropic"]))

    assert caught.value.status_code == 400
    assert is_model_not_found_error(caught.value)


def test_the_provider_selector_keeps_the_primarys_reason():
    from src.services.provider_selector import ProviderSelector

    selector = ProviderSelector.__new__(ProviderSelector)
    primary = SimpleNamespace(name="anthropic", model_id="claude-haiku-4-5", priority=0)
    fallback = SimpleNamespace(name="openrouter", model_id="anthropic/claude-haiku-4-5", priority=1)
    registry = SimpleNamespace(
        get_model=lambda m: object(),
        select_provider=lambda **kw: primary,
        get_fallback_providers=lambda **kw: [fallback],
        disable_provider=lambda *a: None,
    )
    tracker = SimpleNamespace(
        is_available=lambda m, p: True,
        record_failure=lambda m, p: False,
        record_success=lambda m, p: None,
    )
    selector.registry = registry
    selector.health_tracker = tracker
    unavailable = pf.provider_credentials_unavailable("anthropic", "m")

    def execute(provider, model):
        if provider == "anthropic":
            raise unavailable
        raise HTTPException(status_code=400, detail={"error": {"code": "model_not_found"}})

    result = selector.execute_with_failover(model_id="m", execute_fn=execute)
    assert result["success"] is False
    assert result["exception"] is unavailable


# --------------------------------------------------------------------------
# select_failover_error
# --------------------------------------------------------------------------


def _not_found_400():
    return HTTPException(status_code=400, detail={"error": {"code": "MODEL_NOT_FOUND"}})


def test_select_prefers_the_rejected_key_over_a_later_not_found():
    unavailable = pf.provider_credentials_unavailable("anthropic", "m")
    assert select_failover_error([unavailable, _not_found_400()]) is unavailable


def test_select_prefers_any_earlier_real_failure_over_a_later_not_found():
    outage = HTTPException(status_code=502, detail="upstream down")
    assert select_failover_error([outage, HTTPException(status_code=404)]) is outage


def test_select_keeps_the_last_error_when_it_is_not_a_not_found():
    unavailable = pf.provider_credentials_unavailable("anthropic", "m")
    rate_limited = HTTPException(status_code=429, detail="slow down")
    assert select_failover_error([unavailable, rate_limited]) is rate_limited


def test_select_keeps_not_found_when_every_attempt_said_so():
    last = _not_found_400()
    assert select_failover_error([HTTPException(status_code=404), last]) is last
    assert select_failover_error([]) is None


# --------------------------------------------------------------------------
# The client-facing envelopes
# --------------------------------------------------------------------------


def test_openai_envelope_is_passed_through_unchanged():
    from starlette.requests import Request

    from src.utils.error_handlers import detailed_http_exception_handler

    exc = pf.provider_credentials_unavailable("openai", MODELS["openai"])
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    response = asyncio.run(detailed_http_exception_handler(request, exc))
    assert response.status_code == 503
    assert b'"code":"provider_unavailable"' in response.body
    assert b"not found" not in response.body.lower()


def test_anthropic_envelope_is_an_api_error_503_with_the_message():
    from src.services.anthropic_messages.errors import to_anthropic_error

    out = to_anthropic_error(pf.provider_credentials_unavailable("anthropic", MODELS["anthropic"]))
    assert out.status_code == 503
    assert out.detail["type"] == "error"
    assert out.detail["error"]["type"] == "api_error"
    assert out.detail["error"]["message"] == EXPECTED_MESSAGE


@pytest.mark.parametrize("stream", [False, True])
def test_v1_messages_returns_503_not_model_not_found(monkeypatch, stream):
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient

    from src.main import app
    from src.security.identity import RequestIdentity

    monkeypatch.setenv("MESSAGES_PASSTHROUGH_ENABLED", "true")

    async def failing_chat_completions(**kwargs):
        raise pf.provider_credentials_unavailable("anthropic", MODELS["anthropic"])

    identity = RequestIdentity(
        kind="api_key",
        user_id=7,
        api_key="placeholder-key",
        auth_method="privy",
        is_guest=False,
        wallet_addresses=(),
        user={"id": 7, "auth_method": "privy"},
    )
    with (
        patch("src.routes.chat.chat_completions", new=failing_chat_completions),
        patch(
            "src.routes.messages.get_request_identity",
            new=AsyncMock(return_value=identity),
        ),
    ):
        resp = TestClient(app).post(
            "/v1/messages",
            json={
                "model": MODELS["anthropic"],
                "max_tokens": 16,
                "stream": stream,
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={"x-api-key": "placeholder-key", "anthropic-version": "2023-06-01"},
        )

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["error"]["type"] == "api_error"
    assert body["error"]["message"] == EXPECTED_MESSAGE
    assert "not found" not in resp.text.lower()


# --------------------------------------------------------------------------
# Ops alert: spend guard channel, kind provider_auth_failed, off the request path
# --------------------------------------------------------------------------


_REAL_REPORT = auth_alerts.report_provider_auth_failed


@pytest.fixture
def real_reporter():
    """The real report function, with delivery captured instead of run."""
    submitted = []
    auth_alerts._alerted_at.clear()
    def capture(fn, *args):
        submitted.append((fn, args))

    with patch.object(auth_alerts, "_submit", side_effect=capture):
        yield SimpleNamespace(
            report=_REAL_REPORT, deliver=auth_alerts._deliver, submitted=submitted
        )
    auth_alerts._alerted_at.clear()


def test_alert_is_queued_off_the_request_path_and_deduped(real_reporter):
    assert real_reporter.report("anthropic", "m1") is True
    assert real_reporter.report("anthropic", "m2") is False  # same hour
    assert real_reporter.report("openai", "m3") is True
    assert [args for _, args in real_reporter.submitted] == [
        ("anthropic", "m1"),
        ("openai", "m3"),
    ]


def test_alert_is_a_spend_guard_provider_auth_failed_alert(real_reporter):
    from src.services.spend_guard import alerts as spend_alerts

    delivered = []

    def fake_deliver(alert, **_):
        delivered.append(alert)
        return spend_alerts.DeliveryResult(claimed=True, emailed=True)

    with patch.object(spend_alerts, "deliver", side_effect=fake_deliver):
        assert real_reporter.deliver("anthropic", MODELS["anthropic"]) is True

    (alert,) = delivered
    assert alert.kind == "provider_auth_failed" == spend_alerts.KIND_PROVIDER_AUTH_FAILED
    assert alert.subject == "anthropic"
    assert alert.cooldown_s == 3600
    assert KEY_FRAGMENT not in str(alert)


def test_a_failed_delivery_never_raises_and_rearms(real_reporter):
    from src.services.spend_guard import alerts as spend_alerts

    real_reporter.report("anthropic", "m")
    with patch.object(spend_alerts, "deliver", side_effect=RuntimeError("db down")):
        assert real_reporter.deliver("anthropic", "m") is False
    assert real_reporter.report("anthropic", "m") is True


def test_a_broken_alert_module_cannot_change_the_response():
    with patch.object(auth_alerts, "report_provider_auth_failed", side_effect=RuntimeError):
        exc = pf.provider_credentials_unavailable("anthropic", "m")
    _assert_provider_unavailable(exc)


# --------------------------------------------------------------------------
# Catalog/health side: an auth failure never hides a model
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [
        ("fail", 503, f"HTTP 503: {EXPECTED_MESSAGE}"),
        ("fail", 401, "HTTP 401: User not found."),  # OpenRouter's words for a dead key
        ("fail", 403, "HTTP 403: Model not found for this key"),
        ("error", None, f"{EXPECTED_MESSAGE} (provider_unavailable)"),
    ],
)
def test_health_sweep_never_hard_fails_a_model_on_an_auth_failure(status, code, error):
    from src.services.monitoring.model_health_sweep import classify_probe_result

    assert classify_probe_result(status, code, error) == "soft"


def test_health_sweep_still_hard_fails_a_real_not_found():
    from src.services.monitoring.model_health_sweep import classify_probe_result

    assert classify_probe_result("fail", 404, "HTTP 404: Model 'x' not found") == "hard_fail"
    assert classify_probe_result("fail", 400, "HTTP 400: Model 'x' not found") == "hard_fail"


def test_v1_messages_stream_error_event_carries_the_message():
    """The SSE error chunk above, as an Anthropic `error` event on /v1/messages."""
    from src.services.anthropic_messages.stream import translate_stream

    detail = pf.provider_credentials_unavailable("anthropic", MODELS["anthropic"]).detail

    async def pipeline():
        yield f"data: {json.dumps({'error': detail['error']})}\n\n"
        yield "data: [DONE]\n\n"

    async def collect():
        return [f async for f in translate_stream(pipeline(), MODELS["anthropic"], "msg_x")]

    frames = asyncio.run(collect())
    errors = [f for f in frames if f.startswith("event: error")]
    assert len(errors) == 1
    event = json.loads(errors[0].split("data: ", 1)[1])
    assert event["error"]["type"] == "api_error"
    assert event["error"]["message"] == EXPECTED_MESSAGE
