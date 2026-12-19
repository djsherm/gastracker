from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from gastracker.dashboard import (
    DashboardData,
    DashboardTrend,
    LatestActivity,
    PendingPurchases,
    WorkerHealth,
    current_month_range,
    empty_dashboard_data,
    rolling_24_hour_window,
)


@pytest.fixture
def frozen_now() -> datetime:
    return datetime(2026, 12, 19, 17, 30, 15, tzinfo=UTC)


def test_empty_dashboard_contract_has_explicit_zero_and_missing_states(frozen_now):
    timezone = ZoneInfo("America/Toronto")

    data = empty_dashboard_data(frozen_now, timezone)

    assert data.month == "2026-12"
    assert data.monthly_counted_spend_cents == 0
    assert data.fill_up_count == 0
    assert data.average_amount_cents == 0
    assert data.estimated_litres_ml == 0
    assert data.trend == DashboardTrend.compare(0, 0)
    assert data.pending == PendingPurchases(count=0, amount_cents=0)
    assert data.latest_activity == LatestActivity()
    assert data.rejected_requests_24h == 0
    assert data.worker == WorkerHealth(status="missing", heartbeat_at=None)


def test_dashboard_contract_accepts_all_display_values(frozen_now):
    trend = DashboardTrend.compare(current_cents=12_345, previous_cents=10_000)

    data = DashboardData(
        month="2026-12",
        monthly_counted_spend_cents=12_345,
        fill_up_count=3,
        average_amount_cents=4_115,
        estimated_litres_ml=30_100,
        trend=trend,
        pending=PendingPurchases(count=2, amount_cents=8_166),
        latest_activity=LatestActivity(
            occurred_at="2026-12-19T16:00:00Z",
            label="Counted purchase",
        ),
        rejected_requests_24h=4,
        worker=WorkerHealth(status="healthy", heartbeat_at="2026-12-19T17:29:00Z"),
    )

    assert data.monthly_counted_spend_cents == 12_345
    assert data.trend.direction == "up"
    assert data.trend.change_cents == 2_345
    assert data.pending.count == 2
    assert data.latest_activity.label == "Counted purchase"
    assert data.rejected_requests_24h == 4
    assert data.worker.status == "healthy"


def test_month_range_uses_timezone_and_next_month_boundary(frozen_now):
    timezone = ZoneInfo("America/Toronto")

    december = current_month_range(frozen_now, timezone)

    assert december.key == "2026-12"
    assert december.start.isoformat() == "2026-12-01T00:00:00-05:00"
    assert december.end.isoformat() == "2027-01-01T00:00:00-05:00"


def test_month_range_handles_year_change_across_dst_settings():
    timezone = ZoneInfo("America/Toronto")
    january = current_month_range(datetime(2027, 1, 15, 12, tzinfo=UTC), timezone)

    assert january.key == "2027-01"
    assert january.start.isoformat() == "2027-01-01T00:00:00-05:00"
    assert january.end.isoformat() == "2027-02-01T00:00:00-05:00"


def test_rolling_24_hour_window_is_exact_and_excludes_end(frozen_now):
    window = rolling_24_hour_window(frozen_now)

    assert window.end == frozen_now
    assert window.start == frozen_now - timedelta(hours=24)


def test_trend_contract_handles_down_flat_and_first_spend():
    down = DashboardTrend.compare(8_000, 10_000)
    flat = DashboardTrend.compare(10_000, 10_000)
    first = DashboardTrend.compare(10_000, 0)

    assert down.direction == "down"
    assert down.change_cents == -2_000
    assert down.percent_change_basis_points == -2000
    assert flat.direction == "flat"
    assert flat.percent_change_basis_points == 0
    assert first.direction == "up"
    assert first.percent_change_basis_points is None
