"""Admin user search by API key now that no plaintext key is stored.

Keys have only key_hash, encrypted_key and last4. A 4-character query matches
``last4``; a full key matches ``key_hash``. Anything else matches no user: the
old ``ilike("api_keys_new.api_key", ...)`` fallback is gone (the column is
always NULL).
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.main import app
from src.routes.admin import _api_key_search_filter
from src.security.deps import require_admin
from src.utils.crypto import sha256_key_hash

client = TestClient(app)

ADMIN = {"id": 1, "email": "admin@example.com", "role": "admin"}
FULL_KEY = "gw_live_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0-_x"
SALT = "test-salt-0123456789abcdef"


@pytest.fixture(autouse=True)
def _salt(monkeypatch):
    monkeypatch.setenv("KEY_HASH_SALT", SALT)


@pytest.fixture(autouse=True)
def _isolate_dependency_overrides():
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[require_admin] = lambda: ADMIN
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


class TestSearchFilter:
    def test_four_characters_match_last4(self):
        assert _api_key_search_filter("a1B2") == ("last4", "a1B2")

    def test_full_key_matches_hash(self):
        assert _api_key_search_filter(FULL_KEY) == ("key_hash", sha256_key_hash(FULL_KEY))

    def test_full_key_is_trimmed(self):
        assert _api_key_search_filter(f"  {FULL_KEY}\n") == _api_key_search_filter(FULL_KEY)

    @pytest.mark.parametrize("query", ["gw_live", "abc", "abcde", "gw_live_short"])
    def test_other_queries_match_nothing(self, query):
        assert _api_key_search_filter(query) is None

    @pytest.mark.parametrize("query", ["ab,c", "a.b)", "ab c", "a*b%", ""])
    def test_unsafe_characters_match_nothing(self, query):
        assert _api_key_search_filter(query) is None

    def test_missing_salt_matches_nothing(self, monkeypatch):
        monkeypatch.delenv("KEY_HASH_SALT", raising=False)
        assert _api_key_search_filter(FULL_KEY) is None


class _FakeQuery:
    def __init__(self, rec):
        self._rec = rec

    def select(self, *args, **kwargs):
        return self

    def ilike(self, column, pattern):
        self._rec["ilike"].append((column, pattern))
        return self

    def or_(self, filters, reference_table=None):
        self._rec["or"].append((filters, reference_table))
        return self

    def eq(self, column, value):
        self._rec["eq"].append((column, value))
        return self

    def _noop(self, *args, **kwargs):
        return self

    order = range = limit = _noop

    def execute(self):
        return MagicMock(data=[{"id": 7, "email": "a@example.com", "api_keys_new": []}], count=1)


class _FakeClient:
    def __init__(self, rec):
        self._rec = rec

    def table(self, name):
        return _FakeQuery(self._rec)


def _get(path):
    rec = {"ilike": [], "or": [], "eq": []}
    with patch("src.db.client.get_db", return_value=_FakeClient(rec)):
        response = client.get(path)
    return response, rec


@pytest.mark.parametrize("path", ["/admin/users", "/admin/users/stats"])
class TestRoutes:
    def test_last4_search_filters_last4(self, path):
        response, rec = _get(f"{path}?api_key=a1B2")

        assert response.status_code == 200
        assert ("api_keys_new.last4", "a1B2") in rec["eq"]
        assert not rec["or"]
        assert not [c for c, _ in rec["ilike"] if c.startswith("api_keys_new")]

    def test_full_key_search_uses_hash(self, path):
        response, rec = _get(f"{path}?api_key={FULL_KEY}")

        assert response.status_code == 200
        assert ("api_keys_new.key_hash", sha256_key_hash(FULL_KEY)) in rec["eq"]
        assert FULL_KEY not in [v for _, v in rec["eq"]]
        assert not rec["or"]

    def test_partial_search_matches_no_user(self, path):
        response, rec = _get(f"{path}?api_key=gw_live")

        assert response.status_code == 200
        assert ("api_keys_new.id", -1) in rec["eq"]
        assert not rec["or"]
        assert not [c for c, _ in rec["ilike"] if c.startswith("api_keys_new")]
