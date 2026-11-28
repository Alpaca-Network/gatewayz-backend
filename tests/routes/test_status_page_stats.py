"""/v1/status/stats: honest and self-consistent check counts.

``/v1/status/stats`` is public and unauthenticated.

- No checks in the last 24h must read as "not measured" (null), not 0%.
- Rate-limited and auth-refused probes measure our access to a provider, not the
  model. Uptime and incidents already leave them out, so success_rate must too;
  counting them as failures published "35% of checks succeed" next to 100%
  uptime for every provider.
- Counts are exact head counts, not lengths of a row page capped at 1000.
"""

from unittest.mock import MagicMock

import pytest

from src.routes import status_page


class _Query:
    """Minimal PostgREST query fake: applies eq / in_ filters and head counts."""

    def __init__(self, rows: list[dict]):
        self._rows = list(rows)
        self._head = False

    def select(self, *_cols, count=None, head=None):
        self._head = bool(head)
        return self

    def gte(self, *_args):
        return self

    def eq(self, col, value):
        self._rows = [r for r in self._rows if r.get(col) == value]
        return self

    def in_(self, col, values):
        self._rows = [r for r in self._rows if r.get(col) in set(values)]
        return self

    def execute(self):
        # PostgREST caps returned rows at 1000; the exact count is not capped.
        data = [] if self._head else self._rows[:1000]
        return MagicMock(data=data, count=len(self._rows))


def _db(check_rows: list[dict], incidents: list[dict] | None = None):
    rows_by_table = {
        "model_health_tracking": [{"monitoring_tier": "standard"}],
        "model_health_incidents": incidents or [],
        "model_health_history": check_rows,
    }
    client = MagicMock()
    client.table.side_effect = lambda name: _Query(rows_by_table.get(name, []))
    return client


@pytest.fixture(autouse=True)
def _no_catalog(monkeypatch):
    from src.routes import catalog

    monkeypatch.setattr(catalog, "get_public_catalog_models", lambda: [{"id": "m"}])


@pytest.mark.asyncio
async def test_no_checks_reports_null_not_zero(monkeypatch):
    monkeypatch.setattr(status_page, "get_db", lambda: _db([]))

    stats = await status_page.get_stats()

    assert stats["checks_24h"]["total"] == 0
    assert stats["checks_24h"]["success_rate"] is None, "no samples must not read as 0%"
    assert stats["checks_24h"]["monitoring_active"] is False


@pytest.mark.asyncio
async def test_real_checks_still_compute_a_rate(monkeypatch):
    rows = [{"status": "success"}, {"status": "success"}, {"status": "error"}]
    monkeypatch.setattr(status_page, "get_db", lambda: _db(rows))

    stats = await status_page.get_stats()

    c = stats["checks_24h"]
    assert c["total"] == 3
    assert c["measured"] == 3
    assert c["successful"] == 2
    assert c["failed"] == 1
    assert c["unmeasured"] == 0
    assert c["success_rate"] == pytest.approx(66.67)
    assert c["monitoring_active"] is True


@pytest.mark.asyncio
async def test_all_failing_is_distinguishable_from_no_data(monkeypatch):
    """A real 0% must still be reportable — the fix must not swallow it."""
    monkeypatch.setattr(status_page, "get_db", lambda: _db([{"status": "timeout"}]))

    stats = await status_page.get_stats()

    assert stats["checks_24h"]["success_rate"] == 0.0
    assert stats["checks_24h"]["failed"] == 1
    assert stats["checks_24h"]["monitoring_active"] is True


@pytest.mark.asyncio
async def test_unmeasured_probes_are_not_failures(monkeypatch):
    """Rate-limited / unauthorized probes are reported but kept out of the rate."""
    rows = (
        [{"status": "success"}] * 9
        + [{"status": "error"}]
        + [{"status": "unauthorized"}] * 15
        + [{"status": "rate_limited"}] * 5
    )
    monkeypatch.setattr(status_page, "get_db", lambda: _db(rows))

    c = (await status_page.get_stats())["checks_24h"]

    assert c["total"] == 30
    assert c["unmeasured"] == 20
    assert c["measured"] == 10
    assert c["successful"] == 9
    assert c["failed"] == 1
    assert c["success_rate"] == pytest.approx(90.0)
    assert c["total"] == c["measured"] + c["unmeasured"]


@pytest.mark.asyncio
async def test_rate_matches_uptime_rule(monkeypatch):
    """success_rate uses the same rule as the per-model uptime calculation."""
    from src.services.monitoring.intelligent_health_monitor import uptime_from_history

    rows = (
        [{"status": "success"}] * 7
        + [{"status": "not_found"}] * 2
        + [{"status": "error"}]
        + [{"status": "unauthorized"}] * 40
    )
    monkeypatch.setattr(status_page, "get_db", lambda: _db(rows))

    c = (await status_page.get_stats())["checks_24h"]

    assert c["success_rate"] == pytest.approx(round(uptime_from_history(rows), 2))


@pytest.mark.asyncio
async def test_only_unmeasured_checks_reads_as_not_measured(monkeypatch):
    rows = [{"status": "unauthorized"}] * 4
    monkeypatch.setattr(status_page, "get_db", lambda: _db(rows))

    c = (await status_page.get_stats())["checks_24h"]

    assert c["measured"] == 0
    assert c["success_rate"] is None
    assert c["monitoring_active"] is True


@pytest.mark.asyncio
async def test_counts_are_exact_past_the_row_cap(monkeypatch):
    """More than 1000 checks: counts must not come from a capped row page."""
    rows = [{"status": "error"}] * 1000 + [{"status": "success"}] * 1500
    monkeypatch.setattr(status_page, "get_db", lambda: _db(rows))

    c = (await status_page.get_stats())["checks_24h"]

    assert c["total"] == 2500
    assert c["successful"] == 1500
    assert c["success_rate"] == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_active_incidents_counted_exactly(monkeypatch):
    incidents = [{"status": "active"}] * 3 + [{"status": "resolved"}] * 1200
    monkeypatch.setattr(status_page, "get_db", lambda: _db([], incidents))

    inc = (await status_page.get_stats())["incidents"]

    assert inc == {"total_all_time": 1203, "active": 3, "resolved": 1200}
