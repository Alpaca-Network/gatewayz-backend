"""Paths that could serve usage without billing it in full.

1. A delivered request whose final charge exceeds the balance is charged what
   the balance holds (debt off) instead of nothing; the pre-check prices
   Claude cache writes, images and the tokenizer gap conservatively.
2. A request is billed at the BYOK routing fee only when the provider client
   actually took the customer's key; keys are checked before they are stored.
3. A high-value model's price below its floor is never used.
4. The free-model set is keyed on the provider's own model id and provider;
   Claude / Anthropic ids are never free.
5. Claude Haiku 5.5's long-context tier is billed above 100K prompt tokens.
6. A delivered request that crosses the daily limit is still charged.
"""

from __future__ import annotations

import asyncio
import dataclasses
import math
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from src.services import byok
from src.services.billing import credit_holds

REF = "6f9b1f0e-3c2a-4d5e-9b8a-1c2d3e4f5a6b"
SENTRY = "sentry_sdk.capture_message"


@pytest.fixture(autouse=True)
def _debt_off(monkeypatch):
    monkeypatch.setattr(credit_holds.Config, "CREDIT_DEBT_ENABLED", False, raising=False)
    monkeypatch.setattr(credit_holds.Config, "CREDIT_HOLDS_ENABLED", False, raising=False)


# --- 1. Delivered shortfall --------------------------------------------------


def _client(balance: float, rpc_results: list[dict]):
    """A Supabase client double: users rows hold `balance` purchased credits;
    each atomic_deduct_credits call returns the next of `rpc_results`."""
    client = MagicMock()

    def table(name):
        t = MagicMock()
        res = MagicMock()
        if name == "api_keys_new":
            res.data = [{"user_id": 7}]
        elif name == "credit_transactions":
            res.data = []
        else:
            res.data = [
                {"id": 7, "subscription_allowance": 0, "purchased_credits": balance, "tier": "pro"}
            ]
        t.select.return_value.eq.return_value.execute.return_value = res
        return t

    client.table.side_effect = table
    calls: list[tuple[str, dict]] = []
    results = list(rpc_results)

    def rpc(name, params):
        calls.append((name, params))
        out = MagicMock()
        out.execute.return_value.data = results.pop(0) if results else {"success": False}
        return out

    client.rpc.side_effect = rpc
    client.calls = calls
    return client


def _deduct(client, amount=2.0, **kwargs):
    from src.db.users import deduct_credits

    with (
        patch("src.db.users.get_supabase_client", return_value=client),
        patch("src.db.plans.is_admin_tier_user", return_value=False),
        patch("src.services.daily_usage_limiter.enforce_daily_usage_limit"),
        patch("src.db.users.invalidate_user_cache"),
        patch("src.db.credit_transactions.get_supabase_client", return_value=client, create=True),
    ):
        deduct_credits("key", amount, "Chat completion - m", {"request_id": REF}, REF, **kwargs)


INSUFFICIENT = {"success": False, "error": "insufficient_credits", "new_balance": 0.4}
OK = {"success": True, "transaction_id": 1, "new_balance": 0}


def test_delivered_shortfall_drains_the_balance_when_debt_is_off():
    client = _client(0.4, [INSUFFICIENT, OK])
    with patch(SENTRY) as sentry:
        _deduct(client, allow_debt=True)  # no exception: the request is billed
    assert [n for n, _ in client.calls] == ["atomic_deduct_credits"] * 2
    drain = client.calls[1][1]
    assert drain["p_tokens_amount"] == pytest.approx(0.4)
    assert drain["p_from_allowance"] == 0 and drain["p_from_purchased"] == pytest.approx(0.4)
    assert drain["p_request_id"] == REF
    assert drain["p_metadata"]["balance_drained"] is True
    assert drain["p_metadata"]["unbilled_usd"] == "1.60000000"
    sentry.assert_called_once()


def test_delivered_shortfall_on_an_empty_balance_is_refused_and_reported():
    client = _client(0.0, [INSUFFICIENT])
    with patch(SENTRY) as sentry:
        with pytest.raises(RuntimeError, match="Insufficient credits"):
            _deduct(client, allow_debt=True)
    assert [n for n, _ in client.calls] == ["atomic_deduct_credits"]
    sentry.assert_called_once()
    assert sentry.call_args.kwargs["extras"]["unbilled_usd"] == pytest.approx(2.0)


