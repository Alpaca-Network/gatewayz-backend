"""Sign-up guard wired into the sign-up routes (POST /auth, POST /auth/wallet/verify).

The account is always created and gets its API key; only the free sign-up
grant depends on the decision, and the response shape does not change.
"""

from __future__ import annotations

import secrets
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient

import src.db.signup_guard as db
from src.config import usage_limits
from src.main import app
from src.schemas.auth import PrivyAuthResponse
from src.security.siwe import build_siwe_message
from src.services import privy_migration, signup_guard
from src.services.auth_rate_limiting import AuthRateLimitResult

client = TestClient(app)

APP_ID = "test-app-id"
DID = "did:privy:signupguard01"
PERSON = "new.person@example-company.test"
ALLOWED = AuthRateLimitResult(allowed=True, remaining=9, retry_after=None)
# Built at runtime: never a real key.
NEW_KEY = "gw_test_" + secrets.token_urlsafe(24)


class FakeRedis:
    def __init__(self):
        self.sets: dict[str, set[str]] = {}

    def scard(self, key):
        return len(self.sets.get(key, ()))

    def sadd(self, key, member):
        self.sets.setdefault(key, set()).add(member)
        return 1

    def expire(self, key, ttl):
        pass

    def set(self, key, value, nx=False, ex=None):
        return True


@pytest.fixture
def token(monkeypatch):
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    monkeypatch.setattr("src.security.privy_token.Config.PRIVY_APP_ID", APP_ID)
    monkeypatch.setattr("src.security.privy_token.Config.PRIVY_VERIFICATION_KEY", public_pem)
    monkeypatch.setattr("src.security.privy_token.Config.PRIVY_TOKEN_VERIFICATION", "enforce")
    now = datetime.now(UTC)
    claims = {
        "sub": DID,
        "sid": "session-1",
        "aud": APP_ID,
        "iss": "privy.io",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
    }
    return jwt.encode(claims, private_key, algorithm="ES256")


@pytest.fixture
def guard(monkeypatch):
    """Fake Redis, a Privy answer to set per test, and the recorded decisions."""
    signup_guard.reset_caches()

    class Box:
        privy_user: dict | None = None
        rows: list[dict] = []

    Box.rows = []

    async def fetch(_did):
        return Box.privy_user

    monkeypatch.setattr(privy_migration, "_fetch_privy_user", fetch)
    fake_redis = FakeRedis()
    monkeypatch.setattr(signup_guard, "_redis", lambda: fake_redis)
    monkeypatch.setattr(db, "list_blocked_domains", lambda: [])
    monkeypatch.setattr(db, "insert_decision", Box.rows.append)
    monkeypatch.setattr(signup_guard, "maybe_alert", lambda: False)
    yield Box
    signup_guard.reset_caches()


def _body(token, *, linked_accounts=None, email=None):
    body = {
        "user": {
            "id": DID,
            "created_at": 1700000000,
            "linked_accounts": linked_accounts or [],
            "mfa_methods": [],
            "has_accepted_terms": True,
            "is_guest": False,
        },
        "token": token,
    }
    if email:
        body["email"] = email
    return body


def _sign_up(body):
    """POST /auth for a DID no account has yet. Returns (response, create_enhanced_user mock)."""

    def create(**kwargs):
        return {
            "user_id": 9001,
            "username": kwargs["username"],
            "email": kwargs["email"],
            "credits": kwargs["credits"],
            "primary_api_key": NEW_KEY,
            "subscription_status": kwargs["subscription_status"],
            "tier": "basic",
        }

    with ExitStack() as stack:
        enter = stack.enter_context
        enter(patch("src.routes.auth.check_auth_rate_limit", return_value=ALLOWED))
        enter(patch("src.routes.auth.get_cached_user_by_privy_id", return_value=None))
        enter(patch("src.routes.auth.users_module.get_user_by_privy_id", return_value=None))
        enter(patch("src.routes.auth.users_module.get_user_by_email", return_value=None))
        enter(patch("src.routes.auth.supabase_config.get_supabase_client"))
        enter(patch("src.routes.auth._generate_unique_username", side_effect=lambda _c, u: u))
        enter(patch("src.routes.auth._send_new_user_welcome_email_background"))
        enter(patch("src.routes.auth._log_registration_activity_background"))
        enter(patch("src.routes.auth.count_wallets", return_value=0))
        enter(patch("src.routes.auth.get_wallet", return_value=None))
        enter(patch("src.routes.auth.link_wallet", return_value=None))
        create_user = enter(
            patch("src.routes.auth.users_module.create_enhanced_user", side_effect=create)
        )
        response = client.post("/auth", json=body)
    return response, create_user


