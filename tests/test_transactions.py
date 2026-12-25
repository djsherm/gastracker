import sqlite3
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from gastracker import main
from gastracker.main import create_app
from gastracker.transactions import build_transaction_page, get_transaction_detail


@pytest.fixture
def transaction_database(monkeypatch, tmp_path):
    gas_path = tmp_path / "test-gas.db"
    inbox_path = tmp_path / "test-inbox.db"
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[app]\nname = "Transaction test tracker"\ntimezone = "America/Toronto"\n'
        '[web]\nhost = "127.0.0.1"\nport = 8000\n'
        '[database]\npath = "unused.db"\n'
    )
    monkeypatch.setenv("GASTRACKER_CONFIG", str(config_path))
    monkeypatch.setenv("DATABASE_PATH", str(gas_path))
    monkeypatch.setenv("INBOX_DATABASE_PATH", str(inbox_path))

    command.upgrade(Config("alembic.ini"), "head")

    now = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
    with sqlite3.connect(gas_path) as connection:
        connection.execute(
            "INSERT INTO gas_prices "
            "(price_date, region, brand, grade, price_milli, source, fetched_at) "
            "VALUES ('2026-12-01', 'Ontario', NULL, 'regular', 1600, "
            "'test', '2026-12-01T00:00:00Z')"
        )

        now_text = now.isoformat().replace("+00:00", "Z")
        # fmt: off
        records = (
            (
                1, "ingest", "purchase", "counted", "2026-12-10",
                "2026-12-10T15:00:00Z", 5432, "Shell", "SHELL", 0,
                "gas", 0, None, "dedupe-shell", None, 1600, "test", None,
                "Synthetic counted Shell", now_text,
            ),
            (
                2, "manual", "purchase", "counted", "2026-12-11",
                "2026-12-11T16:00:00Z", 6325, "Esso", "ESSO", 0,
                "gas", 1, None, "dedupe-esso", None, None, None, 40000,
                "Synthetic manual Esso", now_text,
            ),
            (
                3, "ingest", "purchase", "pending", "2026-12-12",
                "2026-12-12T17:00:00Z", 20000, "Shell Hold", "SHELLHOLD", 0,
                "gas", 0, None, "dedupe-hold", "2026-12-12T17:30:00Z",
                None, None, None, None, now_text,
            ),
            (
                4, "ingest", "purchase", "review", "2026-12-13",
                "2026-12-13T14:00:00Z", 6025, "Costco Gas", "COSTCOGAS", 0,
                "needs_review", 0, "Transportation", "dedupe-costco", None,
                None, None, None, "Ambiguous merchant", now_text,
            ),
            (
                5, "ingest", "credit", "voided", "2026-12-14",
                "2026-12-14T14:30:00Z", 5432, "Shell", "SHELL", 0,
                "gas", 0, None, "dedupe-credit", None, None, None, None,
                "Matching hold credit", now_text,
            ),
        )
        # fmt: on
        connection.executemany(
            "INSERT INTO transactions "
            "(id, source, kind, status, txn_date, occurred_at, amount_cents, "
            "merchant_raw, merchant_normalized, merchant_truncated, category, "
            "category_locked, bank_category_hint, dedupe_key, settle_at, "
            "price_per_litre_milli, price_source, litres_ml_override, notes, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [record + (record[19],) for record in records],
        )

    return gas_path, inbox_path


def test_transaction_page_supports_search_filters_sort_and_pagination(transaction_database):
    gas_path, _inbox_path = transaction_database
    with sqlite3.connect(gas_path) as connection:
        connection.row_factory = sqlite3.Row

    # Use SQLAlchemy's session through the application so these tests cover real web paths.
    with TestClient(create_app()) as client:
        response = client.get("/transactions", params={"status": "counted", "category": "gas"})
        assert response.status_code == 200
        assert "Shell" in response.text
        assert "Esso" in response.text
        assert "Costco Gas" not in response.text

        filtered = client.get("/transactions", params={"q": "Shell", "kind": "purchase"})
        assert filtered.status_code == 200
        assert "Shell" in filtered.text

        sorted_page = client.get(
            "/transactions",
            params={"sort": "amount", "direction": "asc", "per_page": 2, "page": 1},
        )
        assert sorted_page.status_code == 200
        assert "Page 1 of 3" in sorted_page.text

        second_page = client.get(
            "/transactions",
            params={"sort": "amount", "direction": "asc", "per_page": 2, "page": 2},
        )
        assert second_page.status_code == 200
        assert "Page 2 of 3" in second_page.text

        date_filtered = client.get(
            "/transactions",
            params={"date_from": "2026-12-12", "date_to": "2026-12-13"},
        )
        assert date_filtered.status_code == 200
        assert "Shell Hold" in date_filtered.text
        assert "Costco Gas" in date_filtered.text
        assert "Synthetic manual Esso" not in date_filtered.text


