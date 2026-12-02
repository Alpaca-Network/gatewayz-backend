"""The retired top-level ``admin`` scope entry is never stored and grants nothing.

Older keys were created with ``{"read": ["*"], "write": ["*"], "admin": ["*"]}``.
Admin routes need an elevated account plus a sign-in credential or the explicit
``admin_api`` scope (src/services/key_scopes.py); the old ``admin`` entry is
not read. These tests pin that, and that no key-writing path stores it again.
The stored rows are cleaned by 20261202131500_remove_retired_admin_scope.sql
(tests/sql/test_remove_retired_admin_scope_sql.py).
"""

from __future__ import annotations

import inspect

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src import backfill_legacy_keys, db_security
from src.db import api_key_lookup, api_keys
from src.routes import audit
from src.security import deps
from src.services import key_scopes
from tests.security.test_api_key_hash_lookup import _Client

OLD_DEFAULT = {"read": ["*"], "write": ["*"], "admin": ["*"]}
# Built at runtime; not a real key.
CALLER_KEY = "gw_live_" + "t" * 39 + "0001"


@pytest.fixture
def client(monkeypatch):
    fake = _Client()
    monkeypatch.setattr(api_keys, "get_supabase_client", lambda: fake)
    monkeypatch.setattr(api_keys, "check_key_name_uniqueness", lambda *a, **k: True)
    monkeypatch.setattr(api_keys, "check_plan_entitlements", lambda *_: {})
    monkeypatch.setattr(api_key_lookup, "encrypt_api_key", lambda k: ("ciphertext", 1))
    return fake


def _stored_scopes(fake, op="insert"):
    return next(
        q.payload["scope_permissions"]
        for q in fake.calls
        if q.table == "api_keys_new" and q.op == op
    )


class TestWithoutRetiredScopes:
    def test_drops_only_the_retired_entry(self):
        cleaned = key_scopes.without_retired_scopes(dict(OLD_DEFAULT))
        assert cleaned == {"read": ["*"], "write": ["*"]}

    def test_admin_api_scope_is_kept(self):
        scopes = {"inference": ["*"], "admin_api": ["*"], "key_management": ["*"]}
        assert key_scopes.without_retired_scopes(scopes) == scopes
        both = {"admin": ["*"], "admin_api": ["*"]}
        assert key_scopes.without_retired_scopes(both) == {"admin_api": ["*"]}

    def test_does_not_mutate_its_argument(self):
        scopes = dict(OLD_DEFAULT)
        key_scopes.without_retired_scopes(scopes)
        assert scopes == OLD_DEFAULT

    @pytest.mark.parametrize("value", [None, {}, ["chat", "models", "images"], ["admin"], "admin"])
    def test_other_shapes_pass_through(self, value):
        assert key_scopes.without_retired_scopes(value) == value

    def test_new_key_default_has_no_admin_entry(self):
        assert key_scopes.inference_only_scopes() == {"inference": ["*"]}

    def test_retired_name_is_not_the_admin_scope(self):
        assert key_scopes.RETIRED_ADMIN_SCOPE != key_scopes.SCOPE_ADMIN
        assert key_scopes.RETIRED_ADMIN_SCOPE not in key_scopes.PRIVILEGED_SCOPES


