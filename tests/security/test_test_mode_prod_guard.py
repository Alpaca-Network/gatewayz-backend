"""The test-mode auth shortcut must never apply in production.

validate_api_key_security accepts any token in a test run so the suite can
skip real key lookups. A production process must ignore that shortcut even if
a test flag (TESTING=1 / APP_ENV=test) is set there by mistake.
"""

from unittest.mock import MagicMock, patch

import pytest

from src.config.config import Config


def test_bypass_allowed_in_test_run(monkeypatch):
    monkeypatch.setattr(Config, "IS_PRODUCTION", False)
    monkeypatch.setattr(Config, "IS_TESTING", True)
    assert Config.test_auth_bypass_allowed() is True


def test_bypass_allowed_from_testing_env(monkeypatch):
    monkeypatch.setattr(Config, "IS_PRODUCTION", False)
    monkeypatch.setattr(Config, "IS_TESTING", False)
    monkeypatch.setenv("TESTING", "1")
    assert Config.test_auth_bypass_allowed() is True


def test_bypass_off_without_test_flags(monkeypatch):
    monkeypatch.setattr(Config, "IS_PRODUCTION", False)
    monkeypatch.setattr(Config, "IS_TESTING", False)
    monkeypatch.delenv("TESTING", raising=False)
    assert Config.test_auth_bypass_allowed() is False


@pytest.mark.parametrize("is_testing,testing_env", [(True, "1"), (True, None), (False, "true")])
def test_bypass_never_in_production(monkeypatch, is_testing, testing_env):
    monkeypatch.setattr(Config, "IS_PRODUCTION", True)
    monkeypatch.setattr(Config, "IS_TESTING", is_testing)
    if testing_env is None:
        monkeypatch.delenv("TESTING", raising=False)
    else:
        monkeypatch.setenv("TESTING", testing_env)
    assert Config.test_auth_bypass_allowed() is False


def test_validate_api_key_does_real_lookup_in_production(monkeypatch):
    """With test flags on but APP_ENV=production, the key goes to the DB path."""
    from src.security import security as sec

    monkeypatch.setattr(sec.Config, "IS_PRODUCTION", True)
    monkeypatch.setattr(sec.Config, "IS_TESTING", True)
    monkeypatch.setenv("TESTING", "1")

    client = MagicMock()
    client.table.side_effect = RuntimeError("db down")
    with patch("src.config.supabase_config.get_supabase_client", return_value=client) as get_client:
        with pytest.raises(sec.ApiKeyLookupUnavailable):
            sec.validate_api_key_security("any-token-at-all")
    get_client.assert_called_once()


def test_validate_api_key_short_circuits_in_test_run(monkeypatch):
    from src.security import security as sec

    monkeypatch.setattr(sec.Config, "IS_PRODUCTION", False)
    monkeypatch.setattr(sec.Config, "IS_TESTING", True)
    with patch("src.config.supabase_config.get_supabase_client") as get_client:
        assert sec.validate_api_key_security("test-key") == "test-key"
    get_client.assert_not_called()