def test_transaction_query_contract_handles_empty_results_and_detail(transaction_database):
    gas_path, _inbox_path = transaction_database

    app = create_app()
    with app.state.session_factory() as session:
        page = build_transaction_page(session, q="does-not-exist", per_page=10)
        assert page.total == 0
        assert page.items == ()
        assert page.page_count == 1

        shell = get_transaction_detail(session, 1)
        assert shell is not None
        assert shell.merchant_raw == "Shell"
        assert shell.amount_cents == 5432
        assert shell.estimated_litres_ml == 33950

        missing = get_transaction_detail(session, 999999)
        assert missing is None

    with TestClient(app) as client:
        detail = client.get("/transactions/1")
        assert detail.status_code == 200
        assert "Shell" in detail.text
        assert "$54.32" in detail.text
        assert "Estimated litres" in detail.text

        missing = client.get("/transactions/999999")
        assert missing.status_code == 404

        empty = client.get("/transactions", params={"q": "does-not-exist"})
        assert empty.status_code == 200
        assert "No transactions found" in empty.text

        invalid = client.get("/transactions", params={"date_from": "not-a-date"})
        assert invalid.status_code == 400


def test_review_transaction_decisions_are_locked_and_isolated(transaction_database):
    gas_path, _inbox_path = transaction_database

    with TestClient(create_app()) as client:
        approve = client.post(
            "/transactions/4/decision",
            data={"decision": "approve"},
            follow_redirects=False,
        )
        assert approve.status_code == 303
        assert approve.headers["location"] == "/transactions/4"

        with sqlite3.connect(gas_path) as connection:
            approved = connection.execute(
                "SELECT status, category, category_locked FROM transactions WHERE id = 4"
            ).fetchone()
            untouched = connection.execute(
                "SELECT status, category, category_locked FROM transactions WHERE id = 3"
            ).fetchone()
        assert approved == ("counted", "gas", 1)
        assert untouched == ("pending", "gas", 0)

        invalid = client.post(
            "/transactions/4/decision",
            data={"decision": "approve"},
        )
        assert invalid.status_code == 409

        invalid_choice = client.post(
            "/transactions/3/decision",
            data={"decision": "maybe"},
        )
        assert invalid_choice.status_code == 400

        with sqlite3.connect(gas_path) as connection:
            connection.execute(
                "UPDATE transactions SET status = 'review', category = 'needs_review', "
                "category_locked = 0 WHERE id = 4"
            )

        denied = client.post(
            "/transactions/4/decision",
            data={"decision": "deny"},
            follow_redirects=False,
        )
        assert denied.status_code == 303


def test_transaction_routes_open_only_the_gas_database(monkeypatch, transaction_database):
    gas_path, inbox_path = transaction_database
    opened_paths = []
    original_create_engine = main.create_database_engine

    def record_database(settings):
        opened_paths.append(settings.database_path)
        return original_create_engine(settings)

    monkeypatch.setattr(main, "create_database_engine", record_database)

    with TestClient(create_app()) as client:
        assert client.get("/transactions").status_code == 200
        assert client.get("/transactions/1").status_code == 200

    assert opened_paths == [gas_path]
    assert inbox_path.exists()


def test_transaction_detail_view_shows_review_action_buttons(transaction_database):
    gas_path, _inbox_path = transaction_database

    with TestClient(create_app()) as client:
        review_detail = client.get("/transactions/4")
        assert review_detail.status_code == 200
        assert "Approve or deny this transaction" in review_detail.text
        assert "Approve as gas" in review_detail.text
        assert "Deny / not gas" in review_detail.text