def _real_person():
    return {"id": DID, "linked_accounts": [{"type": "email", "address": PERSON}]}


def _wallet_only():
    return {
        "id": DID,
        "linked_accounts": [{"type": "wallet", "address": "0x" + "c3" * 20}],
    }


def test_eligible_sign_up_gets_exactly_the_existing_grant(token, guard):
    guard.privy_user = _real_person()
    accounts = [{"type": "email", "address": PERSON}]
    response, create_user = _sign_up(_body(token, linked_accounts=accounts))

    assert response.status_code == 200
    kwargs = create_user.call_args.kwargs
    # Unchanged for real users: the standard grant and status.
    assert kwargs["credits"] == usage_limits.TRIAL_CREDITS_AMOUNT == 0.0
    assert kwargs["subscription_status"] == "inactive"
    body = response.json()
    assert body["success"] is True and body["is_new_user"] is True
    assert body["api_key"] == NEW_KEY and body["message"] == "Account created successfully"
    (row,) = guard.rows
    assert row["user_id"] == 9001 and row["decision"] == "eligible"
    assert row["email_domain"] == "example-company.test"


def test_gated_sign_up_is_created_can_authenticate_and_has_no_grant(token, guard, monkeypatch):
    monkeypatch.setattr(usage_limits, "TRIAL_CREDITS_AMOUNT", 5.0)
    guard.privy_user = _wallet_only()
    response, create_user = _sign_up(_body(token))

    assert response.status_code == 200
    kwargs = create_user.call_args.kwargs
    assert kwargs["credits"] == 0.0 and kwargs["subscription_status"] == "inactive"
    assert kwargs["email"].endswith("@privy.placeholder")
    body = response.json()
    assert body["success"] is True and body["user_id"] == 9001
    assert body["api_key"] == NEW_KEY  # the account can call the API with its key
    assert body["credits"] == 0.0 and body["total_credits"] == 0.0
    assert body["message"] == signup_guard.GATED_MESSAGE
    # The response never says which rule applied.
    text = response.text
    for reason in signup_guard.GATED_REASONS:
        assert reason not in text
    (row,) = guard.rows
    assert row["decision"] == "gated" and row["reason"] == "no_verified_identity"
    assert row["details"]["trial_withheld"] is True


def test_eligible_sign_up_receives_the_standard_grant_when_one_is_configured(
    token, guard, monkeypatch
):
    monkeypatch.setattr(usage_limits, "TRIAL_CREDITS_AMOUNT", 5.0)
    guard.privy_user = _real_person()
    response, create_user = _sign_up(_body(token))
    assert create_user.call_args.kwargs["credits"] == 5.0
    assert response.json()["credits"] == 5.0
    assert response.json()["message"] == "Account created successfully"


def test_identity_in_the_request_body_alone_earns_no_grant(token, guard, monkeypatch):
    monkeypatch.setattr(usage_limits, "TRIAL_CREDITS_AMOUNT", 5.0)
    guard.privy_user = _wallet_only()
    forged = [{"type": "google_oauth", "email": PERSON, "subject": "1"}]
    response, create_user = _sign_up(_body(token, linked_accounts=forged, email=PERSON))
    assert response.status_code == 200
    assert create_user.call_args.kwargs["credits"] == 0.0


