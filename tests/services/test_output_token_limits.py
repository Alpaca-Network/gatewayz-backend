"""max_tokens is clamped to the model's output limit instead of failing upstream.

Production 2026-12-01: Claude Code (large max_tokens) on qwen/qwen3.8-27b got
``400 Provider 'groq' returned an error ...: max_tokens must be less than or
equal to 16384``. Groq reports the limit in /openai/v1/models
(max_completion_tokens); the catalog dropped it and the request path never
looked at it.
"""

from __future__ import annotations

import ast
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import src.services.cache.model_capabilities_cache as cache
from src.services import output_token_limits as otl

GROQ_ERROR = (
    "Error code: 400 - {'error': {'message': 'max_tokens must be less than or equal to "
    "`16384`, the maximum value for `max_tokens` is less than the `context_window` for "
    "this model', 'type': 'invalid_request_error', 'param': 'max_tokens'}}"
)
SRC = Path(__file__).resolve().parents[2] / "src"


@pytest.fixture
def limits(monkeypatch):
    """Seed the capabilities cache with provider-reported limits (no DB)."""

    def _seed(provider_limits=None, contexts=None, by_model=None):
        monkeypatch.setattr(cache, "_provider_output_limits", dict(provider_limits or {}))
        monkeypatch.setattr(cache, "_provider_context_lengths", dict(contexts or {}))
        monkeypatch.setattr(cache, "_model_provider_output_limits", dict(by_model or {}))
        monkeypatch.setattr(cache, "_cache_loaded", True)
        monkeypatch.setattr(cache, "_cache_loaded_at", time.monotonic())

    _seed()
    return _seed


# --- catalog --------------------------------------------------------------


def test_groq_normalizer_keeps_max_completion_tokens_and_context_window():
    from src.services.providers.groq_catalog import normalize_groq_model

    model = normalize_groq_model(
        {
            "id": "qwen/qwen3.8-27b",
            "context_window": 131072,
            "max_completion_tokens": 16384,
            "pricing": {"prompt": "0.0000008", "completion": "0.000004"},
        }
    )
    assert model["max_output_tokens"] == 16384
    assert model["context_length"] == 131072


def test_groq_normalizer_without_a_limit_reports_none():
    from src.services.providers.groq_catalog import normalize_groq_model

    model = normalize_groq_model(
        {
            "id": "qwen/qwen3.8-27b",
            "max_completion_tokens": "n/a",
            "pricing": {"prompt": "0.0000008", "completion": "0.000004"},
        }
    )
    assert model["max_output_tokens"] is None


def test_sync_persists_groq_limit_as_reported_max_output(monkeypatch):
    import src.services.model_catalog_sync as sync
    from src.services.providers.groq_catalog import normalize_groq_model

    monkeypatch.setattr(sync, "get_provider_format", lambda slug: "per_1m")
    model = normalize_groq_model(
        {
            "id": "qwen/qwen3.8-27b",
            "context_window": 131072,
            "max_completion_tokens": 16384,
            "pricing": {"prompt": "0.0000008", "completion": "0.000004"},
        }
    )
    row = sync.transform_normalized_model_to_db_schema(model, 1, "groq")
    assert row["max_output_tokens"] == 16384
    assert row["metadata"]["max_output_tokens_reported"] == 16384


@pytest.mark.parametrize(
    "model",
    [
        {"source_gateway": "deepinfra", "raw_deepinfra": {"max_completion_tokens": 8192}},
        {"source_gateway": "moonshot", "raw_moonshot": {"max_output_tokens": 8192}},
        {"top_provider": {"max_completion_tokens": 8192}},
        {"max_completion_tokens": 8192},
    ],
)
def test_sync_reads_a_limit_any_provider_reports(model):
    from src.services.model_catalog_sync import extract_capabilities

    assert extract_capabilities({"id": "a/b", **model})["max_output_tokens"] == 8192


def test_sync_does_not_treat_bare_max_tokens_as_an_output_limit():
    from src.services.model_catalog_sync import extract_capabilities

    model = {"id": "a/b", "source_gateway": "x", "raw_x": {"max_tokens": 131072}}
    assert extract_capabilities(model)["max_output_tokens"] is None