class TestKeyWritesNeverStoreTheRetiredEntry:
    def test_new_key_with_default_scopes(self, client):
        api_keys.create_api_key(user_id=5, key_name="k")
        assert _stored_scopes(client) == {"inference": ["*"]}

    def test_new_primary_key_with_default_scopes(self, client):
        api_keys.create_api_key(user_id=5, key_name="Primary Key", is_primary=True)
        assert "admin" not in _stored_scopes(client)

    def test_new_key_with_old_default_passed_explicitly(self, client):
        api_keys.create_api_key(user_id=5, key_name="k", scope_permissions=dict(OLD_DEFAULT))
        assert _stored_scopes(client) == {"read": ["*"], "write": ["*"]}
        audit = next(q.payload for q in client.calls if q.table == "api_key_audit_logs")
        assert "admin" not in audit["details"]["scope_permissions"]

    def test_new_key_keeps_the_admin_api_scope(self, client):
        scopes = {"inference": ["*"], "admin_api": ["*"]}
        api_keys.create_api_key(user_id=5, key_name="k", scope_permissions=dict(scopes))
        assert _stored_scopes(client) == scopes

    def test_update_drops_the_retired_entry(self, client, monkeypatch):
        monkeypatch.setattr(api_keys, "find_key_row", lambda *a, **k: {"id": 7, "user_id": 5})
        client.rows[("api_keys_new", "id")] = [{"id": 7}]
        scopes = {"admin": ["*"], "key_management": ["*"], "admin_api": ["*"]}
        assert api_keys.update_api_key(CALLER_KEY, 5, {"scope_permissions": scopes}) is True
        assert _stored_scopes(client, op="update") == {
            "key_management": ["*"],
            "admin_api": ["*"],
        }

    def test_secure_key_creation_drops_the_retired_entry(self, monkeypatch):
        fake = _Client()
        monkeypatch.setattr(db_security, "get_supabase_client", lambda: fake)
        monkeypatch.setattr(api_key_lookup, "encrypt_api_key", lambda k: ("ciphertext", 1))
        monkeypatch.setattr(
            "src.db.api_keys.check_key_name_uniqueness", lambda *a, **k: True, raising=True
        )
        db_security.create_secure_api_key(
            user_id=5, key_name="k", scope_permissions=dict(OLD_DEFAULT)
        )
        assert _stored_scopes(fake) == {"read": ["*"], "write": ["*"]}

    def test_backfill_default_has_no_admin_entry(self):
        assert "admin" not in backfill_legacy_keys.DEFAULT_SCOPE_PERMISSIONS


# --------------------------------------------------------------------------
# Admin routes, through a real FastAPI dependency chain
# --------------------------------------------------------------------------


def _account(**overrides):
    user = {
        "id": 5,
        "api_key": CALLER_KEY,
        "is_primary": False,
        "scope_permissions": {"inference": ["*"]},
        "role": "admin",
        "is_admin": True,
    }
    user.update(overrides)
    return user


def _get_admin_route(user):
    app = FastAPI()

    @app.get("/admin/ping")
    async def ping(admin: dict = Depends(deps.require_admin)):
        return {"ok": True, "id": admin["id"]}

    app.dependency_overrides[deps.get_current_user] = lambda: user
    return TestClient(app).get("/admin/ping")


class TestAdminRoute:
    @pytest.mark.parametrize(
        "scopes",
        [
            {"inference": ["*"]},
            {"read": ["*"], "write": ["*"]},
            OLD_DEFAULT,
            {"admin": ["*"]},
            {"admin": True},
            {},
            None,
            ["admin", "admin_api"],
        ],
    )
    def test_ordinary_key_of_an_admin_account_gets_403(self, scopes):
        response = _get_admin_route(_account(scope_permissions=scopes))
        assert response.status_code == 403
        assert response.json()["detail"]["error"]["code"] == deps.ADMIN_CREDENTIAL_REQUIRED

    @pytest.mark.parametrize(
        "scopes",
        [
            {"admin_api": ["*"]},
            {"inference": ["*"], "admin_api": ["*"]},
        ],
    )
    def test_admin_api_scoped_key_of_an_admin_account_works(self, scopes):
        response = _get_admin_route(_account(scope_permissions=scopes))
        assert response.status_code == 200
        assert response.json() == {"ok": True, "id": 5}

    def test_admin_api_scope_survives_the_cleanup_helper(self):
        stored = key_scopes.without_retired_scopes({"admin": ["*"], "admin_api": ["*"]})
        assert _get_admin_route(_account(scope_permissions=stored)).status_code == 200

    def test_admin_api_scope_on_a_non_admin_account_gets_403(self):
        user = _account(role="user", is_admin=False, scope_permissions={"admin_api": ["*"]})
        assert _get_admin_route(user).status_code == 403

    def test_sign_in_credential_of_an_admin_account_still_works(self):
        assert _get_admin_route(_account(is_primary=True)).status_code == 200


class TestGenericPermissionReaders:
    """The two generic ``{permission: [resources]}`` readers have no caller that
    asks for "admin"; this pins the only route that uses one."""

    def test_only_caller_asks_for_read_on_api_keys(self):
        source = inspect.getsource(audit)
        assert 'validate_api_key_permissions(api_key, "read", "api_keys")' in source
        assert source.count("validate_api_key_permissions(") == 1