def test_a_charge_not_marked_delivered_is_still_refused():
    client = _client(0.4, [INSUFFICIENT, OK])
    with pytest.raises(RuntimeError, match="Insufficient credits"):
        _deduct(client)
    assert [n for n, _ in client.calls] == ["atomic_deduct_credits"]


def test_debt_path_still_wins_when_enabled(monkeypatch):
    monkeypatch.setattr(credit_holds.Config, "CREDIT_DEBT_ENABLED", True, raising=False)
    client = _client(0.4, [INSUFFICIENT])
    with patch(
        "src.db.credit_holds.charge_with_debt",
        return_value={"success": True, "charged_usd": 0.4, "debt_usd": 1.6},
    ) as charge:
        _deduct(client, allow_debt=True)
    charge.assert_called_once()
    assert [n for n, _ in client.calls] == ["atomic_deduct_credits"]


@pytest.mark.asyncio
async def test_post_call_metering_charges_as_delivered():
    from src.services.billing import simple_metering

    with (
        patch("src.db.users.deduct_credits") as deduct,
        patch("src.db.users.record_usage"),
    ):
        await simple_metering.charge_credits(
            api_key="k",
            user={"id": 1},
            cost=0.1,
            description="d",
            model="m",
            tokens=10,
            billing_ref=REF,
        )
    assert deduct.call_args.kwargs["allow_debt"] is True


def test_credit_handler_charges_as_delivered():
    import inspect

    from src.services.billing import credit_handler

    assert "allow_debt=True" in inspect.getsource(credit_handler)


# --- 1b. Pre-check -------------------------------------------------------------


def test_image_allowance_covers_large_images():
    from src.utils.token_estimator import IMAGE_PART_TOKENS

    assert IMAGE_PART_TOKENS >= 4800


def test_cache_write_multiplier_detection():
    from src.utils.token_estimator import request_cache_write_multiplier as mult

    plain = [{"role": "user", "content": "hi"}]
    five = [{"role": "user", "content": [{"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}]}]
    hour = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "x", "cache_control": {"type": "ephemeral", "ttl": "1h"}}
            ],
        }
    ]
    assert mult(plain) == 1.0
    assert mult(five) == 1.25
    assert mult(hour) == 2.0
    assert mult(plain, {"cache_control": {"type": "ephemeral"}}) == 1.25


def test_claude_precheck_prices_input_with_margin_and_cache_writes():
    from src.services.billing import credit_precheck as cp

    hour = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "word " * 400, "cache_control": {"type": "ephemeral", "ttl": "1h"}}
            ],
        }
    ]
    seen = []
    with patch.object(cp, "calculate_cost", side_effect=lambda m, i, o: seen.append(i) or 1.0):
        _, raw, _ = cp.calculate_maximum_cost("anthropic/claude-sonnet-5-5", hour, 100)
        cp.calculate_maximum_cost("openai/gpt-5", hour, 100)
    assert seen[0] == math.ceil(raw * cp.ANTHROPIC_INPUT_SAFETY_FACTOR * 2.0)
    assert seen[1] == raw  # other providers: unchanged


def test_precheck_reads_the_routes_cache_multiplier():
    from src.services.billing import credit_precheck as cp

    request = SimpleNamespace(state=SimpleNamespace(**{cp.CACHE_WRITE_MULTIPLIER_STATE: 1.25}))
    assert cp.cache_write_multiplier(request) == 1.25
    assert cp.cache_write_multiplier(None) == 1.0
    seen = []
    with patch.object(cp, "calculate_cost", side_effect=lambda m, i, o: seen.append(i) or 1.0):
        result = cp.estimate_and_check_credits(
            "claude-opus-5-5",
            [{"role": "user", "content": "hello there"}],
            100.0,
            max_tokens=10,
            cache_write_multiplier=1.25,
        )
    raw = result["input_tokens"]
    assert seen[0] == math.ceil(raw * cp.ANTHROPIC_INPUT_SAFETY_FACTOR * 1.25)


# --- 2. BYOK -----------------------------------------------------------------


def test_byok_binding_is_used_only_when_a_client_takes_the_key():
    token = byok.set_byok_context("anthropic", "customer-key-placeholder")
    try:
        assert byok.byok_key_used(token) is False
        assert byok.get_byok_key_for("openrouter") is None
        assert byok.byok_key_used(token) is False
        assert byok.get_byok_key_for("anthropic") == "customer-key-placeholder"
        assert byok.byok_key_used(token) is True
    finally:
        byok.reset_byok_context(token)
    assert byok.get_byok_key_for("anthropic") is None
    assert byok.byok_key_used(None) is False
    assert byok.byok_key_used(object()) is False