def test_vertex_normalizer_keeps_output_token_limit():
    from src.services.providers.google_vertex_catalog import _normalize_vertex_api_model

    model = _normalize_vertex_api_model(
        {
            "name": "publishers/google/models/gemini-2.5-flash",
            "inputTokenLimit": 1048576,
            "outputTokenLimit": 65535,
            "supportedActions": {"generateContent": True},
        }
    )
    assert model is not None
    assert model["max_output_tokens"] == 65535


def test_cache_only_trusts_provider_reported_limits():
    rows = [
        {
            "provider_model_id": "groq/qwen/qwen3.8-27b",
            "max_output_tokens": 16384,
            "reported_max_output": 16384,
            "context_length": 131072,
            "providers": {"slug": "groq"},
        },
        {
            # Seeded family guess (20260401000008), not reported by the provider.
            "provider_model_id": "anthropic/claude-sonnet-4.5",
            "max_output_tokens": 8192,
            "reported_max_output": None,
            "providers": {"slug": "anthropic"},
        },
    ]
    try:
        with (
            patch(
                "src.db.model_capabilities_db.get_all_model_capability_flags",
                return_value=rows,
            ),
            patch("src.db.model_capabilities_db.get_all_quality_scores", return_value=[]),
        ):
            cache.load_model_capabilities_cache(force=True)
            assert cache.get_provider_output_limit("groq", "qwen/qwen3.8-27b") == 16384
            assert cache.get_provider_output_limit("GROQ", "groq/qwen/qwen3.8-27b") == 16384
            assert cache.get_provider_context_length("groq", "qwen/qwen3.8-27b") == 131072
            assert cache.get_provider_output_limit("anthropic", "claude-sonnet-4.5") is None
            assert cache.get_model_provider_output_limits("qwen/qwen3.8-27b") == {"groq": 16384}
            prefixed = cache.get_model_provider_output_limits("groq/qwen/qwen3.8-27b")
            assert prefixed == {"groq": 16384}
    finally:
        cache.invalidate_model_capabilities_cache()


# --- clamping -------------------------------------------------------------


def test_clamps_max_tokens_to_the_provider_limit(limits):
    limits({("groq", "qwen/qwen3.8-27b"): 16384})
    kwargs = {"max_tokens": 32000, "temperature": 0.2}
    out = otl.clamp_output_tokens("groq", "qwen/qwen3.8-27b", kwargs)
    assert out == {"max_tokens": 16384, "temperature": 0.2}
    assert kwargs["max_tokens"] == 32000  # shared across failover; never mutated


def test_clamps_max_completion_tokens_too(limits):
    limits({("deepinfra", "a/b"): 4096})
    out = otl.clamp_output_tokens("deepinfra", "a/b", {"max_completion_tokens": 9000})
    assert out == {"max_completion_tokens": 4096}


def test_no_clamp_when_the_limit_is_unknown(limits):
    kwargs = {"max_tokens": 64000}
    assert otl.clamp_output_tokens("deepinfra", "unknown/model", kwargs) is kwargs
    assert otl.clamp_output_tokens(None, "qwen/qwen3.8-27b", kwargs) is kwargs


def test_no_clamp_when_under_the_limit(limits):
    limits({("groq", "m"): 16384})
    kwargs = {"max_tokens": 1000}
    assert otl.clamp_output_tokens("groq", "m", kwargs) is kwargs


def test_known_limits_table_covers_groq_qwen_before_the_next_sync(limits):
    out = otl.clamp_output_tokens("groq", "qwen/qwen3.8-27b", {"max_tokens": 32000})
    assert out["max_tokens"] == 16384
    # The table is per provider: the same id elsewhere is not clamped.
    other = otl.clamp_output_tokens("deepinfra", "qwen/qwen3.8-27b", {"max_tokens": 32000})
    assert other == {"max_tokens": 32000}


def test_clamps_to_the_room_left_in_the_context_window(limits):
    limits({("groq", "m"): 16384}, {("groq", "m"): 20000})
    out = otl.clamp_output_tokens("groq", "m", {"max_tokens": 32000}, input_tokens=12000)
    assert out["max_tokens"] == 8000
    # No room left: keep the output limit, the provider reports the long prompt.
    out = otl.clamp_output_tokens("groq", "m", {"max_tokens": 32000}, input_tokens=25000)
    assert out["max_tokens"] == 16384


