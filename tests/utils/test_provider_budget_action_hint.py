"""Provider-out-of-credit errors carry a machine-readable "ping the team" hint.

Every envelope that tells a caller our provider account is out of credit also carries
``error.action = {"type": "notify_admins", "endpoint": "/v1/support/topup-request",
"method": "POST"}``, keeps its existing fields, and stays a terminal 402.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.services.anthropic_messages.errors import anthropic_error, to_anthropic_error
from src.services.anthropic_messages.stream import _error_event
from src.services.stream_normalizer import create_error_sse_chunk
from src.utils.errors import (
    PROVIDER_CAPACITY_MESSAGE,
    DetailedErrorFactory,
    provider_budget_action,
)

ACTION = {"type": "notify_admins", "endpoint": "/v1/support/topup-request", "method": "POST"}

REAL_ANTHROPIC = (
    "Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', "
    "'message': 'Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits.'}}"
)


def test_the_action_hint():
    assert provider_budget_action() == ACTION
    # A copy every time: callers embed it in mutable envelopes.
    provider_budget_action()["type"] = "x"
    assert provider_budget_action() == ACTION


def test_the_message_names_the_endpoint_and_alternative():
    assert "out of credit" in PROVIDER_CAPACITY_MESSAGE
    assert "has been notified" in PROVIDER_CAPACITY_MESSAGE
    assert "POST /v1/support/topup-request" in PROVIDER_CAPACITY_MESSAGE
    assert "different model" in PROVIDER_CAPACITY_MESSAGE


def test_openai_envelope_keeps_fields_and_adds_action():
    body = DetailedErrorFactory.provider_out_of_credit(
        "anthropic", "claude-sonnet-5", request_id="req_1"
    ).dict(exclude_none=True)
    error = body["error"]
    assert error["status"] == 402
    assert error["code"] == "PROVIDER_ERROR"
    assert error["type"]
    assert error["request_id"] == "req_1"
    assert PROVIDER_CAPACITY_MESSAGE in error["message"]
    assert error["action"] == ACTION
    assert error["context"]["provider"] == "anthropic"


def test_other_errors_carry_no_action():
    body = DetailedErrorFactory.provider_error("x", "y", "boom").dict(exclude_none=True)
    assert "action" not in body["error"]


def _handler():
    from src.handlers.chat_handler import ChatInferenceHandler

    h = ChatInferenceHandler(api_key=None, request=None)
    h.user = {"id": 1, "key_id": 7}
    h.is_anonymous = False
    return h


def test_chat_handler_402_carries_the_action():
    handler = _handler()
    with (
        patch(
            "src.handlers.chat_handler.make_openrouter_request_openai",
            side_effect=Exception(REAL_ANTHROPIC),
        ),
        patch.object(type(handler), "_bind_byok", lambda self, provider: None),
    ):
        with pytest.raises(HTTPException) as excinfo:
            handler._call_provider("testprovider", "claude-sonnet-5", [{"role": "user"}])
    exc = excinfo.value
    assert exc.status_code == 402
    assert exc.detail["error"]["action"] == ACTION
    assert PROVIDER_CAPACITY_MESSAGE in exc.detail["error"]["message"]
    assert "Plans & Billing" not in json.dumps(exc.detail)


def test_byok_budget_errors_do_not_ask_users_to_ping_us():
    handler = _handler()
    with (
        patch(
            "src.handlers.chat_handler.make_openrouter_request_openai",
            side_effect=Exception(REAL_ANTHROPIC),
        ),
        patch.object(type(handler), "_bind_byok", lambda self, provider: "byok"),
    ):
        with pytest.raises(HTTPException) as excinfo:
            handler._call_provider("testprovider", "claude-sonnet-5", [{"role": "user"}])
    assert "notify_admins" not in json.dumps(excinfo.value.detail)


def test_stream_error_chunk_carries_action_and_402():
    chunk = create_error_sse_chunk(
        error_message=PROVIDER_CAPACITY_MESSAGE,
        error_type="capacity_error",
        status=402,
        action=provider_budget_action(),
    )
    data = json.loads(chunk[len("data: ") :])
    assert data["error"]["action"] == ACTION
    assert data["error"]["status"] == 402
    assert data["error"]["type"] == "capacity_error"
    plain = json.loads(create_error_sse_chunk("x", "stream_error")[len("data: ") :])
    assert "action" not in plain["error"]


class _ExplodingStream:
    def __iter__(self):
        return self

    def __next__(self):
        raise Exception(REAL_ANTHROPIC)


async def test_chat_streaming_budget_error_carries_action():
    from src.routes.chat_streaming import stream_generator

    chunks = []
    async for chunk in stream_generator(
        stream=_ExplodingStream(),
        user=None,
        api_key=None,
        model="claude-sonnet-5",
        trial={},
        environment_tag=None,
        session_id=None,
        messages=[{"role": "user", "content": "x"}],
        provider="anthropic",
        is_anonymous=True,
        request_id=None,
    ):
        chunks.append(str(chunk))
    errors = [
        json.loads(c[len("data: ") :])
        for c in chunks
        if c.startswith("data: ") and '"error"' in c
    ]
    assert errors[0]["error"]["action"] == ACTION
    assert errors[0]["error"]["status"] == 402


def test_anthropic_envelope_passes_the_action_through():
    detail = DetailedErrorFactory.provider_out_of_credit("anthropic", "m").dict(exclude_none=True)
    out = to_anthropic_error(HTTPException(status_code=402, detail=detail))
    assert out.status_code == 402
    assert out.detail["type"] == "error"
    assert out.detail["error"]["type"] == "invalid_request_error"
    assert out.detail["error"]["action"] == ACTION
    assert "/v1/support/topup-request" in out.detail["error"]["message"]


def test_anthropic_envelope_recognises_the_mapper_string():
    exc = HTTPException(
        status_code=402,
        detail="Provider 'anthropic' capacity limit reached for model 'claude-sonnet-5'.",
    )
    out = to_anthropic_error(exc)
    assert out.detail["error"]["action"] == ACTION
    assert out.detail["error"]["message"] == PROVIDER_CAPACITY_MESSAGE


def test_anthropic_envelope_without_hint_is_unchanged():
    out = to_anthropic_error(HTTPException(status_code=400, detail="bad request"))
    assert "action" not in out.detail["error"]
    assert anthropic_error(400, "invalid_request_error", "x").detail == {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": "x"},
    }


def test_anthropic_stream_error_event_only_forwards_our_hint():
    ours = _error_event("invalid_request_error", "m", {"type": "notify_admins"})
    assert json.dumps(ACTION)[1:-1] in ours
    foreign = _error_event("api_error", "m", {"type": "visit", "url": "https://evil"})
    assert "evil" not in foreign and "action" not in foreign


def test_mapper_402_string_renders_as_provider_envelope_not_insufficient_credits():
    from fastapi import FastAPI

    from src.utils.error_handlers import detailed_http_exception_handler

    app = FastAPI()
    app.add_exception_handler(HTTPException, detailed_http_exception_handler)

    @app.get("/boom")
    async def boom():
        raise HTTPException(
            status_code=402,
            detail="Provider 'openrouter' capacity limit reached for model 'openai/gpt-5'.",
        )

    @app.get("/credits")
    async def credits():
        raise HTTPException(status_code=402, detail="Insufficient credits")

    client = TestClient(app)
    body = client.get("/boom").json()
    assert body["error"]["action"] == ACTION
    assert body["error"]["context"]["provider"] == "openrouter"
    assert body["error"]["status"] == 402
    other = client.get("/credits").json()
    assert "action" not in other["error"]
    assert other["error"]["code"] != "PROVIDER_ERROR"