def _byok_handler(monkeypatch, stub):
    import src.db.user_provider_keys as upk
    import src.services.gateway_registry as gr
    from src.config import Config
    from src.handlers.chat_handler import ChatInferenceHandler

    monkeypatch.setattr(Config, "BYOK_ENABLED", True)
    monkeypatch.setattr(upk, "get_decrypted_provider_key", lambda uid, slug: "customer-key")
    monkeypatch.setattr(
        gr, "get_gateway_registry", lambda: {"openrouter": {"async_streaming": True}}
    )
    monkeypatch.setattr("src.handlers.chat_handler.make_openrouter_request_openai", stub)
    handler = ChatInferenceHandler("gw_test_key")
    handler.is_anonymous = False
    handler.user = {"id": 1}
    return handler


def test_handler_bills_in_full_when_the_client_ignores_the_byok_key(monkeypatch):
    handler = _byok_handler(monkeypatch, lambda messages, model, **kw: MagicMock())
    handler._call_provider("openrouter", "openai/gpt-4o", [{"role": "user", "content": "hi"}])
    assert handler.is_byok is False
    assert handler._apply_byok_fee(1.0) == 1.0


def test_handler_bills_the_fee_when_the_client_took_the_key(monkeypatch):
    def stub(messages, model, **kw):
        assert byok.get_byok_key_for("openrouter") == "customer-key"
        return MagicMock()

    handler = _byok_handler(monkeypatch, stub)
    handler._call_provider("openrouter", "openai/gpt-4o", [{"role": "user", "content": "hi"}])
    assert handler.is_byok is True


def test_anthropic_native_client_uses_the_bound_key(monkeypatch):
    from src.services.providers import anthropic_native_client as native

    monkeypatch.setattr(native.Config, "ANTHROPIC_API_KEY", "platform-key-placeholder")
    assert native._headers()["x-api-key"] == "platform-key-placeholder"
    token = byok.set_byok_context("anthropic", "customer-key-placeholder")
    try:
        assert native._headers()["x-api-key"] == "customer-key-placeholder"
        assert byok.byok_key_used(token) is True
    finally:
        byok.reset_byok_context(token)


def test_anthropic_pooled_client_uses_the_bound_key(monkeypatch):
    from src.services import connection_pool

    monkeypatch.setattr(connection_pool.Config, "ANTHROPIC_API_KEY", "platform-key-placeholder")
    seen = {}
    monkeypatch.setattr(
        connection_pool, "get_pooled_client", lambda **kw: seen.update(kw) or MagicMock()
    )
    token = byok.set_byok_context("anthropic", "customer-key-placeholder")
    try:
        connection_pool.get_anthropic_pooled_client()
    finally:
        byok.reset_byok_context(token)
    assert seen["api_key"] == "customer-key-placeholder"
    assert byok.byok_key_used(token) is True


def test_openai_compat_adapter_takes_the_key_only_when_it_builds_the_client(monkeypatch):
    from src.services.providers.adapter_configs import ADAPTERS

    monkeypatch.setattr("src.services.providers.openai_compat.Config.DEEPINFRA_API_KEY", "p")
    monkeypatch.setattr("src.services.providers.openai_compat.Config.GROQ_API_KEY", "p")
    token = byok.set_byok_context("deepinfra", "customer-key-placeholder")
    try:
        client = ADAPTERS["deepinfra"]._get_client()
        assert client.api_key == "customer-key-placeholder"
        assert byok.byok_key_used(token) is True
    finally:
        byok.reset_byok_context(token)
    # groq builds its client from a pooled platform-key factory: never "used".
    token = byok.set_byok_context("groq", "customer-key-placeholder")
    try:
        groq = ADAPTERS["groq"]
        pooled = dataclasses.replace(groq.cfg, client_factory=MagicMock)
        with patch.object(groq, "cfg", pooled):
            groq._get_client()
        assert byok.byok_key_used(token) is False
    finally:
        byok.reset_byok_context(token)


def test_byok_capable_providers():
    capable = byok.byok_capable_providers()
    assert {"anthropic", "openrouter", "deepinfra"} <= capable
    assert "groq" not in capable  # pooled platform-key client
    assert "cerebras" not in capable


