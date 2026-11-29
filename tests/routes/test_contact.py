"""POST /v1/contact: public lead form (src/routes/contact.py)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.main import app
from src.services.email import EmailResult

client = TestClient(app)

GOOD = {
    "firstName": "Ada",
    "lastName": "Lovelace",
    "email": "Ada@Example.com",
    "company": "",
    "subject": "Pricing <question>",
    "message": "Hello, I would like to know more about enterprise plans.",
    "pageUrl": "https://gatewayz.ai/contact",
    "userAgent": "pytest",
    "website": "",
}


class FakeQuery:
    def __init__(self, db, op=None, payload=None):
        self.db, self.op, self.payload, self.filters = db, op, payload, []

    def select(self, *_a, **_k):
        self.op = "count"
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def gte(self, *_a):
        return self

    def eq(self, col, val):
        self.filters.append((col, val))
        return self

    def limit(self, *_a):
        return self

    def execute(self):
        if self.op == "count":
            key = self.filters[0][0] if self.filters else "all"
            return SimpleNamespace(count=self.db.counts.get(key, 0), data=[])
        if self.op == "insert":
            self.db.inserted.append(self.payload)
            return SimpleNamespace(data=[{"id": "sub-1"}])
        self.db.updated.append(self.payload)
        return SimpleNamespace(data=[])


class FakeDB:
    def __init__(self, counts=None):
        self.counts, self.inserted, self.updated = counts or {}, [], []

    def table(self, name):
        assert name == "contact_submissions"
        return FakeQuery(self)


def _post(body, db, email_result=EmailResult(sent=True, id="e1")):
    with (
        patch("src.routes.contact.get_supabase_client", return_value=db),
        patch("src.routes.contact.send_email", return_value=email_result) as send,
    ):
        return client.post("/v1/contact", json=body), send


def test_saves_and_emails_inbox_with_reply_to():
    db = FakeDB()
    r, send = _post(GOOD, db)
    assert r.status_code == 200
    assert r.json() == {"success": True, "saved": True, "email_sent": True}
    assert db.inserted[0]["email"] == "ada@example.com"
    assert db.inserted[0]["source"] == "gatewayz.ai"
    kwargs = send.call_args.kwargs
    assert kwargs["to"] == "hello@gatewayz.ai"
    assert kwargs["reply_to"] == "Ada@Example.com"
    assert "&lt;question&gt;" in kwargs["html"]  # user input is escaped
    assert db.updated[0] == {"email_sent": True, "email_error": None}


def test_recipient_override(monkeypatch):
    monkeypatch.setenv("CONTACT_RECIPIENT_EMAIL", "leads@gatewayz.ai")
    _, send = _post(GOOD, FakeDB())
    assert send.call_args.kwargs["to"] == "leads@gatewayz.ai"


def test_saved_even_when_email_fails():
    db = FakeDB()
    r, _ = _post(GOOD, db, EmailResult(sent=False, error="not_configured"))
    assert r.status_code == 200
    assert r.json()["email_sent"] is False
    assert db.inserted and db.updated[0]["email_error"] == "not_configured"


def test_bot_trap_stores_nothing():
    db = FakeDB()
    r, send = _post({**GOOD, "website": "http://spam"}, db)
    assert r.status_code == 200
    assert not db.inserted
    send.assert_not_called()


def test_invalid_input_rejected():
    db = FakeDB()
    r, _ = _post({**GOOD, "email": "not-an-email"}, db)
    assert r.status_code == 422
    r, _ = _post({**GOOD, "message": "short"}, db)
    assert r.status_code == 422
    assert not db.inserted


def test_rate_limits():
    for counts in ({"all": 60}, {"email": 3}):
        db = FakeDB(counts)
        r, send = _post(GOOD, db)
        assert r.status_code == 429
        assert not db.inserted
        send.assert_not_called()
