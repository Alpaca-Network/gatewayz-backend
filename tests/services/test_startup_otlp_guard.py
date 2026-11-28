"""Threat model L8: a stray OTEL_EXPORTER_OTLP_ENDPOINT must never silently
enable trace export — no exporter is configured anywhere in this codebase, and
spans are not vetted for identity leakage. The startup guard logs a single
WARNING per process and configures nothing."""

import logging

import pytest

from src.services import startup
from src.services.startup import _check_otlp_exporter_guard


@pytest.fixture(autouse=True)
def _clean_otlp_env(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.setattr(startup, "_otlp_guard_warned", False)


def _guard_records(caplog):
    return [
        r
        for r in caplog.records
        if "otlp_exporter_env_present_but_export_disabled" in r.getMessage()
    ]


def test_nothing_logged_when_otlp_env_unset(caplog):
    with caplog.at_level(logging.DEBUG, logger="src.services.startup"):
        _check_otlp_exporter_guard()
    assert _guard_records(caplog) == []


def test_single_warning_when_otlp_endpoint_set(monkeypatch, caplog):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.example:4318")
    with caplog.at_level(logging.DEBUG, logger="src.services.startup"):
        _check_otlp_exporter_guard()

    records = _guard_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in records[0].getMessage()


def test_traces_endpoint_warns_not_errors(monkeypatch, caplog):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://collector.example:4318")
    with caplog.at_level(logging.DEBUG, logger="src.services.startup"):
        _check_otlp_exporter_guard()

    records = _guard_records(caplog)
    assert [r.levelno for r in records] == [logging.WARNING]
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


def test_logged_once_per_process(monkeypatch, caplog):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://collector.example:4318")
    with caplog.at_level(logging.DEBUG, logger="src.services.startup"):
        _check_otlp_exporter_guard()
        _check_otlp_exporter_guard()
        _check_otlp_exporter_guard()
    assert len(_guard_records(caplog)) == 1


def test_guard_configures_no_exporter(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.example:4318")
    import sys

    before = {m for m in sys.modules if m.startswith("opentelemetry.exporter")}
    _check_otlp_exporter_guard()
    after = {m for m in sys.modules if m.startswith("opentelemetry.exporter")}
    assert after == before