def _register(slug, verdict):
    from src.routes import user_provider_keys as route

    body = route.ProviderKeyRequest(provider_slug=slug, api_key="customer-key-placeholder")

    async def verify(_slug, _key):
        return verdict

    with (
        patch.object(route, "get_valid_gateway_values", return_value={slug, "all"}),
        patch.object(route, "verify_provider_key", side_effect=verify),
        patch.object(route, "upsert_provider_key", return_value={"provider_slug": slug}) as up,
    ):
        try:
            result = asyncio.run(route.add_provider_key(body, user_id=1))
        except HTTPException as e:
            return e.status_code, up
    return result, up


def test_register_key_refused_for_a_provider_that_cannot_use_it():
    status, up = _register("cerebras", True)
    assert status == 400
    up.assert_not_called()


def test_register_key_refused_when_the_provider_rejects_it():
    status, up = _register("anthropic", False)
    assert status == 400
    up.assert_not_called()


def test_register_key_refused_when_it_cannot_be_checked():
    status, up = _register("anthropic", None)
    assert status == 503
    up.assert_not_called()


def test_register_key_stored_once_accepted():
    result, up = _register("anthropic", True)
    assert result["success"] is True
    up.assert_called_once()


@pytest.mark.parametrize("status,expected", [(200, True), (401, False), (403, False), (500, None)])
def test_verify_provider_key_maps_statuses(status, expected):
    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers):
            assert headers["x-api-key"] == "customer-key-placeholder"
            return SimpleNamespace(status_code=status)

    with patch("httpx.AsyncClient", _Client):
        assert asyncio.run(byok.verify_provider_key("anthropic", "customer-key-placeholder")) is expected


# --- 3. Price floor ----------------------------------------------------------


def _priced(model_id, db_price):
    from src.services.pricing import pricing as p

    p.clear_pricing_cache()
    with (
        patch("src.services.models._is_building_catalog", return_value=False),
        patch.object(p, "normalize_model_id_for_pricing", side_effect=lambda m: m),
        patch.object(p, "apply_model_alias", side_effect=lambda m: m),
        patch.object(p, "_get_pricing_from_database", return_value=db_price),
        patch.object(p, "_get_pricing_from_cache_fallback", return_value=None),
    ):
        try:
            return p.get_model_pricing(model_id)
        finally:
            p.clear_pricing_cache()


def _db(prompt, completion):
    return {"prompt": prompt, "completion": completion, "found": True, "source": "database"}


def test_claude_db_price_below_floor_falls_back_to_the_manual_list():
    with patch(SENTRY):
        pricing = _priced("anthropic/claude-opus-5-5", _db(1e-12, 1e-12))
    assert pricing["source"] == "manual_json"
    assert pricing["prompt"] == pytest.approx(4e-6)


def test_bare_claude_id_also_falls_back_to_the_manual_list():
    with patch(SENTRY):
        pricing = _priced("claude-opus-5-5", _db(0.0, 0.0))
    assert pricing["source"] == "manual_json"


def test_claude_price_below_floor_with_no_fallback_is_refused():
    with patch(SENTRY):
        with pytest.raises(ValueError):
            _priced("anthropic/claude-unknown-9", _db(1e-12, 1e-12))


def test_real_prices_pass_the_floor():
    assert _priced("anthropic/claude-haiku-5-5", _db(1e-7, 5e-7))["source"] == "database"
    assert _priced("openai/gpt-5-nano", _db(5e-8, 4e-7))["source"] == "database"
    # Not a high-value family: any price is used.
    assert _priced("some-vendor/tiny-model", _db(1e-12, 1e-12))["source"] == "database"


def test_calculate_cost_refuses_a_below_floor_price_for_a_high_value_model():
    from src.services.pricing import pricing as p

    with patch.object(p, "get_model_pricing", return_value=_db(1e-12, 1e-12)):
        with pytest.raises(ValueError):
            p.calculate_cost("anthropic/claude-opus-5-5", 1000, 1000)


# --- 4. Free set ---------------------------------------------------------------


def _load_free(rows):
    from src.services.cache import model_capabilities_cache as cache

    with (
        patch("src.db.model_capabilities_db.get_all_model_capability_flags", return_value=rows),
        patch("src.db.model_capabilities_db.get_all_quality_scores", return_value=[]),
    ):
        cache.load_model_capabilities_cache(force=True)
    cache._cache_loaded_at = time.monotonic()
    return cache


