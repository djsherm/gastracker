"""Dashboard data contract and time-window helpers.

The web service builds these values only from the gas database.  SQL aggregates
and worker-health evaluation will be implemented in later dashboard subtasks.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class DashboardTrend:
    """Simple month-over-month counted-spend trend."""

    current_cents: int
    previous_cents: int
    change_cents: int
    direction: Literal["up", "down", "flat"]
    percent_change_basis_points: int | None

    @classmethod
    def compare(cls, current_cents: int, previous_cents: int) -> DashboardTrend:
        change_cents = current_cents - previous_cents
        if change_cents > 0:
            direction: Literal["up", "down", "flat"] = "up"
        elif change_cents < 0:
            direction = "down"
        else:
            direction = "flat"

        percent_change_basis_points = None
        if previous_cents > 0:
            percent_change_basis_points = change_cents * 10_000 // previous_cents

        return cls(
            current_cents=current_cents,
            previous_cents=previous_cents,
            change_cents=change_cents,
            direction=direction,
            percent_change_basis_points=percent_change_basis_points,
        )


@dataclass(frozen=True)
class PendingPurchases:
    count: int = 0
    amount_cents: int = 0


@dataclass(frozen=True)
class LatestActivity:
    """The latest activity that is safe to display on the dashboard."""

    occurred_at: str | None = None
    label: str | None = None


@dataclass(frozen=True)
class WorkerHealth:
    status: Literal["healthy", "stale", "missing"] = "missing"
    heartbeat_at: str | None = None


@dataclass(frozen=True)
class DashboardData:
    """Complete data contract supplied to the dashboard template."""

    month: str
    monthly_counted_spend_cents: int = 0
    fill_up_count: int = 0
    average_amount_cents: int = 0
    estimated_litres_ml: int = 0
    trend: DashboardTrend | None = None
    pending: PendingPurchases = PendingPurchases()
    latest_activity: LatestActivity = LatestActivity()
    rejected_requests_24h: int = 0
    worker: WorkerHealth = WorkerHealth()


@dataclass(frozen=True)
class MonthRange:
    start: datetime
    end: datetime

    @property
    def key(self) -> str:
        return self.start.strftime("%Y-%m")


@dataclass(frozen=True)
class RollingWindow:
    start: datetime
    end: datetime


def normalize_utc(value: datetime) -> datetime:
    """Return an aware UTC timestamp, normalizing naive values to UTC."""

    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def current_month_range(now: datetime, timezone: ZoneInfo) -> MonthRange:
    """Return the local-time bounds for the month containing *now*."""

    local_now = normalize_utc(now).astimezone(timezone)
    start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        next_month = start.replace(year=start.year + 1, month=1)
    else:
        next_month = start.replace(month=start.month + 1)
    return MonthRange(start=start, end=next_month)


def rolling_24_hour_window(now: datetime) -> RollingWindow:
    """Return the exact UTC bounds for the last 24 hours, excluding *end*."""

    end = normalize_utc(now)
    return RollingWindow(start=end - timedelta(hours=24), end=end)


def empty_dashboard_data(now: datetime, timezone: ZoneInfo) -> DashboardData:
    """Create the contract's zero and missing-data state for tests and UI defaults."""

    month_range = current_month_range(now, timezone)
    trend = DashboardTrend.compare(0, 0)
    return DashboardData(month=month_range.key, trend=trend)
