"""src.db.payments.record_crypto_payment: one completed payments row per
stablecoin claim (Supabase client mocked)."""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from src.db import payments


def _client(existing=None, insert_data=None, insert_error=None):
    client = MagicMock()
    table = client.table.return_value
    select_chain = table.select.return_value.eq.return_value.eq.return_value.limit.return_value
    select_chain.execute.side_effect = [
        MagicMock(data=e) for e in (existing if existing is not None else [[]])
    ]
    if insert_error:
        table.insert.return_value.execute.side_effect = insert_error
    else:
        table.insert.return_value.execute.return_value = MagicMock(data=insert_data)
    return client


def _record(client, amount="1.234567"):
    with patch.object(payments, "get_supabase_client", return_value=client):
        return payments.record_crypto_payment(
            user_id=41,
            credit_request_id="req-1",
            amount_usd=Decimal(amount),
            metadata={"chain": "base", "tx_hash": "0xabc"},
        )


def test_inserts_completed_crypto_row_rounded_to_cents():
    client = _client(insert_data=[{"id": 7}])
    assert _record(client) == {"id": 7}
    row = client.table.return_value.insert.call_args.args[0]
    assert row["payment_method"] == "crypto"
    assert row["status"] == "completed"
    assert row["amount_usd"] == 1.23
    assert row["amount_cents"] == 123
    assert row["completed_at"]
    assert row["metadata"]["credit_request_id"] == "req-1"
    assert row["metadata"]["amount_usd_exact"] == "1.234567"
    assert row["metadata"]["tx_hash"] == "0xabc"


def test_existing_row_is_returned_without_insert():
    client = _client(existing=[[{"id": 3}]])
    assert _record(client) == {"id": 3}
    client.table.return_value.insert.assert_not_called()


def test_concurrent_duplicate_returns_the_winning_row():
    client = _client(
        existing=[[], [{"id": 9}]],
        insert_error=Exception("duplicate key value violates unique constraint (23505)"),
    )
    assert _record(client) == {"id": 9}


def test_other_insert_errors_raise():
    client = _client(insert_error=RuntimeError("connection reset"))
    with pytest.raises(RuntimeError):
        _record(client)
