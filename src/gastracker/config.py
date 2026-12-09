"""Application settings from public TOML configuration and environment variables."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class IngestSettings:
    host: str
    port: int
    token_header: str
    max_body_bytes: int
    rate_limit_per_minute: int
    log_rejected_requests: bool
    replay_protection: bool
    timestamp_window_seconds: int
    nonce_retention_seconds: int
    failed_auth_limit_per_minute: int
    max_concurrent_connections: int
    request_timeout_seconds: float
    circuit_breaker_rejection_threshold: int
    circuit_breaker_window_seconds: float
    circuit_breaker_cooldown_seconds: float


@dataclass(frozen=True)
class Settings:
    name: str
    timezone: ZoneInfo
    log_level: str
    database_path: Path
    inbox_database_path: Path
    web_host: str
    web_port: int
    ingest: IngestSettings = field(
        default_factory=lambda: IngestSettings(
            host="127.0.0.1",
            port=8765,
            token_header="X-Ingest-Token",
            max_body_bytes=4096,
            rate_limit_per_minute=20,
            log_rejected_requests=True,
            replay_protection=True,
            timestamp_window_seconds=300,
            nonce_retention_seconds=600,
            failed_auth_limit_per_minute=5,
            max_concurrent_connections=16,
            request_timeout_seconds=10,
            circuit_breaker_rejection_threshold=30,
            circuit_breaker_window_seconds=60,
            circuit_breaker_cooldown_seconds=120,
        )
    )


def load_settings() -> Settings:
    config_path = Path(os.environ.get("GASTRACKER_CONFIG", "config.toml"))
    with config_path.open("rb") as config_file:
        config = tomllib.load(config_file)

    app = config.get("app", {})
    database = config.get("database", {})
    inbox = config.get("inbox", {})
    web = config.get("web", {})
    ingest = config.get("ingest", {})

    database_path = Path(os.environ.get("DATABASE_PATH", database.get("path", "/data/gas.db")))
    ingest_settings = IngestSettings(
        host=os.environ.get("INGEST_HOST", ingest.get("host", "127.0.0.1")),
        port=int(os.environ.get("INGEST_PORT", ingest.get("port", 8765))),
        token_header=ingest.get("token_header", "X-Ingest-Token"),
        max_body_bytes=int(ingest.get("max_body_bytes", 4096)),
        rate_limit_per_minute=int(ingest.get("rate_limit_per_minute", 20)),
        log_rejected_requests=bool(ingest.get("log_rejected_requests", True)),
        replay_protection=bool(ingest.get("replay_protection", True)),
        timestamp_window_seconds=int(ingest.get("timestamp_window_seconds", 300)),
        nonce_retention_seconds=int(ingest.get("nonce_retention_seconds", 600)),
        failed_auth_limit_per_minute=int(ingest.get("failed_auth_limit_per_minute", 5)),
        max_concurrent_connections=int(ingest.get("max_concurrent_connections", 16)),
        request_timeout_seconds=float(ingest.get("request_timeout_seconds", 10)),
        circuit_breaker_rejection_threshold=int(
            ingest.get("circuit_breaker_rejection_threshold", 30)
        ),
        circuit_breaker_window_seconds=float(ingest.get("circuit_breaker_window_seconds", 60)),
        circuit_breaker_cooldown_seconds=float(ingest.get("circuit_breaker_cooldown_seconds", 120)),
    )

    return Settings(
        name=os.environ.get("APP_NAME", app.get("name", "Gas Spending Tracker")),
        timezone=ZoneInfo(os.environ.get("APP_TIMEZONE", app.get("timezone", "America/Toronto"))),
        log_level=os.environ.get("APP_LOG_LEVEL", app.get("log_level", "INFO")),
        database_path=database_path,
        inbox_database_path=Path(
            os.environ.get(
                "INBOX_DATABASE_PATH", inbox.get("path", database_path.with_name("inbox.db"))
            )
        ),
        web_host=os.environ.get("WEB_HOST", web.get("host", "127.0.0.1")),
        web_port=int(os.environ.get("WEB_PORT", web.get("port", 8000))),
        ingest=ingest_settings,
    )
