import sqlite3
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from gastracker.config import load_settings
from gastracker.ingest import create_ingest_app

TOKEN = "a" * 32


@pytest.fixture
def ingest_app(monkeypatch, tmp_path):
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[app]\nname = "Test tracker"\ntimezone = "America/Toronto"\n'
        '[web]\nhost = "127.0.0.1"\nport = 8000\n'
        '[database]\npath = "unused.db"\n'
        "[ingest]\nmax_body_bytes = 4096\nrate_limit_per_minute = 100\n"
        "replay_protection = true\ntimestamp_window_seconds = 300\n"
        "nonce_retention_seconds = 600\nfailed_auth_limit_per_minute = 5\n"
        "max_concurrent_connections = 16\nrequest_timeout_seconds = 10\n"
        "circuit_breaker_rejection_threshold = 30\n"
        "circuit_breaker_window_seconds = 60\n"
        "circuit_breaker_cooldown_seconds = 120\n"
        'token_header = "X-Ingest-Token"\nlog_rejected_requests = false\n'
    )
    inbox_path = tmp_path / "inbox.db"
    monkeypatch.setenv("GASTRACKER_CONFIG", str(config_path))
    monkeypatch.setenv("INBOX_DATABASE_PATH", str(inbox_path))
    monkeypatch.setenv("INGEST_TOKEN", TOKEN)
    monkeypatch.delenv("INGEST_TOKEN_PREVIOUS", raising=False)
    monkeypatch.delenv("INGEST_PATH_SECRET", raising=False)
    settings = load_settings()
    return create_ingest_app(settings), inbox_path


def ingest_headers(nonce: str) -> dict[str, str]:
    return {
        "X-Ingest-Token": TOKEN,
        "X-Ingest-Timestamp": datetime.now(UTC).isoformat(),
        "X-Ingest-Nonce": nonce,
    }


def test_ingest_accepts_and_stores_synthetic_notification(ingest_app):
    app, inbox_path = ingest_app
    with TestClient(app) as client:
        response = client.post(
            "/ingest",
            headers=ingest_headers("accepted-nonce"),
            json={"body": "$38.15 at Shell", "notified_at": "2026-11-21T18:52:00-05:00"},
        )

    assert response.status_code == 204
    assert response.content == b""
    with sqlite3.connect(inbox_path) as connection:
        row = connection.execute(
            "SELECT raw_body, notified_at, processed, dedupe_key FROM inbox"
        ).fetchone()
    assert row is not None
    assert row[:3] == ("$38.15 at Shell", "2026-11-21T18:52:00-05:00", 0)
    assert len(row[3]) == 64


def test_rejections_are_identical_empty_404s(ingest_app):
    app, _ = ingest_app
    with TestClient(app) as client:
        bad_token = client.post(
            "/ingest",
            headers={**ingest_headers("bad-token-nonce"), "X-Ingest-Token": "b" * 32},
            json={"body": "test", "notified_at": "2026-11-21T18:52:00-05:00"},
        )
        oversized = client.post(
            "/ingest",
            headers=ingest_headers("oversized-nonce"),
            content="x" * 4097,
        )

    for response in (bad_token, oversized):
        assert response.status_code == 404
        assert response.content == b""


def test_replay_nonce_is_rejected(ingest_app):
    app, _ = ingest_app
    with TestClient(app) as client:
        headers = ingest_headers("single-use-nonce")
        payload = {"body": "test", "notified_at": "2026-11-21T18:52:00-05:00"}
        first = client.post("/ingest", headers=headers, json=payload)
        replay = client.post("/ingest", headers=headers, json=payload)

    assert first.status_code == 204
    assert replay.status_code == 404
    assert replay.content == b""


def test_duplicate_payload_is_rejected(ingest_app):
    app, _ = ingest_app
    payload = {"body": "test", "notified_at": "2026-11-21T18:52:00-05:00"}
    with TestClient(app) as client:
        first_headers = ingest_headers("duplicate-one")
        second_headers = ingest_headers("duplicate-two")
        first = client.post("/ingest", headers=first_headers, json=payload)
        duplicate = client.post("/ingest", headers=second_headers, json=payload)

    assert first.status_code == 204
    assert duplicate.status_code == 404
    assert duplicate.content == b""


def test_previous_token_and_secret_path(monkeypatch, tmp_path):
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[app]\ntimezone = "America/Toronto"\n[ingest]\n'
        "max_body_bytes = 4096\nreplay_protection = false\n"
        "rate_limit_per_minute = 100\nfailed_auth_limit_per_minute = 5\n"
        "max_concurrent_connections = 16\nrequest_timeout_seconds = 10\n"
        "circuit_breaker_rejection_threshold = 30\n"
        "circuit_breaker_window_seconds = 60\n"
        "circuit_breaker_cooldown_seconds = 120\n"
    )
    monkeypatch.setenv("GASTRACKER_CONFIG", str(config_path))
    monkeypatch.setenv("INBOX_DATABASE_PATH", str(tmp_path / "inbox.db"))
    monkeypatch.setenv("INGEST_TOKEN", "b" * 32)
    monkeypatch.setenv("INGEST_TOKEN_PREVIOUS", "a" * 32)
    monkeypatch.setenv("INGEST_PATH_SECRET", "shortcuts-secret")

    app = create_ingest_app(load_settings())
    with TestClient(app) as client:
        response = client.post(
            "/ingest/shortcuts-secret",
            headers={
                "X-Ingest-Token": "a" * 32,
                "X-Ingest-Timestamp": datetime.now(UTC).isoformat(),
                "X-Ingest-Nonce": "rotation-nonce",
            },
            json={"body": "test", "notified_at": "2026-11-21T18:52:00-05:00"},
        )
    assert response.status_code == 204


def test_placeholder_token_refuses_startup(monkeypatch, tmp_path):
    monkeypatch.setenv("GASTRACKER_CONFIG", "config.toml")
    monkeypatch.setenv("INBOX_DATABASE_PATH", str(tmp_path / "inbox.db"))
    monkeypatch.setenv("INGEST_TOKEN", "replace-with-generated-token")
    monkeypatch.delenv("INGEST_TOKEN_PREVIOUS", raising=False)

    with pytest.raises(RuntimeError, match="INGEST_TOKEN"):
        create_ingest_app(load_settings())
