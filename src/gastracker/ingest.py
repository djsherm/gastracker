"""Hardened notification ingestion service."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Request, Response

from gastracker.config import Settings, load_settings

logger = logging.getLogger("gastracker.ingest")


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso_utc(value: datetime | None = None) -> str:
    value = value or utc_now()
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def validate_ingest_token() -> tuple[str, str | None]:
    current = os.environ.get("INGEST_TOKEN", "")
    previous = os.environ.get("INGEST_TOKEN_PREVIOUS") or None
    placeholders = {"replace-with-generated-token", "changeme", "change-me", "placeholder"}

    if not current or current.lower() in placeholders or len(current) < 32:
        raise RuntimeError("INGEST_TOKEN must contain at least 32 characters of random data")
    if previous:
        if previous.lower() in placeholders or len(previous) < 32:
            raise RuntimeError("INGEST_TOKEN_PREVIOUS is not a valid secret")
    return current, previous


def ensure_inbox_schema(settings: Settings) -> None:
    settings.inbox_database_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(settings.inbox_database_path, timeout=5) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS inbox ("
            "id INTEGER PRIMARY KEY, received_at TEXT NOT NULL, raw_body TEXT NOT NULL, "
            "notified_at TEXT NOT NULL, processed INTEGER NOT NULL DEFAULT 0 "
            "CHECK (processed IN (0, 1)), processed_at TEXT, error TEXT, "
            "dedupe_key TEXT NOT NULL UNIQUE) STRICT"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ix_inbox_processed_received "
            "ON inbox (processed, received_at)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS seen_nonces "
            "(nonce TEXT PRIMARY KEY, seen_at TEXT NOT NULL) STRICT"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS ingest_stats ("
            "day TEXT NOT NULL, reason TEXT NOT NULL, accepted INTEGER NOT NULL DEFAULT 0 "
            "CHECK (accepted >= 0), rejected INTEGER NOT NULL DEFAULT 0 "
            "CHECK (rejected >= 0), PRIMARY KEY (day, reason)) STRICT"
        )


def parse_timestamp(value: str) -> datetime:
    value = value.strip()
    if not value:
        raise ValueError("empty timestamp")
    if value.isdigit():
        return datetime.fromtimestamp(int(value), tz=UTC)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def dedupe_key(body: str, notified_at: str) -> str:
    notification_time = parse_timestamp(notified_at).replace(second=0, microsecond=0)
    canonical = f"{body}\0{notification_time.isoformat(timespec='minutes')}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class IngestState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.requests: deque[float] = deque()
        self.failed_auth: deque[float] = deque()
        self.breaker_rejections: deque[float] = deque()
        self.breaker_open_until = 0.0

    def prune(self, queue: deque[float], now: float, seconds: float) -> None:
        cutoff = now - seconds
        while queue and queue[0] <= cutoff:
            queue.popleft()

    def reject(self, now: float, reason: str) -> Response:
        config = self.settings.ingest
        self.prune(self.breaker_rejections, now, config.circuit_breaker_window_seconds)
        self.breaker_rejections.append(now)
        if len(self.breaker_rejections) >= config.circuit_breaker_rejection_threshold:
            self.breaker_open_until = now + config.circuit_breaker_cooldown_seconds
        record_ingest_stat(self.settings, accepted=False, reason=reason)
        if config.log_rejected_requests:
            logger.warning("ingest rejection reason=%s", reason)
        return Response(status_code=404, content=b"")


def record_ingest_stat(settings: Settings, *, accepted: bool, reason: str) -> None:
    day = iso_utc()[:10]
    try:
        with sqlite3.connect(settings.inbox_database_path, timeout=5) as connection:
            connection.execute(
                "INSERT INTO ingest_stats (day, reason, accepted, rejected) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(day, reason) DO UPDATE SET "
                "accepted = accepted + excluded.accepted, "
                "rejected = rejected + excluded.rejected",
                (day, reason, int(accepted), int(not accepted)),
            )
    except sqlite3.Error:
        logger.exception("unable to update ingest statistics")


def create_ingest_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    current_token, previous_token = validate_ingest_token()
    ensure_inbox_schema(settings)

    app = FastAPI(title=f"{settings.name} - ingest", docs_url=None, redoc_url=None)
    app.state.settings = settings
    state = IngestState(settings)
    app.state.ingest_state = state
    app.state.ingest_semaphore = asyncio.Semaphore(settings.ingest.max_concurrent_connections)

    @app.get("/health")
    def ingest_health() -> dict[str, str]:
        return {"status": "ok", "timezone": settings.timezone.key}

    secret = os.environ.get("INGEST_PATH_SECRET", "").strip()
    route = f"/ingest/{secret}" if secret else "/ingest"

    @app.post(route)
    async def ingest(request: Request) -> Response:
        config = settings.ingest
        now = time.monotonic()

        if state.breaker_open_until > now:
            return state.reject(now, "breaker_open")

        state.prune(state.requests, now, 60)
        if len(state.requests) >= config.rate_limit_per_minute:
            return state.reject(now, "rate_limit")
        state.requests.append(now)

        supplied_token = request.headers.get(config.token_header, "")
        token_valid = hmac.compare_digest(supplied_token, current_token)
        if previous_token:
            token_valid = token_valid or hmac.compare_digest(supplied_token, previous_token)
        if not token_valid:
            state.prune(state.failed_auth, now, 60)
            state.failed_auth.append(now)
            if len(state.failed_auth) > config.failed_auth_limit_per_minute:
                return state.reject(now, "failed_auth_limit")
            return state.reject(now, "invalid_token")

        timestamp_header = request.headers.get("X-Ingest-Timestamp", "")
        nonce = request.headers.get("X-Ingest-Nonce", "").strip()
        if not timestamp_header or not nonce:
            return state.reject(now, "missing_headers")

        try:
            request_timestamp = parse_timestamp(timestamp_header)
        except (ValueError, OverflowError, OSError):
            return state.reject(now, "invalid_timestamp")

        if config.replay_protection:
            age = abs((utc_now() - request_timestamp).total_seconds())
            if age > config.timestamp_window_seconds:
                return state.reject(now, "timestamp_window")

        content_length = request.headers.get("content-length")
        if content_length is None:
            return state.reject(now, "missing_content_length")
        try:
            declared_length = int(content_length)
        except ValueError:
            return state.reject(now, "invalid_content_length")
        if declared_length < 0 or declared_length > config.max_body_bytes:
            return state.reject(now, "body_too_large")

        try:
            async with app.state.ingest_semaphore:
                raw = await asyncio.wait_for(request.body(), timeout=config.request_timeout_seconds)
        except TimeoutError:
            return state.reject(now, "request_timeout")

        if len(raw) > config.max_body_bytes:
            return state.reject(now, "body_too_large")

        try:
            payload: Any = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return state.reject(now, "invalid_json")
        if not isinstance(payload, dict):
            return state.reject(now, "invalid_payload")

        body = payload.get("body")
        notified_at = payload.get("notified_at")
        if (
            not isinstance(body, str)
            or not body
            or len(body.encode("utf-8")) > config.max_body_bytes
        ):
            return state.reject(now, "invalid_payload")
        if not isinstance(notified_at, str):
            return state.reject(now, "invalid_payload")

        try:
            parse_timestamp(notified_at)
        except (ValueError, OverflowError, OSError):
            return state.reject(now, "invalid_notified_at")

        key = dedupe_key(body, notified_at)
        received_at = iso_utc()

        if config.replay_protection:
            cutoff = iso_utc(utc_now() - timedelta(seconds=config.nonce_retention_seconds))
            try:
                with sqlite3.connect(settings.inbox_database_path, timeout=5) as connection:
                    connection.execute("DELETE FROM seen_nonces WHERE seen_at < ?", (cutoff,))
                    cursor = connection.execute(
                        "INSERT INTO seen_nonces (nonce, seen_at) VALUES (?, ?) "
                        "ON CONFLICT(nonce) DO NOTHING",
                        (nonce, received_at),
                    )
                    if cursor.rowcount == 0:
                        return state.reject(now, "nonce_replay")
            except sqlite3.Error:
                return state.reject(now, "storage_error")

        try:
            with sqlite3.connect(settings.inbox_database_path, timeout=5) as connection:
                cursor = connection.execute(
                    "INSERT INTO inbox "
                    "(received_at, raw_body, notified_at, processed, dedupe_key) "
                    "VALUES (?, ?, ?, 0, ?) "
                    "ON CONFLICT(dedupe_key) DO NOTHING",
                    (received_at, body, notified_at, key),
                )
                if cursor.rowcount == 0:
                    return state.reject(now, "duplicate")
        except sqlite3.Error:
            return state.reject(now, "storage_error")

        record_ingest_stat(settings, accepted=True, reason="accepted")
        return Response(status_code=204)

    return app
