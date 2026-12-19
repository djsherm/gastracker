"""Dashboard data contract and time-window helpers.

The web service builds these values only from the gas database.  SQL aggregates
and worker-health evaluation will be implemented in later dashboard subtasks.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import text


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
    monthly_chart: tuple[DailyPoint, ...] = ()
    yearly_chart: tuple[MonthlyPoint, ...] = ()
    max_daily_cents: int = 0
    max_monthly_cents: int = 0
    daily_y_ticks: tuple[int, ...] = ()
    monthly_y_ticks: tuple[int, ...] = ()
    daily_chart_svg: str = ""
    yearly_chart_svg: str = ""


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


@dataclass(frozen=True)
class DailyPoint:
    day: str
    spend_cents: int
    x_percent: float = 0.0
    y_percent: float = 100.0


@dataclass(frozen=True)
class MonthlyPoint:
    month: str
    month_label: str
    spend_cents: int
    height_percent: int = 0
    x_percent: float = 0.0
    y_percent: float = 100.0


@dataclass(frozen=True)
class DailyChart:
    points: tuple[DailyPoint, ...]


@dataclass(frozen=True)
class MonthlyChart:
    points: tuple[MonthlyPoint, ...]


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
    chart = tuple(
        DailyPoint(day=_month_key_for_offset(now, timezone, offset), spend_cents=0)
        for offset in range(11, -1, -1)
    )
    yearly_chart = tuple(
        MonthlyPoint(
            month=_month_key_for_offset(now, timezone, offset),
            month_label=month_label(_month_key_for_offset(now, timezone, offset)),
            spend_cents=0,
        )
        for offset in range(11, -1, -1)
    )
    return DashboardData(
        month=month_range.key,
        trend=trend,
        monthly_chart=chart,
        yearly_chart=yearly_chart,
        max_daily_cents=100,
        max_monthly_cents=100,
        daily_y_ticks=(100, 75, 50, 25, 0),
        monthly_y_ticks=(100, 75, 50, 25, 0),
    )


def parse_rejected_total(rejected_by_reason: str | None) -> int:
    """Safely sum a worker-written rejected-reason JSON summary."""

    if not rejected_by_reason:
        return 0
    try:
        reasons = json.loads(rejected_by_reason)
    except (json.JSONDecodeError, TypeError):
        return 0
    if not isinstance(reasons, dict):
        return 0

    total = 0
    for count in reasons.values():
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            total += count
    return total


def worker_health(
    heartbeat_at: str | None,
    now: datetime,
    stale_after: timedelta = timedelta(minutes=5),
) -> WorkerHealth:
    """Classify a heartbeat as healthy, stale, or missing without trusting it."""

    if not heartbeat_at:
        return WorkerHealth(status="missing")
    try:
        parsed = datetime.fromisoformat(heartbeat_at.strip().replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return WorkerHealth(status="missing")

    heartbeat = normalize_utc(parsed)
    if now and normalize_utc(now) - heartbeat > stale_after:
        return WorkerHealth(status="stale", heartbeat_at=heartbeat_at)
    return WorkerHealth(status="healthy", heartbeat_at=heartbeat_at)


def _month_key_for_offset(now: datetime, timezone: ZoneInfo, offset: int) -> str:
    local = normalize_utc(now).astimezone(timezone)
    year = local.year
    month = local.month - offset
    while month <= 0:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    return f"{year:04d}-{month:02d}"


def _previous_month_key(month_key: str) -> str:
    year, month = (int(part) for part in month_key.split("-", 1))
    if month == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{month - 1:02d}"


def _estimated_litres_ml(
    connection,
    txn_date: str,
    override_ml: int | None,
    price_milli: int | None,
    amount_cents: int,
) -> int:
    if override_ml is not None and override_ml > 0:
        return override_ml

    effective_price = price_milli
    if effective_price is None:
        row = connection.execute(
            text(
                "SELECT price_milli FROM gas_prices "
                "WHERE price_date <= :txn_date AND grade = 'regular' "
                "ORDER BY price_date DESC, id DESC LIMIT 1"
            ),
            {"txn_date": txn_date},
        ).first()
        if row is not None:
            effective_price = int(row[0])

    if not effective_price or effective_price <= 0:
        return 0
    return round(amount_cents * 10_000 / effective_price)


def build_dashboard_data(connection, now: datetime, timezone: ZoneInfo) -> DashboardData:
    """Build every dashboard value from the gas database only."""

    month = _month_key_for_offset(now, timezone, 0)
    previous_month = _previous_month_key(month)

    monthly_totals = {
        str(row[0]): (int(row[1]), int(row[2]))
        for row in connection.execute(
            text(
                "SELECT substr(txn_date, 1, 7), SUM(amount_cents), COUNT(*) "
                "FROM transactions "
                "WHERE status = 'counted' AND kind = 'purchase' AND category = 'gas' "
                "GROUP BY substr(txn_date, 1, 7)"
            )
        )
    }

    current_cents, fill_up_count = monthly_totals.get(month, (0, 0))
    previous_cents = monthly_totals.get(previous_month, (0, 0))[0]

    counted_rows = connection.execute(
        text(
            "SELECT txn_date, amount_cents, litres_ml_override, price_per_litre_milli "
            "FROM transactions "
            "WHERE status = 'counted' AND kind = 'purchase' AND category = 'gas' "
            "AND substr(txn_date, 1, 7) = :month"
        ),
        {"month": month},
    ).all()

    estimated_litres_ml = sum(
        _estimated_litres_ml(connection, str(row[0]), row[2], row[3], int(row[1]))
        for row in counted_rows
    )
    average_amount_cents = current_cents // fill_up_count if fill_up_count else 0

    daily_totals = {
        str(row[0]): int(row[1])
        for row in connection.execute(
            text(
                "SELECT txn_date, SUM(amount_cents) FROM transactions "
                "WHERE status = 'counted' AND kind = 'purchase' AND category = 'gas' "
                "AND substr(txn_date, 1, 7) = :month "
                "GROUP BY txn_date"
            ),
            {"month": month},
        )
    }

    local_now = normalize_utc(now).astimezone(timezone)
    current_day_count = local_now.day
    daily_dates = tuple(f"{month}-{day:02d}" for day in range(1, current_day_count + 1))
    raw_daily_spend = tuple(daily_totals.get(day, 0) for day in daily_dates)
    max_daily_cents = nice_axis_max(max(raw_daily_spend, default=0))
    chart_points = tuple(
        DailyPoint(
            day=day,
            spend_cents=spend,
            x_percent=(index * 96 / (len(daily_dates) - 1) + 2) if len(daily_dates) > 1 else 50.0,
            y_percent=(100 - (spend * 92 / max_daily_cents)) if max_daily_cents else 100,
        )
        for index, (day, spend) in enumerate(zip(daily_dates, raw_daily_spend, strict=True))
    )

    raw_monthly_chart_points = tuple(
        (
            _month_key_for_offset(now, timezone, offset),
            monthly_totals.get(_month_key_for_offset(now, timezone, offset), (0, 0))[0],
        )
        for offset in range(11, -1, -1)
    )
    max_monthly_chart_cents = nice_axis_max(
        max((spend for _point_month, spend in raw_monthly_chart_points), default=0)
    )
    monthly_chart_points = tuple(
        MonthlyPoint(
            month=point_month,
            month_label=month_label(point_month),
            spend_cents=spend,
            height_percent=(spend * 100 // max_monthly_chart_cents)
            if max_monthly_chart_cents
            else 0,
            x_percent=0.0,
            y_percent=100.0,
        )
        for point_month, spend in raw_monthly_chart_points
    )

    pending_row = connection.execute(
        text(
            "SELECT COUNT(*), COALESCE(SUM(amount_cents), 0) "
            "FROM transactions WHERE status = 'pending' AND kind = 'purchase'"
        )
    ).one()
    pending = PendingPurchases(count=int(pending_row[0]), amount_cents=int(pending_row[1]))

    latest_row = connection.execute(
        text(
            "SELECT occurred_at, kind, status FROM transactions "
            "ORDER BY occurred_at DESC, id DESC LIMIT 1"
        )
    ).first()
    latest_activity = LatestActivity()
    if latest_row is not None:
        latest_activity = LatestActivity(
            occurred_at=str(latest_row[0]),
            label=f"{str(latest_row[1]).title()} {str(latest_row[2]).title()}",
        )

    today = normalize_utc(now).astimezone(timezone).date().isoformat()
    yesterday = (normalize_utc(now).astimezone(timezone).date() - timedelta(days=1)).isoformat()
    rejected_requests = 0
    for row in connection.execute(
        text(
            "SELECT rejected_by_reason FROM ingest_stats_summary WHERE day IN (:today, :yesterday)"
        ),
        {"today": today, "yesterday": yesterday},
    ):
        rejected_requests += parse_rejected_total(row[0])

    heartbeat_row = connection.execute(
        text("SELECT heartbeat_at FROM worker_heartbeat WHERE id = 1")
    ).first()
    heartbeat_at = str(heartbeat_row[0]) if heartbeat_row is not None and heartbeat_row[0] else None

    daily_y_ticks = tuple(max_daily_cents * level // 4 for level in range(4, -1, -1))
    monthly_y_ticks = tuple(max_monthly_chart_cents * level // 4 for level in range(4, -1, -1))

    daily_chart_svg = render_daily_chart_svg(chart_points, month)
    yearly_chart_svg = render_monthly_chart_svg(monthly_chart_points)

    return DashboardData(
        month=month,
        monthly_counted_spend_cents=current_cents,
        fill_up_count=fill_up_count,
        average_amount_cents=average_amount_cents,
        estimated_litres_ml=estimated_litres_ml,
        trend=DashboardTrend.compare(current_cents, previous_cents),
        monthly_chart=chart_points,
        yearly_chart=monthly_chart_points,
        pending=pending,
        latest_activity=latest_activity,
        rejected_requests_24h=rejected_requests,
        worker=worker_health(heartbeat_at, now),
        max_daily_cents=max_daily_cents,
        max_monthly_cents=max_monthly_chart_cents,
        daily_y_ticks=daily_y_ticks,
        monthly_y_ticks=monthly_y_ticks,
        daily_chart_svg=daily_chart_svg,
        yearly_chart_svg=yearly_chart_svg,
    )


def nice_axis_max(value_cents: int) -> int:
    if value_cents <= 0:
        return 100
    step = 500
    if value_cents > 20_000:
        step = 5_000
    elif value_cents > 5_000:
        step = 1_000
    elif value_cents > 1_000:
        step = 500
    return ((value_cents + step - 1) // step) * step


def month_label(month_key: str) -> str:
    year, month = (int(part) for part in month_key.split("-", 1))
    names = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    return f"{names[month - 1]} {str(year)[-2:]}"


def render_daily_chart_svg(points: tuple[DailyPoint, ...], month: str) -> str:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    if not points:
        return ""

    dates = [datetime.strptime(point.day, "%Y-%m-%d") for point in points]
    values = [point.spend_cents / 100 for point in points]

    fig, ax = plt.subplots(figsize=(10.5, 3.8), dpi=120)
    fig.patch.set_alpha(0)
    ax.set_facecolor("#ffffff")
    ax.fill_between(dates, values, 0, color="#245c47", alpha=0.10)
    ax.plot(
        dates,
        values,
        color="#245c47",
        marker="o",
        markersize=4.5,
        markerfacecolor="#ffffff",
        markeredgewidth=1.2,
        linewidth=1.8,
    )
    ax.set_ylabel("Spending ($)")
    ax.set_xlabel("Day of month")
    ax.set_title(f"Daily spending · {month}", loc="left", weight="bold")
    ax.set_xlim(dates[0], dates[-1])
    ax.set_ylim(bottom=0)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _pos: f"${value:,.0f}"))
    ax.xaxis.set_major_locator(mdates.DayLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d"))
    ax.grid(axis="y", color="#dce2da", linewidth=0.8)
    ax.spines[["top", "right"]].set_visible(False)
    ax.spines[["left", "bottom"]].set_color("#dce2da")
    fig.tight_layout()

    output = io.StringIO()
    fig.savefig(output, format="svg", bbox_inches="tight")
    plt.close(fig)
    return output.getvalue()


def render_monthly_chart_svg(points: tuple[MonthlyPoint, ...]) -> str:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    if not points:
        return ""

    labels = [point.month_label for point in points]
    values = [point.spend_cents / 100 for point in points]

    fig, ax = plt.subplots(figsize=(10.5, 3.2), dpi=120)
    fig.patch.set_alpha(0)
    ax.set_facecolor("#ffffff")
    bars = ax.bar(labels, values, color="#245c47", width=0.72)
    ax.bar_label(
        bars,
        labels=[f"${value:,.0f}" if value else "" for value in values],
        padding=4,
        fontsize=8,
        color="#68746d",
    )
    ax.set_ylabel("Spending ($)")
    ax.set_xlabel("Month")
    ax.set_title("Monthly counted spend · past 12 months", loc="left", weight="bold")
    ax.set_ylim(bottom=0)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _pos: f"${value:,.0f}"))
    ax.tick_params(axis="x", labelrotation=35, labelsize=8)
    ax.grid(axis="y", color="#dce2da", linewidth=0.8)
    ax.set_axisbelow(True)
    ax.spines[["top", "right"]].set_visible(False)
    ax.spines[["left", "bottom"]].set_color("#dce2da")
    fig.tight_layout()

    output = io.StringIO()
    fig.savefig(output, format="svg", bbox_inches="tight")
    plt.close(fig)
    return output.getvalue()
