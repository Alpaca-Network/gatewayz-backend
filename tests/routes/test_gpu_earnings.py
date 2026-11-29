"""Tests for src.routes.gpu_earnings (gatewayz-backend#2265, #2266)."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.main import app
from src.security.deps import get_user_id

client = TestClient(app)


@pytest.fixture(autouse=True)
def _as_user_42():
    # Set per test: other test modules clear app.dependency_overrides, so a
    # module-level override made these tests fail (401) depending on order.
    app.dependency_overrides[get_user_id] = lambda: 42
    yield
    app.dependency_overrides.pop(get_user_id, None)


@patch("src.routes.gpu_earnings.get_payout_tiers")
@patch("src.routes.gpu_earnings.get_provider_verified_volume_7d")
@patch("src.routes.gpu_earnings.list_settlements_for_provider")
@patch("src.routes.gpu_earnings.list_recent_work_for_provider")
@patch("src.routes.gpu_earnings.eth_paid_wei", new=lambda provider_id=None: 10**16)
@patch("src.routes.gpu_earnings.earnings_totals")
@patch("src.routes.gpu_earnings.get_provider_for_user")
def test_earnings_returns_totals_work_and_settlements(
    mock_get_provider, mock_totals, mock_work, mock_settlements, mock_volume, mock_tiers
):
    mock_get_provider.return_value = {"id": 5, "user_id": 42}
    mock_totals.return_value = {
        "accrued": 1_000_000,
        "settled": 2_000_000,
        "void": 300_000,
        "wayz_wei": {"accrued": 0, "settled": 2000, "void": 0},
    }
    mock_work.return_value = [
        {
            "billing_ref": "br-1",
            "model": "community/llama-3.1-8b-instruct",
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "verification": "verified",
            "created_at": "2026-09-01T00:00:00Z",
            "prompt_hash": "should-not-appear",
        }
    ]
    mock_settlements.return_value = [
        {
            "id": 1,
            "period_start": "2026-09-01T00:00:00Z",
            "period_end": "2026-09-02T00:00:00Z",
            "amount_wei": "2000",
            "status": "sent",
            "tx_hash": "0xabc123",
            "error": None,
            "created_at": "2026-09-02T00:00:00Z",
        },
        {
            "id": 2,
            "period_start": "2026-09-22T00:00:00Z",
            "period_end": "2026-09-23T00:00:00Z",
            "asset": "ETH",
            "chain": "base",
            "amount_usd_micros": 30_000_000,
            "amount_wei": str(10**16),
            "eth_usd_price": "3000.00000000",
            "status": "sent",
            "tx_hash": "0xdef456",
            "error": None,
            "created_at": "2026-09-23T00:00:00Z",
        },
    ]
    mock_volume.return_value = 150000
    mock_tiers.return_value = [
        {"min_tokens_7d": 0, "multiplier_bps": 500, "label": "bot"},
        {"min_tokens_7d": 100000, "multiplier_bps": 2500, "label": "small"},
        {"min_tokens_7d": 1000000, "multiplier_bps": 6000, "label": "medium"},
    ]

    response = client.get("/gpu/providers/me/earnings")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["totals"]["payout_asset"] == "ETH"
    assert data["totals"]["accrued_usd"] == "1"
    assert data["totals"]["settled_usd"] == "2"
    assert data["totals"]["void_usd_micros"] == 300_000
    assert data["totals"]["legacy_wayz_settled_wei"] == "2000"  # pre-switch WAYZ history
    assert data["totals"]["settled_wei"] == str(10**16)  # ETH actually paid (confirmed)
    assert data["work"][0]["billing_ref"] == "br-1"
    assert "prompt_hash" not in data["work"][0]
    # legacy WAYZ settlement (no asset column) -> Snowtrace
    assert data["settlements"][0]["asset"] == "WAYZ"
    assert data["settlements"][0]["tx_url"] == "https://testnet.snowtrace.io/tx/0xabc123"
    # ETH-on-Base settlement -> Basescan, with USD + price exposed
    eth = data["settlements"][1]
    assert eth["asset"] == "ETH"
    assert eth["chain"] == "base"
    assert eth["amount_usd"] == "30"
    assert eth["amount_wei"] == str(10**16)
    assert eth["eth_usd_price"] == "3000.00000000"
    assert eth["tx_url"] == "https://basescan.org/tx/0xdef456"
    assert data["tier"] == {
        "current_volume_7d": 150000,
        "multiplier_bps": 2500,
        "next_tier_min_tokens_7d": 1000000,
    }
    mock_get_provider.assert_called_once_with(42)
    mock_totals.assert_called_once_with(5)
    mock_work.assert_called_once_with(5, limit=50)
    mock_settlements.assert_called_once_with(5)
    mock_volume.assert_called_once_with(5)


@patch("src.routes.gpu_earnings.get_payout_tiers")
@patch("src.routes.gpu_earnings.get_provider_verified_volume_7d")
@patch("src.routes.gpu_earnings.list_settlements_for_provider")
@patch("src.routes.gpu_earnings.list_recent_work_for_provider")
@patch("src.routes.gpu_earnings.earnings_totals")
@patch("src.routes.gpu_earnings.get_provider_for_user")
def test_earnings_tier_next_threshold_is_null_at_the_top_tier(
    mock_get_provider, mock_totals, mock_work, mock_settlements, mock_volume, mock_tiers
):
    mock_get_provider.return_value = {"id": 5, "user_id": 42}
    mock_totals.return_value = {"accrued": 0, "settled": 0, "void": 0}
    mock_work.return_value = []
    mock_settlements.return_value = []
    mock_volume.return_value = 200_000_000
    mock_tiers.return_value = [
        {"min_tokens_7d": 0, "multiplier_bps": 500, "label": "bot"},
        {"min_tokens_7d": 100000000, "multiplier_bps": 15000, "label": "whale"},
    ]

    response = client.get("/gpu/providers/me/earnings")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["tier"] == {
        "current_volume_7d": 200_000_000,
        "multiplier_bps": 15000,
        "next_tier_min_tokens_7d": None,
    }


@patch("src.routes.gpu_earnings.get_provider_for_user")
def test_earnings_returns_404_when_caller_has_no_provider(mock_get_provider):
    mock_get_provider.return_value = None
    response = client.get("/gpu/providers/me/earnings")
    assert response.status_code == 404


@patch("src.routes.gpu_earnings.get_provider_emission_view")
@patch("src.routes.gpu_earnings.get_payout_tiers")
@patch("src.routes.gpu_earnings.get_provider_verified_volume_7d")
@patch("src.routes.gpu_earnings.list_settlements_for_provider")
@patch("src.routes.gpu_earnings.list_recent_work_for_provider")
@patch("src.routes.gpu_earnings.earnings_totals")
@patch("src.routes.gpu_earnings.get_provider_for_user")
def test_earnings_includes_emission_block_when_scored(
    mock_get_provider,
    mock_totals,
    mock_work,
    mock_settlements,
    mock_volume,
    mock_tiers,
    mock_emission,
):
    """Chutes-style WAYZ emission rewards (gatewayz-backend tokenomics):
    once a provider has been scored, GET /gpu/providers/me/earnings gains
    an `emission` block from get_provider_emission_view()."""
    mock_get_provider.return_value = {"id": 5, "user_id": 42}
    mock_totals.return_value = {"accrued": 0, "settled": 0, "void": 0}
    mock_work.return_value = []
    mock_settlements.return_value = []
    mock_volume.return_value = 0
    mock_tiers.return_value = []
    mock_emission.return_value = {
        "last_epoch": "2026-09-12",
        "score": {
            "compute": "0.5",
            "speed": "0.8",
            "availability": "1.0",
            "unique_models": "0.3",
            "raw": "0.6",
            "adjusted": "0.65",
            "share": "0.2",
        },
        "allocation_wayz": "820",
        "rank": 2,
        "providers_scored": 10,
    }

    response = client.get("/gpu/providers/me/earnings")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["emission"]["last_epoch"] == "2026-09-12"
    assert data["emission"]["rank"] == 2
    mock_emission.assert_called_once_with(5)


@patch("src.routes.gpu_earnings.get_provider_emission_view")
@patch("src.routes.gpu_earnings.get_payout_tiers")
@patch("src.routes.gpu_earnings.get_provider_verified_volume_7d")
@patch("src.routes.gpu_earnings.list_settlements_for_provider")
@patch("src.routes.gpu_earnings.list_recent_work_for_provider")
@patch("src.routes.gpu_earnings.earnings_totals")
@patch("src.routes.gpu_earnings.get_provider_for_user")
def test_earnings_omits_emission_block_when_never_scored(
    mock_get_provider,
    mock_totals,
    mock_work,
    mock_settlements,
    mock_volume,
    mock_tiers,
    mock_emission,
):
    mock_get_provider.return_value = {"id": 5, "user_id": 42}
    mock_totals.return_value = {"accrued": 0, "settled": 0, "void": 0}
    mock_work.return_value = []
    mock_settlements.return_value = []
    mock_volume.return_value = 0
    mock_tiers.return_value = []
    mock_emission.return_value = None

    response = client.get("/gpu/providers/me/earnings")

    assert response.status_code == 200
    assert "emission" not in response.json()["data"]


@patch("src.routes.gpu_earnings.get_payout_tiers")
@patch("src.routes.gpu_earnings.get_provider_verified_volume_7d")
@patch("src.routes.gpu_earnings.list_settlements_for_provider")
@patch("src.routes.gpu_earnings.list_recent_work_for_provider")
@patch("src.routes.gpu_earnings.earnings_totals")
@patch("src.routes.gpu_earnings.get_provider_for_user")
def test_earnings_settlement_without_tx_hash_has_no_tx_url(
    mock_get_provider, mock_totals, mock_work, mock_settlements, mock_volume, mock_tiers
):
    mock_get_provider.return_value = {"id": 5, "user_id": 42}
    mock_totals.return_value = {"accrued": 0, "settled": 0, "void": 0}
    mock_work.return_value = []
    mock_settlements.return_value = [
        {
            "id": 2,
            "period_start": "2026-09-01T00:00:00Z",
            "period_end": "2026-09-02T00:00:00Z",
            "amount_wei": "500",
            "status": "pending",
            "tx_hash": None,
            "error": None,
            "created_at": "2026-09-02T00:00:00Z",
        }
    ]
    mock_volume.return_value = 0
    mock_tiers.return_value = []

    response = client.get("/gpu/providers/me/earnings")

    assert response.status_code == 200
    assert response.json()["data"]["settlements"][0]["tx_url"] is None


def test_earnings_requires_auth():
    app.dependency_overrides.pop(get_user_id, None)
    try:
        response = client.get("/gpu/providers/me/earnings")
        assert response.status_code == 401
    finally:
        app.dependency_overrides[get_user_id] = lambda: 42


@patch("src.routes.gpu_earnings.get_payout_tiers")
@patch("src.routes.gpu_earnings.get_provider_verified_volume_7d")
@patch("src.routes.gpu_earnings.list_settlements_for_provider")
@patch("src.routes.gpu_earnings.list_recent_work_for_provider")
@patch("src.routes.gpu_earnings.earnings_totals")
@patch("src.routes.gpu_earnings.get_provider_for_user")
def test_earnings_scopes_strictly_to_the_caller_via_user_id(
    mock_get_provider, mock_totals, mock_work, mock_settlements, mock_volume, mock_tiers
):
    """Regression-style guard: the route must always resolve the provider
    via get_provider_for_user(caller's user_id) -- never accept a
    provider_id from the request -- so there's no IDOR path to another
    user's earnings/settlements."""
    mock_get_provider.return_value = {"id": 999, "user_id": 42}
    mock_totals.return_value = {"accrued": 0, "settled": 0, "void": 0}
    mock_work.return_value = []
    mock_settlements.return_value = []
    mock_volume.return_value = 0
    mock_tiers.return_value = []

    response = client.get("/gpu/providers/me/earnings?provider_id=1")

    assert response.status_code == 200
    mock_get_provider.assert_called_once_with(42)
    mock_totals.assert_called_once_with(999)
    mock_volume.assert_called_once_with(999)
