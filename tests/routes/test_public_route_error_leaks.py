"""Public and user routes return a generic message on unexpected errors.

The exception text (which can carry hostnames, SQL or provider responses) is
logged server-side and never returned to the client.
"""

import asyncio
from unittest.mock import patch

import pytest
from fastapi import HTTPException

SECRET = "connection to db-internal.example:5432 failed: password authentication for svc_user"


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _assert_generic(exc_info, status, message):
    assert exc_info.value.status_code == status
    assert exc_info.value.detail == message
    assert SECRET not in str(exc_info.value.detail)


def test_ranking_models_error_is_generic():
    from src.routes import ranking

    with patch.object(ranking, "get_ranking_models_from_usage", side_effect=RuntimeError(SECRET)):
        with pytest.raises(HTTPException) as exc_info:
            _run(ranking.get_ranking_models(limit=10, offset=0))
    _assert_generic(exc_info, 500, "Failed to fetch models")


def test_ranking_apps_error_is_generic():
    from src.routes import ranking

    with patch.object(ranking, "get_all_latest_apps", side_effect=RuntimeError(SECRET)):
        with pytest.raises(HTTPException) as exc_info:
            _run(ranking.get_ranking_apps())
    _assert_generic(exc_info, 500, "Failed to fetch apps")


def test_catalog_gateways_error_is_generic():
    from src.routes import catalog

    with patch.object(catalog, "get_gateway_registry", side_effect=RuntimeError(SECRET)):
        with pytest.raises(HTTPException) as exc_info:
            _run(catalog.get_gateways())
    _assert_generic(exc_info, 500, "Failed to fetch gateways")


def test_chat_sessions_error_is_generic():
    from src.routes import chat_history

    with (
        patch.object(chat_history, "get_user", return_value={"id": 1}),
        patch.object(chat_history, "get_user_chat_sessions", side_effect=RuntimeError(SECRET)),
    ):
        with pytest.raises(HTTPException) as exc_info:
            _run(chat_history.get_sessions(api_key="k", limit=10, offset=0))
    _assert_generic(exc_info, 500, "Failed to get chat sessions")


def test_share_links_error_is_generic():
    from src.routes import share

    with patch.object(share, "get_user", side_effect=RuntimeError(SECRET)):
        with pytest.raises(HTTPException) as exc_info:
            _run(share.get_my_share_links(api_key="k", limit=10, offset=0))
    _assert_generic(exc_info, 500, "Failed to get share links")


def test_error_is_still_logged(caplog):
    from src.routes import ranking

    with patch.object(ranking, "get_ranking_models_from_usage", side_effect=RuntimeError(SECRET)):
        with pytest.raises(HTTPException):
            _run(ranking.get_ranking_models(limit=10, offset=0))
    assert SECRET in caplog.text