def test_request_clamp_uses_the_largest_limit_when_every_provider_is_known(limits):
    limits(by_model={"a/b": {"groq": 16384, "cerebras": 32768}})
    req = SimpleNamespace(model="a/b", max_tokens=64000)
    assert otl.clamp_request_max_tokens(req) == 32768
    assert req.max_tokens == 32768


def test_request_clamp_skips_when_one_provider_is_unknown(limits):
    limits(by_model={"a/b": {"groq": 16384, "deepinfra": None}})
    req = SimpleNamespace(model="a/b", max_tokens=64000)
    assert otl.clamp_request_max_tokens(req) is None
    assert req.max_tokens == 64000


def test_request_clamp_fills_unknown_providers_from_the_known_table(limits):
    limits(by_model={"qwen/qwen3.8-27b": {"groq": None}})
    req = SimpleNamespace(model="qwen/qwen3.8-27b", max_tokens=32000)
    assert otl.clamp_request_max_tokens(req) == 16384


def test_request_clamp_without_catalog_data_is_a_no_op(limits):
    req = SimpleNamespace(model="qwen/qwen3.8-27b", max_tokens=32000)
    assert otl.clamp_request_max_tokens(req) is None
    assert req.max_tokens == 32000


# --- retry-once fallback --------------------------------------------------


@pytest.mark.parametrize(
    "message,expected",
    [
        (GROQ_ERROR, 16384),
        ("max_tokens must be <= 8192", 8192),
        ("max_completion_tokens must be at most 4,096", 4096),
        (
            "max_tokens is too large: 100000. This model supports at most 16384 completion "
            "tokens, whereas you provided 100000.",
            16384,
        ),
        (
            "max_tokens: 100000 > 64000, which is the maximum allowed number of output "
            "tokens for claude-sonnet-4-5",
            64000,
        ),
        (
            "This model's maximum context length is 131072 tokens. However, you requested "
            "140000 tokens (8000 in the messages, 132000 in the completion).",
            123072,
        ),
        ("Invalid API key", None),
        ("max_tokens must be greater than or equal to 1", None),
        ("`inputs` tokens + `max_new_tokens` must be <= 131073", None),
        (None, None),
    ],
)
def test_parse_output_limit_error(message, expected):
    assert otl.parse_output_limit_error(message) == expected


def test_retries_once_with_the_stated_limit():
    calls = []

    def call(kwargs):
        calls.append(kwargs["max_tokens"])
        if kwargs["max_tokens"] > 16384:
            raise RuntimeError(GROQ_ERROR)
        return "ok"

    assert otl.call_with_output_limit_retry(call, {"max_tokens": 32000}, "groq", "m") == "ok"
    assert calls == [32000, 16384]


def test_never_retries_more_than_once():
    calls = []

    def call(kwargs):
        calls.append(kwargs["max_tokens"])
        raise RuntimeError(f"max_tokens must be <= {kwargs['max_tokens'] - 1}")

    with pytest.raises(RuntimeError):
        otl.call_with_output_limit_retry(call, {"max_tokens": 32000})
    assert calls == [32000, 31999]


def test_other_errors_are_not_retried():
    calls = []

    def call(kwargs):
        calls.append(kwargs)
        raise RuntimeError("Invalid API key")

    with pytest.raises(RuntimeError, match="Invalid API key"):
        otl.call_with_output_limit_retry(call, {"max_tokens": 32000})
    assert len(calls) == 1


def test_no_retry_when_the_stated_limit_is_not_lower():
    calls = []

    def call(kwargs):
        calls.append(kwargs)
        raise RuntimeError("max_tokens must be <= 16384")

    with pytest.raises(RuntimeError):
        otl.call_with_output_limit_retry(call, {"max_tokens": 1000})
    with pytest.raises(RuntimeError):
        otl.call_with_output_limit_retry(call, {"temperature": 1})
    assert len(calls) == 2


def test_async_retry_once():
    calls = []

    async def call(kwargs):
        calls.append(kwargs["max_tokens"])
        if kwargs["max_tokens"] > 16384:
            raise RuntimeError(GROQ_ERROR)
        return "stream"

    result = asyncio.run(otl.acall_with_output_limit_retry(call, {"max_tokens": 32000}))
    assert result == "stream"
    assert calls == [32000, 16384]


# --- request path (chat handler: /v1/chat/completions and /v1/messages) ----


