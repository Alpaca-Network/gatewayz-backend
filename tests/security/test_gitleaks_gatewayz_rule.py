"""The repo's gitleaks config must keep a rule for Gatewayz API keys.

Neither GitHub secret scanning nor gitleaks' default rules know the gw_live_ /
gw_test_ format, and leaked owner keys once sat unflagged in public history.
"""

from __future__ import annotations

import re
import secrets
import tomllib
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[2] / ".gitleaks.toml"


def _rule():
    data = tomllib.loads(CONFIG.read_text())
    assert data.get("extend", {}).get("useDefault") is True
    rules = [r for r in data.get("rules", []) if r.get("id") == "gatewayz-api-key"]
    assert len(rules) == 1
    return rules[0]


def test_rule_matches_a_realistic_key():
    rule = _rule()
    fake = "gw_live_" + secrets.token_urlsafe(30)  # built at runtime, never committed
    assert re.search(rule["regex"], f'API_KEY = "{fake}"')
    assert re.search(rule["regex"], "gw_test_" + secrets.token_urlsafe(24))


def test_rule_ignores_short_placeholders():
    rule = _rule()
    assert not re.search(rule["regex"], 'key = "gw_live_..."')
    assert not re.search(rule["regex"], 'key = "gw_live_your_key"')
