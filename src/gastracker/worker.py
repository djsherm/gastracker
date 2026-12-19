"""Notification worker: parsing, classification, holds, and inbox maintenance."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gastracker.config import Settings, load_settings
from gastracker.db import create_database_engine

PURCHASE_RE = re.compile(r"^\$([\d,]+(?:\.\d{2})?)\s+at\s+(.+?)\s*$", re.I | re.M)
CREDIT_RE = re.compile(r"^Credit\s+of\s+\$([\d,]+(?:\.\d{2})?)\s+from\s+(.+?)\s*$", re.I | re.M)
HINT_RE = re.compile(r"^\[([^\]]+)\]\s*$", re.M)
DIGEST_RE = re.compile(
    r"\b(?:daily digest|daily spike|you spent|you were credited|spending insights)\b",
    re.I,
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_timestamp(value: str) -> datetime:
    value = value.strip()
    if not value:
        raise ValueError("empty timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def normalize_merchant(value: str) -> str:
    normalized = re.sub(r"[^A-Z0-9]+", "", value.upper())
    return normalized.rstrip(".")


def amount_to_cents(value: str) -> int:
    whole, _, fraction = value.replace(",", "").partition(".")
    return int(whole) * 100 + int((fraction or "00").ljust(2, "0")[:2])


def merchants_match(left: str, right: str) -> bool:
    left = normalize_merchant(left)
    right = normalize_merchant(right)
    if not left or not right:
        return False
    return left == right or left.startswith(right) or right.startswith(left)


def parse_notification(body: str) -> dict[str, Any] | None:
    text_body = body.strip()
    if DIGEST_RE.search(text_body):
        return {"kind": "not_gas_digest"}

    hint_match = HINT_RE.search(text_body)
    hint = hint_match.group(1).strip() if hint_match else None

    credit_match = CREDIT_RE.search(text_body)
    if credit_match:
        return {
            "kind": "credit",
            "amount_cents": amount_to_cents(credit_match.group(1)),
            "merchant_raw": credit_match.group(2).strip(),
            "merchant_truncated": credit_match.group(2).rstrip().endswith("..."),
            "hint": hint,
        }

    purchase_match = PURCHASE_RE.search(text_body)
    if purchase_match:
        merchant = purchase_match.group(2).strip()
        return {
            "kind": "purchase",
            "amount_cents": amount_to_cents(purchase_match.group(1)),
            "merchant_raw": merchant,
            "merchant_truncated": merchant.rstrip().endswith("..."),
            "hint": hint,
        }

    return None


def seed_merchant_rules(connection: sqlite3.Connection, settings: Settings) -> None:
    count = connection.execute("SELECT COUNT(*) FROM merchant_rules").fetchone()[0]
    if count:
        return

    config_path = (
        Path(load_settings().timezone.key)
        if False
        else Path(__import__("os").environ.get("GASTRACKER_CONFIG", "config.toml"))
    )
    try:
        with config_path.open("rb") as config_file:
            config = tomllib.load(config_file)
    except (OSError, tomllib.TOMLDecodeError):
        config = {}

    classifier = config.get("classifier", {})
    seeds: list[tuple[str, str, str, int]] = []
    for pattern in classifier.get("not_gas_patterns", []):
        seeds.append((pattern, "prefix", "not_gas", 300))
    for pattern in classifier.get("ambiguous_patterns", []):
        seeds.append((pattern, "prefix", "needs_review", 200))
    for pattern in classifier.get("gas_patterns", []):
        seeds.append((pattern, "prefix", "gas", 100))

    connection.executemany(
        "INSERT INTO merchant_rules "
        "(pattern, match_type, category, priority, enabled) "
        "VALUES (?, ?, ?, ?, 1)",
        seeds,
    )


def rule_matches(rule: tuple[str, str, str, int], merchant: str) -> bool:
    pattern, match_type, _category, _priority = rule
    merchant_normalized = normalize_merchant(merchant)
    pattern_normalized = normalize_merchant(pattern)
    if match_type == "prefix":
        return merchant_normalized.startswith(pattern_normalized) or (
            pattern_normalized.startswith(merchant_normalized) and bool(merchant_normalized)
        )
    if match_type == "contains":
        return pattern_normalized in merchant_normalized
    if match_type == "regex":
        try:
            return re.search(pattern, merchant, re.I) is not None
        except re.error:
            return False
    return False


def classify(connection: sqlite3.Connection, parsed: dict[str, Any], settings: Settings) -> str:
    merchant = parsed["merchant_raw"]
    rules = connection.execute(
        "SELECT pattern, match_type, category, priority FROM merchant_rules "
        "WHERE enabled = 1 ORDER BY priority DESC, id ASC"
    ).fetchall()
    for rule in rules:
        if rule_matches(rule, merchant):
            category = rule[2]
            if (
                category == "gas"
                and parsed["amount_cents"] < settings.classifier.small_amount_threshold_cents
            ):
                return "needs_review"
            return category

    hint = (parsed.get("hint") or "").lower()
    if hint == "transportation" or hint == "untagged":
        return "needs_review"
    if hint:
        return "not_gas"
    return "needs_review"


def copy_ingest_stats(
    inbox_connection: sqlite3.Connection, gas_connection: sqlite3.Connection
) -> None:
    rows = inbox_connection.execute(
        "SELECT day, reason, accepted, rejected FROM ingest_stats"
    ).fetchall()
    by_day: dict[str, dict[str, dict[str, int]]] = {}
    for day, reason, accepted, rejected in rows:
        by_day.setdefault(day, {})[reason] = {"accepted": accepted, "rejected": rejected}

    for day, reasons in by_day.items():
        accepted = sum(values["accepted"] for values in reasons.values())
        rejected_by_reason = json.dumps(
            {reason: values["rejected"] for reason, values in reasons.items()}, sort_keys=True
        )
        gas_connection.execute(
            "INSERT INTO ingest_stats_summary (day, accepted, rejected_by_reason) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(day) DO UPDATE SET "
            "accepted = excluded.accepted, rejected_by_reason = excluded.rejected_by_reason",
            (day, accepted, rejected_by_reason),
        )


def add_link(connection: sqlite3.Connection, purchase_id: int, credit_id: int, now: str) -> None:
    exists = connection.execute(
        "SELECT 1 FROM transaction_links WHERE from_id = ? AND to_id = ? AND type = 'void_hold'",
        (purchase_id, credit_id),
    ).fetchone()
    if not exists:
        connection.execute(
            "INSERT INTO transaction_links "
            "(from_id, to_id, type, created_at) "
            "VALUES (?, ?, 'void_hold', ?)",
            (purchase_id, credit_id, now),
        )


def update_worker_heartbeat(connection: sqlite3.Connection, now_text: str) -> None:
    connection.execute(
        "INSERT INTO worker_heartbeat (id, heartbeat_at) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET heartbeat_at = excluded.heartbeat_at",
        (now_text,),
    )


def reevaluate_holds(connection: sqlite3.Connection, settings: Settings, now: datetime) -> None:
    now_text = iso_utc(now)

    credits = connection.execute(
        "SELECT id, occurred_at, amount_cents, merchant_normalized "
        "FROM transactions WHERE kind = 'credit' AND status = 'pending'"
    ).fetchall()
    for credit_id, occurred_at, amount, merchant in credits:
        credit_time = parse_timestamp(occurred_at)
        cutoff = now - timedelta(hours=settings.holds.hold_void_lookback_hours)
        candidates = connection.execute(
            "SELECT id, occurred_at, merchant_normalized FROM transactions "
            "WHERE kind = 'purchase' AND status IN ('pending', 'counted') "
            "AND amount_cents = ?",
            (amount,),
        ).fetchall()
        eligible = [
            row
            for row in candidates
            if parse_timestamp(row[1]) >= cutoff
            and merchants_match(row[2], merchant)
            and parse_timestamp(row[1]) <= credit_time
        ]
        if eligible:
            purchase_id = max(eligible, key=lambda row: parse_timestamp(row[1]))[0]
            connection.execute(
                "UPDATE transactions SET status = 'voided', updated_at = ? WHERE id = ?",
                (now_text, purchase_id),
            )
            connection.execute(
                "UPDATE transactions SET status = 'voided', updated_at = ? WHERE id = ?",
                (now_text, credit_id),
            )
            add_link(connection, purchase_id, credit_id, now_text)

    pending_purchases = connection.execute(
        "SELECT id, occurred_at, settle_at, merchant_normalized, amount_cents "
        "FROM transactions WHERE kind = 'purchase' AND status = 'pending' AND category = 'gas'"
    ).fetchall()

    sibling_ids: set[int] = set()
    for purchase in pending_purchases:
        purchase_id, occurred_at, settle_at, merchant, amount = purchase
        purchase_time = parse_timestamp(occurred_at)
        for other in pending_purchases:
            other_id, other_occurred, _other_settle, other_merchant, other_amount = other
            if other_id == purchase_id:
                continue
            if amount == other_amount and merchants_match(merchant, other_merchant):
                if (
                    abs((parse_timestamp(other_occurred) - purchase_time).total_seconds())
                    <= settings.holds.sibling_window_minutes * 60
                ):
                    sibling_ids.update((purchase_id, other_id))

    for purchase_id, occurred_at, settle_at, _merchant, _amount in pending_purchases:
        purchase_time = parse_timestamp(occurred_at)
        if now - purchase_time >= timedelta(days=settings.holds.hold_expiry_days):
            connection.execute(
                "UPDATE transactions SET status = 'review', updated_at = ? WHERE id = ?",
                (now_text, purchase_id),
            )
        elif purchase_id not in sibling_ids:
            settle_time = (
                parse_timestamp(settle_at)
                if settle_at
                else purchase_time + timedelta(minutes=settings.holds.settle_minutes)
            )
            if now >= settle_time:
                connection.execute(
                    "UPDATE transactions SET status = 'counted', updated_at = ? WHERE id = ?",
                    (now_text, purchase_id),
                )

    needs_review = connection.execute(
        "SELECT id, occurred_at FROM transactions "
        "WHERE status = 'pending' AND category = 'needs_review'"
    ).fetchall()
    for transaction_id, occurred_at in needs_review:
        if now - parse_timestamp(occurred_at) >= timedelta(days=settings.holds.hold_expiry_days):
            connection.execute(
                "UPDATE transactions SET status = 'review', updated_at = ? WHERE id = ?",
                (now_text, transaction_id),
            )

    pending_credits = connection.execute(
        "SELECT id, occurred_at FROM transactions WHERE kind = 'credit' AND status = 'pending'"
    ).fetchall()
    grace = timedelta(minutes=settings.holds.credit_match_grace_minutes)
    for credit_id, occurred_at in pending_credits:
        if now - parse_timestamp(occurred_at) >= grace:
            connection.execute(
                "UPDATE transactions SET status = 'review', updated_at = ? WHERE id = ?",
                (now_text, credit_id),
            )


def process_once(settings: Settings | None = None, now: datetime | None = None) -> int:
    settings = settings or load_settings()
    now = now or utc_now()
    now = now.astimezone(UTC)
    now_text = iso_utc(now)

    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    settings.inbox_database_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_database_engine(settings)

    inbox_connection = sqlite3.connect(settings.inbox_database_path, timeout=5)
    inbox_connection.execute("PRAGMA foreign_keys=ON")
    gas_connection = sqlite3.connect(settings.database_path, timeout=5)
    gas_connection.execute("PRAGMA foreign_keys=ON")

    processed_count = 0
    try:
        copy_ingest_stats(inbox_connection, gas_connection)
        seed_merchant_rules(gas_connection, settings)

        rows = inbox_connection.execute(
            "SELECT id, raw_body, notified_at, dedupe_key FROM inbox WHERE processed = 0 "
            "ORDER BY received_at ASC, id ASC"
        ).fetchall()

        for inbox_id, body, notified_at, inbox_dedupe in rows:
            try:
                parsed = parse_notification(body)
                if parsed is None:
                    excerpt = body[:160].replace("\n", " ")
                    gas_connection.execute(
                        "INSERT INTO parse_failures (source, excerpt, error, created_at, resolved) "
                        "VALUES ('ingest', ?, 'parse_failed', ?, 0)",
                        (excerpt, now_text),
                    )
                    inbox_connection.execute(
                        "UPDATE inbox SET processed = 1, processed_at = ?, "
                        "error = 'parse_failed' WHERE id = ?",
                        (now_text, inbox_id),
                    )
                    continue

                if parsed["kind"] == "not_gas_digest":
                    inbox_connection.execute("DELETE FROM inbox WHERE id = ?", (inbox_id,))
                    continue

                category = classify(gas_connection, parsed, settings)
                if category == "not_gas":
                    inbox_connection.execute("DELETE FROM inbox WHERE id = ?", (inbox_id,))
                    continue

                occurred = parse_timestamp(notified_at)
                txn_date = occurred.astimezone(settings.timezone).date().isoformat()
                merchant_normalized = normalize_merchant(parsed["merchant_raw"])
                transaction_dedupe = hashlib.sha256(
                    f"{inbox_dedupe}\0{parsed['kind']}\0{parsed['amount_cents']}".encode()
                ).hexdigest()

                status = "pending"
                settle_at = None
                if parsed["kind"] == "purchase":
                    settle_at = iso_utc(occurred + timedelta(minutes=settings.holds.settle_minutes))

                cursor = gas_connection.execute(
                    "INSERT INTO transactions "
                    "(source, kind, status, txn_date, occurred_at, amount_cents, merchant_raw, "
                    "merchant_normalized, merchant_truncated, category, category_locked, "
                    "bank_category_hint, dedupe_key, inbox_id, settle_at, created_at, updated_at) "
                    "VALUES ('ingest', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(dedupe_key) DO NOTHING",
                    (
                        parsed["kind"],
                        status,
                        txn_date,
                        iso_utc(occurred),
                        parsed["amount_cents"],
                        parsed["merchant_raw"],
                        merchant_normalized,
                        int(parsed["merchant_truncated"]),
                        category,
                        parsed.get("hint"),
                        transaction_dedupe,
                        inbox_id,
                        settle_at,
                        now_text,
                        now_text,
                    ),
                )
                if cursor.rowcount:
                    processed_count += 1
                inbox_connection.execute(
                    "UPDATE inbox SET processed = 1, processed_at = ?, error = NULL WHERE id = ?",
                    (now_text, inbox_id),
                )
            except (ValueError, OverflowError, sqlite3.Error) as error:
                excerpt = body[:160].replace("\n", " ")
                gas_connection.execute(
                    "INSERT INTO parse_failures (source, excerpt, error, created_at, resolved) "
                    "VALUES ('ingest', ?, ?, ?, 0)",
                    (excerpt, str(error)[:200], now_text),
                )
                inbox_connection.execute(
                    "UPDATE inbox SET processed = 1, processed_at = ?, error = ? WHERE id = ?",
                    (now_text, "processing_error", inbox_id),
                )

        reevaluate_holds(gas_connection, settings, now)
        update_worker_heartbeat(gas_connection, now_text)

        inbox_cutoff = iso_utc(now - timedelta(days=settings.worker.inbox_retention_days))
        inbox_connection.execute(
            "DELETE FROM inbox WHERE processed = 1 "
            "AND processed_at IS NOT NULL AND processed_at < ?",
            (inbox_cutoff,),
        )
        failure_cutoff = iso_utc(now - timedelta(days=settings.worker.parse_failure_retention_days))
        gas_connection.execute("DELETE FROM parse_failures WHERE created_at < ?", (failure_cutoff,))

        gas_connection.commit()
        inbox_connection.commit()
    finally:
        gas_connection.close()
        inbox_connection.close()
        engine.dispose()

    return processed_count


def run_worker(settings: Settings | None = None) -> None:
    settings = settings or load_settings()
    from time import sleep

    while True:
        process_once(settings)
        sleep(settings.worker.poll_interval_seconds)