def test_response_shape_is_unchanged_for_the_frontend(token, guard):
    guard.privy_user = _real_person()
    eligible, _ = _sign_up(_body(token))
    guard.privy_user = _wallet_only()
    gated, _ = _sign_up(_body(token))
    fields = set(PrivyAuthResponse.model_fields)
    assert set(eligible.json()) == fields == set(gated.json())
    # With the standard grant at zero a gated response equals an eligible one.
    different = {k for k in fields if eligible.json()[k] != gated.json()[k]}
    assert different <= {"timestamp", "email", "display_name"}


def test_existing_account_sign_in_does_not_consult_the_guard(token, guard):
    existing = {
        "id": 77,
        "username": "returning",
        "email": PERSON,
        "privy_user_id": DID,
        "purchased_credits": 0,
        "subscription_allowance": 0,
        "subscription_status": "inactive",
        "tier": "basic",
    }
    handled = PrivyAuthResponse(success=True, message="Login successful", user_id=77)
    with (
        patch("src.routes.auth.check_auth_rate_limit", return_value=ALLOWED),
        patch("src.routes.auth.get_cached_user_by_privy_id", return_value=existing),
        patch("src.routes.auth._handle_existing_user", return_value=handled),
        patch.object(signup_guard, "evaluate_signup", new_callable=AsyncMock) as evaluate,
    ):
        response = client.post("/auth", json=_body(token))
    assert response.status_code == 200 and response.json()["user_id"] == 77
    evaluate.assert_not_called()
    assert guard.rows == []


def test_wallet_sign_up_is_created_with_a_key_and_no_grant(guard, monkeypatch):
    monkeypatch.setattr(usage_limits, "TRIAL_CREDITS_AMOUNT", 5.0)
    account = Account.create()
    message = build_siwe_message(
        address=account.address,
        nonce="deadbeef",
        chain_id=43113,
        statement="Sign in to Gatewayz.",
        issued_at=datetime(2026, 9, 3, 12, 0, 0, tzinfo=UTC),
    )
    signature = account.sign_message(encode_defunct(text=message)).signature.hex()
    signature = signature if signature.startswith("0x") else f"0x{signature}"
    nonce_store = MagicMock()
    nonce_store.getdel.return_value = message

    inserted = []
    fake_client = MagicMock()

    def insert(payload):
        inserted.append(payload)
        result = MagicMock()
        result.execute.return_value.data = [{"id": 99, **payload}]
        return result

    fake_client.table.return_value.insert.side_effect = insert
    with (
        patch("src.routes.wallet_auth.check_auth_rate_limit", new_callable=AsyncMock) as limit,
        patch("src.routes.wallet_auth.get_redis_client", return_value=nonce_store),
        patch("src.routes.wallet_auth.get_wallet", return_value=None),
        patch("src.routes.wallet_auth.supabase_config") as supabase_config,
        patch("src.routes.wallet_auth._generate_unique_username", return_value="wallet_abc123"),
        patch("src.routes.wallet_auth.resolve_key_environment", return_value=("test", True)),
        patch("src.routes.wallet_auth.create_api_key", return_value=(NEW_KEY, 1)),
        patch("src.routes.wallet_auth.link_wallet", return_value={"id": 1}),
    ):
        limit.return_value = AuthRateLimitResult(allowed=True, remaining=10)
        supabase_config.get_supabase_client.return_value = fake_client
        response = client.post(
            "/auth/wallet/verify",
            json={"wallet_address": account.address, "message": message, "signature": signature},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["is_new_user"] is True and body["api_key"] == NEW_KEY
    assert body["credits"] == 0.0 and body["purchased_credits"] == 0.0
    assert set(body) == set(PrivyAuthResponse.model_fields)
    assert inserted[0]["purchased_credits"] == 0.0
    (row,) = guard.rows
    assert row["user_id"] == 99 and row["decision"] == "gated"
    assert row["reason"] == "no_verified_identity" and row["auth_method"] == "wallet"
