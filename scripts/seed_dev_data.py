"""Seed the ignored local development database with synthetic UI examples."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DATABASE_PATH = ROOT / "data" / "dev-gas.db"
EXPECTED_REVISION = "e4c1b8a72d53"
TIMEZONE = ZoneInfo("America/Toronto")

RULES = (
    ("SHELL", "gas", 100),
    ("PETRO-CANADA", "gas", 100),
    ("ESSO", "gas", 100),
    ("COSTCO", "needs_review", 200),
    ("PARKING", "not_gas", 300),
)

TRANSACTIONS = (
    (
        "demo-counted-shell",
        "ingest",
        "purchase",
        "counted",
        1,
        360,
        5432,
        "Shell",
        "SHELL",
        "gas",
        0,
        "SHELL",
        "Transportation",
        None,
        None,
        "Synthetic counted purchase",
    ),
    (
        "demo-counted-petro-canada",
        "ingest",
        "purchase",
        "counted",
        3,
        420,
        4819,
        "Petro-Canada",
        "PETROCANADA",
        "gas",
        0,
        "PETRO-CANADA",
        "Transportation",
        None,
        None,
        "Synthetic counted purchase",
    ),
    (
        "demo-manual-esso",
        "manual",
        "purchase",
        "counted",
        5,
        510,
        6325,
        "Esso",
        "ESSO",
        "gas",
        1,
        "ESSO",
        None,
        None,
        None,
        "Synthetic manual entry",
    ),
    (
        "demo-pending-shell",
        "ingest",
        "purchase",
        "pending",
        0,
        2,
        20000,
        "Shell",
        "SHELL",
        "gas",
        0,
        "SHELL",
        "Transportation",
        30,
        None,
        "Synthetic pending hold",
    ),
    (
        "demo-review-costco",
        "ingest",
        "purchase",
        "review",
        2,
        240,
        6025,
        "Costco Gas",
        "COSTCOGAS",
        "needs_review",
        0,
        "COSTCO",
        "Transportation",
        None,
        None,
        "Synthetic ambiguous merchant",
    ),
    (
        "demo-review-unknown",
        "ingest",
        "purchase",
        "review",
        1,
        180,
        3210,
        "Unknown Fuel Stop",
        "UNKNOWNFUELSTOP",
        "needs_review",
        0,
        None,
        "Transportation",
        None,
        None,
        "Synthetic unknown merchant",
    ),
    (
        "demo-voided-hold",
        "ingest",
        "purchase",
        "voided",
        7,
        30,
        18000,
        "Shell",
        "SHELL",
        "gas",
        0,
        "SHELL",
        "Transportation",
        None,
        None,
        "Synthetic hold released by matching credit",
    ),
    (
        "demo-voided-credit",
        "ingest",
        "credit",
        "voided",
        7,
        25,
        18000,
        "Shell",
        "SHELL",
        "gas",
        0,
        "SHELL",
        None,
        None,
        None,
        "Synthetic hold release credit",
    ),
    (
        "demo-pending-credit",
        "ingest",
        "credit",
        "pending",
        0,
        3,
        2500,
        "Unknown Merchant",
        "UNKNOWNMERCHANT",
        "needs_review",
        0,
        None,
        None,
        None,
        None,
        "Synthetic unmatched credit",
    ),
)


def seed_rules(connection: sqlite3.Connection) -> dict[str, int]:
    for pattern, category, priority in RULES:
        connection.execute(
            "INSERT INTO merchant_rules "
            "(pattern, match_type, category, priority, enabled, note) "
            "SELECT ?, 'prefix', ?, ?, 1, 'Synthetic development rule' "
            "WHERE NOT EXISTS (SELECT 1 FROM merchant_rules "
            "WHERE pattern = ? AND match_type = 'prefix' AND category = ?)",
            (pattern, category, priority, pattern, category),
        )

    return {
        pattern: connection.execute(
            "SELECT id FROM merchant_rules "
            "WHERE pattern = ? AND match_type = 'prefix' AND category = ? "
            "ORDER BY id LIMIT 1",
            (pattern, category),
        ).fetchone()[0]
        for pattern, category, _priority in RULES
    }


def seed_transactions(
    connection: sqlite3.Connection,
    rule_ids: dict[str, int],
    now: datetime,
) -> None:
    for (
        dedupe_key,
        source,
        kind,
        status,
        days_ago,
        minutes_ago,
        amount_cents,
        merchant_raw,
        merchant_normalized,
        category,
        category_locked,
        rule_pattern,
        bank_category_hint,
        settle_minutes,
        _unused,
        notes,
    ) in TRANSACTIONS:
        occurred_at = now - timedelta(days=days_ago, minutes=minutes_ago)
        settle_at = now + timedelta(minutes=settle_minutes) if settle_minutes is not None else None
        connection.execute(
            "INSERT INTO transactions "
            "(source, kind, status, txn_date, occurred_at, amount_cents, merchant_raw, "
            "merchant_normalized, merchant_truncated, category, category_locked, rule_id, "
            "bank_category_hint, dedupe_key, settle_at, notes, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(dedupe_key) DO NOTHING",
            (
                source,
                kind,
                status,
                occurred_at.astimezone(TIMEZONE).date().isoformat(),
                occurred_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
                amount_cents,
                merchant_raw,
                merchant_normalized,
                category,
                category_locked,
                rule_ids.get(rule_pattern),
                bank_category_hint,
                dedupe_key,
                settle_at.isoformat(timespec="seconds").replace("+00:00", "Z")
                if settle_at
                else None,
                notes,
                now.isoformat(timespec="seconds").replace("+00:00", "Z"),
                now.isoformat(timespec="seconds").replace("+00:00", "Z"),
            ),
        )


def seed_hold_link(connection: sqlite3.Connection, now_text: str) -> None:
    connection.execute(
        "INSERT INTO transaction_links (from_id, to_id, type, created_at) "
        "SELECT purchase.id, credit.id, 'void_hold', ? "
        "FROM transactions AS purchase, transactions AS credit "
        "WHERE purchase.dedupe_key = 'demo-voided-hold' "
        "AND credit.dedupe_key = 'demo-voided-credit' "
        "AND NOT EXISTS (SELECT 1 FROM transaction_links "
        "WHERE from_id = purchase.id AND to_id = credit.id AND type = 'void_hold')",
        (now_text,),
    )


def seed_prices(connection: sqlite3.Connection, today: str, now_text: str) -> None:
    for price_date, price_milli in ((today, 1559),):
        exists = connection.execute(
            "SELECT 1 FROM gas_prices WHERE price_date = ? AND region = ? "
            "AND brand IS NULL AND grade = 'regular' AND source = 'manual'",
            (price_date, "Toronto, ON"),
        ).fetchone()
        if not exists:
            connection.execute(
                "INSERT INTO gas_prices "
                "(price_date, region, brand, grade, price_milli, source, fetched_at) "
                "VALUES (?, 'Toronto, ON', NULL, 'regular', ?, 'manual', ?)",
                (price_date, price_milli, now_text),
            )


def seed_parse_failures(connection: sqlite3.Connection, now_text: str) -> None:
    examples = (
        ("Synthetic unreadable notification", "parse_failed", 0),
        ("Synthetic notification marked resolved", "parse_failed", 1),
    )
    for excerpt, error, resolved in examples:
        connection.execute(
            "INSERT INTO parse_failures (source, excerpt, error, created_at, resolved) "
            "SELECT 'ingest', ?, ?, ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM parse_failures WHERE source = 'ingest' AND excerpt = ?)",
            (excerpt, error, now_text, resolved, excerpt),
        )


def seed_monthly_history(connection: sqlite3.Connection, now: datetime) -> None:
    amounts = (6211, 7450, 5932, 8120, 6890, 9150, 7345, 8660, 7025, 9440, 7750)
    local_now = now.astimezone(TIMEZONE)
    for offset, amount_cents in enumerate(amounts, start=1):
        month_index = local_now.month - offset
        year = local_now.year
        while month_index <= 0:
            month_index += 12
            year -= 1
        month = f"{year:04d}-{month_index:02d}"
        occurred = f"{month}-15T15:00:00Z"
        dedupe = f"demo-history-{month}"
        connection.execute(
            "INSERT INTO transactions "
            "(source, kind, status, txn_date, occurred_at, amount_cents, merchant_raw, "
            "merchant_normalized, merchant_truncated, category, category_locked, dedupe_key, "
            "created_at, updated_at) "
            "SELECT 'manual', 'purchase', 'counted', ?, ?, ?, 'Synthetic Gas', "
            "'SYNTHETICGAS', 0, 'gas', 1, ?, ?, ? "
            "WHERE NOT EXISTS (SELECT 1 FROM transactions WHERE dedupe_key = ?)",
            (
                month + "-15",
                occurred,
                amount_cents,
                dedupe,
                now.isoformat(timespec="seconds").replace("+00:00", "Z"),
                now.isoformat(timespec="seconds").replace("+00:00", "Z"),
                dedupe,
            ),
        )


def main() -> None:
    if not DATABASE_PATH.is_file():
        raise SystemExit("Development database not found. Run Alembic for data/dev-gas.db first.")

    now = datetime.now(UTC).replace(microsecond=0)
    now_text = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    today = now.astimezone(TIMEZONE).date().isoformat()

    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        if revision is None or revision[0] != EXPECTED_REVISION:
            raise SystemExit("Development database must be migrated to the current head first.")

        rule_ids = seed_rules(connection)
        seed_transactions(connection, rule_ids, now)
        seed_monthly_history(connection, now)
        seed_hold_link(connection, now_text)
        seed_prices(connection, today, now_text)
        seed_parse_failures(connection, now_text)
        connection.execute(
            "INSERT INTO ingest_stats_summary (day, accepted, rejected_by_reason) "
            "VALUES (?, 7, ?) ON CONFLICT(day) DO NOTHING",
            (today, json.dumps({"synthetic_rejections": 2}, sort_keys=True)),
        )
        connection.execute(
            "INSERT INTO worker_heartbeat (id, heartbeat_at) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET heartbeat_at = excluded.heartbeat_at",
            (now_text,),
        )

        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("transactions", "merchant_rules", "gas_prices", "parse_failures")
        }

    print(f"Seeded synthetic examples in {DATABASE_PATH.relative_to(ROOT)}: {counts}")


if __name__ == "__main__":
    main()
