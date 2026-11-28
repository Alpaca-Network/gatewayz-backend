"""Tests for src/routes/crypto_topup.py. The service and DB are mocked;
nothing calls a chain or the database."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import src.routes.crypto_topup as routes
from src.main import app
from src.security.deps import get_current_user
from src.services.billing import crypto_topup as svc

USER_ID = 41
TX = "0x" + "ab" * 32
TREASURY = "0x" + "11" * 20
client = TestClient(app)

_RATE_LIMITS = (routes.claim_user_rl, routes.claim_ip_rl, routes.config_rl, routes.claims_read_rl)


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setenv("CRYPTO_TOPUP_ENABLED", "true")
    monkeypatch.setenv("CRYPTO_TOPUP_RPC_URL_BASE", "https://rpc.example/fake-token-123")
    monkeypatch.setenv("CRYPTO_TREASURY_ADDRESS_BASE", TREASURY)
    monkeypatch.delenv("CRYPTO_TOPUP_RPC_URL_ETHEREUM", raising=False)
    app.dependency_overrides[get_current_user] = lambda: {"id": USER_ID}
    for dep in _RATE_LIMITS:
        app.dependency_overrides[dep] = lambda: None
    yield
    for dep in (get_current_user, *_RATE_LIMITS):
        app.dependency_overrides.pop(dep, None)


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("get", "/v1/credits/crypto/config", None),
        ("post", "/v1/credits/crypto/claim", {"chain": "base", "tx_hash": TX}),
        ("get", "/v1/credits/crypto/claims", None),
    ],
)
def test_everything_is_404_while_disabled(monkeypatch, method, path, body):
    monkeypatch.setenv("CRYPTO_TOPUP_ENABLED", "false")
    r = getattr(client, method)(path, **({"json": body} if body else {}))
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "crypto_topup_disabled"


def test_config_is_public_and_has_no_rpc_url():
    app.dependency_overrides.pop(get_current_user, None)  # no auth needed
    r = client.get("/v1/credits/crypto/config")
    assert r.status_code == 200
    assert "fake-token" not in r.text and "rpc.example" not in r.text
    chains = r.json()["data"]["chains"]
    assert [c["chain"] for c in chains] == ["base"]  # ethereum has no RPC URL here
    base_usdc = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    assert chains[0]["tokens"][0]["contract_address"] == base_usdc
    assert chains[0]["required_confirmations"] == 30


def test_claim_success_passes_only_chain_and_hash():
    outcome = svc.ClaimOutcome(200, {"status": "credited", "credited_usd": "5.000000"})
    with patch.object(svc, "claim", AsyncMock(return_value=outcome)) as claim:
        r = client.post(
            "/v1/credits/crypto/claim",
            json={"chain": "base", "tx_hash": TX, "amount": 1000, "from": "0x" + "ee" * 20},
        )
    assert r.status_code == 200
    assert r.json() == {"success": True, "data": {"status": "credited", "credited_usd": "5.000000"}}
    claim.assert_awaited_once_with(USER_ID, "base", TX)


def test_claim_pending_is_202_with_retry_after():
    outcome = svc.ClaimOutcome(
        202, {"status": "pending", "confirmations": 3, "required_confirmations": 30}, 54
    )
    with patch.object(svc, "claim", AsyncMock(return_value=outcome)):
        r = client.post("/v1/credits/crypto/claim", json={"chain": "base", "tx_hash": TX})
    assert r.status_code == 202
    assert r.headers["Retry-After"] == "54"
    assert r.json()["success"] is False and r.json()["data"]["status"] == "pending"


def test_claim_errors_use_the_api_error_format():
    error = svc.ClaimError(409, "tx_already_claimed", "taken", error_type="x")
    with patch.object(svc, "claim", AsyncMock(side_effect=error)):
        r = client.post("/v1/credits/crypto/claim", json={"chain": "base", "tx_hash": TX})
    assert r.status_code == 409
    assert r.json() == {"error": {"type": "x", "code": "tx_already_claimed", "message": "taken"}}


def test_claim_malformed_hash_end_to_end():
    r = client.post("/v1/credits/crypto/claim", json={"chain": "base", "tx_hash": "0x1234"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_tx_hash"


def test_claim_unknown_chain_end_to_end():
    r = client.post("/v1/credits/crypto/claim", json={"chain": "solana", "tx_hash": TX})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "unsupported_chain"


def test_claim_requires_auth():
    app.dependency_overrides.pop(get_current_user, None)
    r = client.post("/v1/credits/crypto/claim", json={"chain": "base", "tx_hash": TX})
    assert r.status_code in (401, 403)


def test_claims_history():
    rows = [
        {
            "chain": "base",
            "tx_hash": TX,
            "log_index": 0,
            "token_symbol": "USDC",
            "from_address": "0x" + "aa" * 20,
            "amount_raw": 5000000,
            "amount_usd": 5.0,
            "block_number": 10,
            "confirmations": 30,
            "status": "credited",
            "created_at": "2026-11-28T00:00:00+00:00",
            "credited_at": "2026-11-28T00:00:01+00:00",
        }
    ]
    with patch.object(routes.db, "list_claims_for_user", return_value=rows) as listing:
        r = client.get(f"/v1/credits/crypto/claims?tx_hash={TX.upper().replace('0X', '0x')}")
    assert r.status_code == 200
    claim = r.json()["data"]["claims"][0]
    assert claim["amount_usd"] == "5.000000" and claim["amount_raw"] == "5000000"
    listing.assert_called_once_with(USER_ID, limit=50, tx_hash=TX)


def test_claims_history_rejects_bad_hash():
    r = client.get("/v1/credits/crypto/claims?tx_hash=nothex")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_tx_hash"


def test_claims_history_db_error_is_503():
    error = routes.db.CryptoTopupDBError("list_failed")
    with patch.object(routes.db, "list_claims_for_user", side_effect=error):
        r = client.get("/v1/credits/crypto/claims")
    assert r.status_code == 503
    assert "list_failed" not in r.text


def test_routes_are_in_the_public_openapi_schema():
    paths = app.openapi()["paths"]
    for path in ("/v1/credits/crypto/config", "/v1/credits/crypto/claim"):
        assert path in paths
    assert paths["/v1/credits/crypto/claim"]["post"]["summary"]