def _row(pmid, slug, name=None, free=True):
    return {
        "provider_model_id": pmid,
        "model_name": name,
        "is_free": free,
        "providers": {"slug": slug},
    }


def test_claude_ids_are_never_free():
    cache = _load_free(
        [
            _row("anthropic/claude-opus-5-5", "opencode"),
            _row("claude-haiku-5-5", "opencode"),
            _row("google/gemma-2-9b-it:free", "openrouter"),
        ]
    )
    assert cache.is_free_model("anthropic/claude-opus-5-5") is False
    assert cache.is_free_model("claude-haiku-5-5") is False
    assert cache.is_free_model("google/gemma-2-9b-it:free") is True


def test_display_name_does_not_make_a_model_free():
    cache = _load_free(
        [
            _row(None, "openrouter", name="openai/gpt-5"),
            _row("google/gemma-2-9b-it:free", "openrouter"),
        ]
    )
    assert cache.is_free_model("openai/gpt-5") is False


def test_free_is_scoped_to_the_provider():
    cache = _load_free([_row("unsloth/gemma-2-9b-it", "openrouter")])
    assert cache.is_free_model("unsloth/gemma-2-9b-it") is True
    assert cache.is_free_model("unsloth/gemma-2-9b-it", provider="openrouter") is True
    assert cache.is_free_model("unsloth/gemma-2-9b-it", provider="deepinfra") is False


# --- 5. Long-context tier --------------------------------------------------------


def _cost(model, prompt, completion, monkeypatch):
    from src.config.config import Config
    from src.services.pricing import pricing as p

    monkeypatch.setattr(Config, "PRICING_MARKUP", 1.0)
    with patch.object(p, "get_model_pricing", return_value=_db(1e-7, 5e-7)):
        return p.calculate_cost(model, prompt, completion)


def test_haiku_5_5_long_context_tier(monkeypatch):
    base = _cost("anthropic/claude-haiku-5-5", 100_000, 1000, monkeypatch)
    assert base == pytest.approx(100_000 * 1e-7 + 1000 * 5e-7)
    tiered = _cost("anthropic/claude-haiku-5-5", 100_001, 1000, monkeypatch)
    assert tiered == pytest.approx(100_001 * 5e-7 + 1000 * 2.5e-6)
    # Other models: no tier.
    other = _cost("anthropic/claude-sonnet-5-5", 200_000, 0, monkeypatch)
    assert other == pytest.approx(200_000 * 1e-7)


def test_haiku_5_5_long_context_tier_applies_to_cached_input(monkeypatch):
    from src.config.config import Config
    from src.services.pricing import pricing as p
    from src.services.pricing.cache_pricing import calculate_cost_with_cache

    monkeypatch.setattr(Config, "PRICING_MARKUP", 1.0)
    with patch.object(p, "get_model_pricing", return_value=_db(1e-7, 5e-7)):
        out = calculate_cost_with_cache(
            "anthropic/claude-haiku-5-5",
            150_000,
            0,
            cache_read_tokens=100_000,
            provider="anthropic",
        )
    assert out["total_cost"] == pytest.approx(50_000 * 5e-7 + 100_000 * 5e-7 * 0.1)


# --- 6. Daily limit after delivery ---------------------------------------------


def _deduct_over_daily_limit(**kwargs):
    from src.db.users import deduct_credits
    from src.services.daily_usage_limiter import DailyUsageLimitExceeded

    client = _client(5.0, [OK])
    with (
        patch("src.db.users.get_supabase_client", return_value=client),
        patch("src.db.plans.is_admin_tier_user", return_value=False),
        patch(
            "src.services.daily_usage_limiter.enforce_daily_usage_limit",
            side_effect=DailyUsageLimitExceeded("over"),
        ),
        patch("src.db.users.invalidate_user_cache"),
        patch("src.db.credit_transactions.get_supabase_client", return_value=client, create=True),
    ):
        deduct_credits("key", 0.5, "Chat completion - m", {"request_id": REF}, REF, **kwargs)
    return client


def test_delivered_request_over_the_daily_limit_is_charged():
    client = _deduct_over_daily_limit(allow_debt=True)
    assert [n for n, _ in client.calls] == ["atomic_deduct_credits"]


def test_undelivered_charge_over_the_daily_limit_is_refused():
    with pytest.raises(RuntimeError, match="over"):
        _deduct_over_daily_limit()