def _handler():
    from src.handlers.chat_handler import ChatInferenceHandler

    handler = ChatInferenceHandler(api_key=None, request=None)
    handler.user = {"id": 1, "key_id": 7}
    handler.is_anonymous = False
    handler.request_id = "req_test"
    return handler


def _routing(**entry):
    from src.handlers import provider_registry

    return patch.object(
        provider_registry, "PROVIDER_ROUTING", {**provider_registry.PROVIDER_ROUTING, **entry}
    )


def test_call_provider_sends_the_clamped_max_tokens(limits):
    seen = []

    def request(messages, model, **kwargs):
        seen.append(kwargs.get("max_tokens"))
        return {"ok": True}

    with _routing(groq={"request": request}):
        result = _handler()._call_provider(
            "groq", "qwen/qwen3.8-27b", [{"role": "user", "content": "hi"}], max_tokens=32000
        )
    assert result == {"ok": True}
    assert seen == [16384]


def test_call_provider_leaves_unknown_models_alone(limits):
    seen = []

    def request(messages, model, **kwargs):
        seen.append(kwargs.get("max_tokens"))
        return {"ok": True}

    with _routing(groq={"request": request}):
        _handler()._call_provider(
            "groq", "some/other-model", [{"role": "user", "content": "hi"}], max_tokens=32000
        )
    assert seen == [32000]


def test_call_provider_retries_once_on_a_max_tokens_400(limits):
    seen = []

    def request(messages, model, **kwargs):
        seen.append(kwargs.get("max_tokens"))
        if kwargs["max_tokens"] > 8192:
            raise RuntimeError(GROQ_ERROR.replace("16384", "8192"))
        return {"ok": True}

    with _routing(groq={"request": request}):
        result = _handler()._call_provider(
            "groq", "unknown/model", [{"role": "user", "content": "hi"}], max_tokens=32000
        )
    assert result == {"ok": True}
    assert seen == [32000, 8192]


def test_call_provider_stream_sends_the_clamped_max_tokens_and_retries(limits):
    seen = []

    def stream(messages, model, **kwargs):
        seen.append(kwargs.get("max_tokens"))
        if model == "unknown/model" and kwargs["max_tokens"] > 4096:
            raise RuntimeError("max_tokens must be less than or equal to `4096`")
        return iter(["chunk"])

    async def consume(model):
        out = []
        async for chunk in _handler()._call_provider_stream(
            "groq", model, [{"role": "user", "content": "hi"}], max_tokens=32000
        ):
            out.append(chunk)
        return out

    with _routing(groq={"stream": stream}):
        assert asyncio.run(consume("qwen/qwen3.8-27b")) == ["chunk"]
        assert asyncio.run(consume("unknown/model")) == ["chunk"]
    assert seen == [16384, 32000, 4096]


def test_passthrough_body_takes_the_clamped_max_tokens():
    """/v1/messages Claude pass-through sends the caller's body, lowered to the
    pipeline's (clamped) max_tokens."""
    from src.services.providers.anthropic_passthrough import Passthrough

    passthrough = Passthrough(
        body={"model": "claude-x", "max_tokens": 64000, "messages": []}, requested_model="claude-x"
    )
    body = passthrough.upstream_body("claude-x", stream=False, max_tokens=32000)
    assert body["max_tokens"] == 32000


def _chat_endpoint_source() -> str:
    path = SRC / "routes" / "chat.py"
    text = path.read_text()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "chat_completions":
            return ast.get_source_segment(text, node)
    raise AssertionError("chat_completions not found")


def test_route_clamps_before_the_spend_cap_and_credit_precheck():
    """The pre-check, hold and spend cap must price the clamped request.
    /v1/messages runs through chat_completions, so this covers both routes."""
    source = _chat_endpoint_source()
    clamp = source.index("clamp_request_max_tokens(req)")
    assert clamp < source.index("await _enforce_key_spend_limit(")
    assert clamp < source.index("_precheck = estimate_and_check_credits(")
    assert clamp < source.index("prepare_upstream_request(")
    messages = (SRC / "routes" / "messages.py").read_text()
    assert "max_tokens=req.max_tokens" in messages
    assert "await chat_completions(" in messages


def test_anonymous_dispatch_clamps_each_attempt():
    source = (SRC / "routes" / "chat_dispatch.py").read_text()
    assert source.count("call_kwargs = clamp_output_tokens(") == 2
