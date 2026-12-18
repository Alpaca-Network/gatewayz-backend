"""Tests for the credit guards in scripts/terminal_conformance/run.py. No network."""

from __future__ import annotations

import io
import json
import sys
import urllib.error

import pytest

from scripts.terminal_conformance import run


def _report(*scenarios):
    return {"models": [{"model": "m", "agent_ready": False, "scenarios": list(scenarios)}]}


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_default_models_drop_the_two_costliest():
    assert "openai/gpt-5.5" not in run.DEFAULT_MODELS
    assert "grok-4" not in run.DEFAULT_MODELS
    assert len(run.DEFAULT_MODELS) == 8


def test_credit_failures_flags_402_and_message():
    report = _report(
        {"scenario": "tool_loop", "passed": False, "detail": "API Error: 402 Insufficient credits"},
        {"scenario": "large_file", "passed": False, "detail": "error code INSUFFICIENT_CREDITS"},
        {"scenario": "subagent", "passed": False, "detail": "wrong answer"},
        {"scenario": "parallel_tools", "passed": True, "detail": None},
    )
    assert run.credit_failures(report) == ["m/tool_loop", "m/large_file"]


def test_credit_failures_empty_for_ordinary_model_failures():
    report = _report({"scenario": "tool_loop", "passed": False, "detail": "timed out after 420s"})
    assert run.credit_failures(report) == []


def test_fetch_balance_reads_credits(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout):
        seen["url"] = req.full_url
        return _Resp(json.dumps({"credits": 1.25, "user_id": 10}).encode())

    monkeypatch.setattr(run.urllib.request, "urlopen", fake_urlopen)
    assert run.fetch_balance("k", "https://api.example.test/") == 1.25
    assert seen["url"] == "https://api.example.test/user/balance"


def test_fetch_balance_unknown_on_network_error(monkeypatch):
    def boom(req, timeout):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(run.urllib.request, "urlopen", boom)
    assert run.fetch_balance("k", "https://api.example.test") is None


def test_main_refuses_to_start_below_min_balance(monkeypatch, tmp_path):
    monkeypatch.setenv("GATEWAYZ_API_KEY", "test-key")
    monkeypatch.setattr(run.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(run, "fetch_balance", lambda key, base_url: 0.0)
    monkeypatch.setattr(run, "run_scenario", lambda *a, **k: pytest.fail("must not run scenarios"))
    monkeypatch.setattr(sys, "argv", ["run.py", "--out", str(tmp_path / "r.json")])
    assert run.main() == run.EXIT_NO_CREDITS


def test_main_fails_when_scenarios_hit_402(monkeypatch, tmp_path):
    monkeypatch.setenv("GATEWAYZ_API_KEY", "test-key")
    monkeypatch.setattr(run.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(run, "fetch_balance", lambda key, base_url: 5.0)
    monkeypatch.setattr(run, "_client_version", lambda: "test")
    monkeypatch.setattr(
        run,
        "run_scenario",
        lambda model, name, *a: {
            "scenario": name,
            "passed": False,
            "detail": "402 insufficient credits",
        },
    )
    out = tmp_path / "r.json"
    argv = ["run.py", "--models", "m", "--scenarios", "tool_loop", "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    assert run.main() == run.EXIT_NO_CREDITS
    assert out.exists()  # the report is still written for the job summary


def test_main_passes_on_ordinary_results(monkeypatch, tmp_path):
    monkeypatch.setenv("GATEWAYZ_API_KEY", "test-key")
    monkeypatch.setattr(run.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(run, "fetch_balance", lambda key, base_url: 5.0)
    monkeypatch.setattr(run, "_client_version", lambda: "test")
    monkeypatch.setattr(
        run, "run_scenario", lambda model, name, *a: {"scenario": name, "passed": True}
    )
    out = tmp_path / "r.json"
    argv = ["run.py", "--models", "m", "--scenarios", "tool_loop", "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    assert run.main() == 0
