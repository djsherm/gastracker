import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from alembic.config import Config

from gastracker.config import load_settings
from gastracker.worker import parse_notification, process_once


@pytest.fixture
def worker_environment(monkeypatch, tmp_path):
    gas_path = tmp_path / "gas.db"
    inbox_path = tmp_path / "inbox.db"
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[app]\nname = "Test tracker"\ntimezone = "America/Toronto"\n'
        '[web]\nhost = "127.0.0.1"\nport = 8000\n'
        '[database]\npath = "unused.db"\n'
        '[inbox]\npath = "unused-inbox.db"\n'
        "[classifier]\nsmall_amount_threshold_cents = 500\n"
        'gas_patterns = ["SHELL", "PETRO-CANADA"]\n'
        'ambiguous_patterns = ["COSTCO", "CANADIAN TIRE"]\n'
        'not_gas_patterns = ["PARKING", "UBER", "SHOPPERS DRUG MART"]\n'
        "[holds]\nsettle_minutes = 15\nsibling_window_minutes = 60\n"
        "hold_void_lookback_hours = 192\ncredit_match_grace_minutes = 10\n"
        "hold_expiry_days = 8\n"
        "[worker]\npoll_interval_seconds = 2\ninbox_retention_days = 30\n"
        "parse_failure_retention_days = 30\n"
    )
    monkeypatch.setenv("GASTRACKER_CONFIG", str(config_path))
    monkeypatch.setenv("DATABASE_PATH", str(gas_path))
    monkeypatch.setenv("INBOX_DATABASE_PATH", str(inbox_path))

    settings = load_settings()
    command.upgrade(Config("alembic.ini"), "head")
    return settings, inbox_path, gas_path


def insert_inbox(inbox_path, body, notified_at, dedupe):
    with sqlite3.connect(inbox_path) as connection:
        connection.execute(
            "INSERT INTO inbox (received_at, raw_body, notified_at, processed, dedupe_key) "
            "VALUES (?, ?, ?, 0, ?)",
            (notified_at, body, notified_at, dedupe),
        )


def test_shell_hold_credit_and_charge(worker_environment):
    settings, inbox_path, gas_path = worker_environment
    start = datetime(2026, 12, 6, 22, 30, tzinfo=UTC)

    insert_inbox(inbox_path, "$250.00 at Shell\n[Transportation]", "2026-12-06T22:30:00Z", "hold")
    insert_inbox(inbox_path, "$40.83 at Shell\n[Transportation]", "2026-12-06T22:32:00Z", "charge")
    process_once(settings, start)

    insert_inbox(inbox_path, "Credit of $250.00 from Shell", "2026-12-06T22:32:00Z", "credit")
    process_once(settings, start)

    with sqlite3.connect(gas_path) as connection:
        rows = connection.execute(
            "SELECT amount_cents, status, kind FROM transactions ORDER BY id"
        ).fetchall()

    assert (25000, "voided", "purchase") in rows
    assert (25000, "voided", "credit") in rows
    assert (4083, "pending", "purchase") in rows

    process_once(settings, start + timedelta(minutes=17))
    with sqlite3.connect(gas_path) as connection:
        charge_status = connection.execute(
            "SELECT status FROM transactions WHERE amount_cents = 4083"
        ).fetchone()[0]
    assert charge_status == "counted"


def test_digest_is_discarded_and_gas_purchase_is_stored(worker_environment):
    settings, inbox_path, gas_path = worker_environment
    now = datetime(2026, 12, 3, 13, 20, tzinfo=UTC)

    insert_inbox(
        inbox_path,
        "Hey there! You spent $36 yesterday. Review yesterday's spending in today's Daily Digest.",
        "2026-12-03T13:20:00Z",
        "digest",
    )
    insert_inbox(
        inbox_path,
        "$42.79 at Petro-Canada\n[Groceries]",
        "2026-12-03T13:20:00Z",
        "groceries",
    )
    process_once(settings, now)

    with sqlite3.connect(inbox_path) as connection:
        remaining = connection.execute("SELECT raw_body FROM inbox").fetchall()
    assert remaining == [("$42.79 at Petro-Canada\n[Groceries]",)]

    with sqlite3.connect(gas_path) as connection:
        transaction = connection.execute(
            "SELECT amount_cents, merchant_normalized, category, status FROM transactions"
        ).fetchone()
    assert transaction is not None
    assert transaction[:3] == (4279, "PETROCANADA", "gas")


def test_worker_updates_heartbeat_on_each_successful_run(worker_environment):
    settings, _inbox_path, gas_path = worker_environment
    first = datetime(2026, 12, 19, 17, 30, tzinfo=UTC)

    process_once(settings, first)
    process_once(settings, first + timedelta(minutes=1))

    with sqlite3.connect(gas_path) as connection:
        heartbeat = connection.execute(
            "SELECT heartbeat_at FROM worker_heartbeat WHERE id = 1"
        ).fetchone()

    assert heartbeat == ("2026-12-19T17:31:00Z",)


def test_truncated_prefix_and_parse_failure(worker_environment):
    parsed = parse_notification("$60.56 at Petro-Canada\n[Transportation]")
    assert parsed["merchant_truncated"] is False
    assert parsed["merchant_raw"] == "Petro-Canada"

    settings, inbox_path, gas_path = worker_environment
    insert_inbox(inbox_path, "unrecognized notification", "2026-12-03T13:20:00Z", "bad")
    process_once(settings, datetime(2026, 12, 3, 13, 20, tzinfo=UTC))

    with sqlite3.connect(gas_path) as connection:
        failure = connection.execute("SELECT excerpt, resolved FROM parse_failures").fetchone()
    assert failure == ("unrecognized notification", 0)


def test_credit_remains_pending_then_enters_review(worker_environment):
    settings, inbox_path, gas_path = worker_environment
    start = datetime(2026, 12, 6, 22, 30, tzinfo=UTC)
    insert_inbox(
        inbox_path,
        "Credit of $25.00 from Unknown Merchant",
        "2026-12-06T22:30:00Z",
        "unmatched-credit",
    )
    process_once(settings, start)

    with sqlite3.connect(gas_path) as connection:
        status = connection.execute(
            "SELECT status FROM transactions WHERE kind = 'credit'"
        ).fetchone()[0]
    assert status == "pending"

    process_once(settings, start + timedelta(minutes=11))
    with sqlite3.connect(gas_path) as connection:
        status = connection.execute(
            "SELECT status FROM transactions WHERE kind = 'credit'"
        ).fetchone()[0]
    assert status == "review"
