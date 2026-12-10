"""Which key the live model sweep tests with."""

import pytest
from fastapi import HTTPException

from src.routes.live_model_test import _sweep_api_key


def test_signed_in_admin_uses_own_key(monkeypatch):
    monkeypatch.setenv("LIVE_TEST_API_KEY", "sweep-key-placeholder")
    assert _sweep_api_key({"role": "admin", "api_key": "own-key-placeholder"}) == (
        "own-key-placeholder"
    )


def test_signed_in_admin_without_key_is_rejected():
    with pytest.raises(HTTPException) as exc:
        _sweep_api_key({"role": "admin"})
    assert exc.value.status_code == 400


def test_env_key_caller_uses_configured_sweep_key(monkeypatch):
    monkeypatch.setenv("LIVE_TEST_API_KEY", "  sweep-key-placeholder  ")
    assert _sweep_api_key({"role": "admin", "auth": "env_key"}) == "sweep-key-placeholder"


def test_env_key_caller_without_sweep_key_is_refused(monkeypatch):
    monkeypatch.delenv("LIVE_TEST_API_KEY", raising=False)
    with pytest.raises(HTTPException) as exc:
        _sweep_api_key({"role": "admin", "auth": "env_key"})
    assert exc.value.status_code == 503
