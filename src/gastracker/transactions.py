"""Transaction list and detail queries for the LAN-only web service."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text


@dataclass(frozen=True)
class TransactionSummary:
    id: int
    txn_date: str
    occurred_at: str
    merchant: str
    amount_cents: int
    kind: str
    status: str
    category: str
    source: str
    estimated_litres_ml: int


@dataclass(frozen=True)
class TransactionDetail:
    id: int
    txn_date: str
    occurred_at: str
    merchant_raw: str
    merchant_normalized: str
    merchant_truncated: int
    amount_cents: int
    kind: str
    status: str
    category: str
    category_locked: int
    source: str
    bank_category_hint: str | None
    settle_at: str | None
    notes: str | None
    price_per_litre_milli: int | None
    price_source: str | None
    litres_ml_override: int | None
    estimated_litres_ml: int
    linked_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class TransactionPage:
    items: tuple[TransactionSummary, ...]
    total: int
    page: int
    per_page: int

    @property
    def page_count(self) -> int:
        return max(1, (self.total + self.per_page - 1) // self.per_page)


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


def _safe_page(value: int, per_page: int) -> int:
    return max(1, value)


def build_transaction_page(
    connection,
    *,
    q: str = "",
    status: str = "",
    kind: str = "",
    category: str = "",
    source: str = "",
    date_from: str = "",
    date_to: str = "",
    sort: str = "occurred_at",
    direction: str = "desc",
    page: int = 1,
    per_page: int = 20,
) -> TransactionPage:
    """Build a filtered, sortable, paginated transaction page from gas.db only."""

    per_page = min(100, max(1, per_page))
    page = _safe_page(page, per_page)
    direction = "asc" if direction.lower() == "asc" else "desc"

    sort_columns = {
        "occurred_at": "t.occurred_at",
        "txn_date": "t.txn_date",
        "amount": "t.amount_cents",
        "merchant": "t.merchant_normalized",
        "status": "t.status",
        "category": "t.category",
        "source": "t.source",
    }
    order_column = sort_columns.get(sort, sort_columns["occurred_at"])

    clauses: list[str] = []
    params: dict[str, object] = {}
    if q.strip():
        clauses.append(
            "(LOWER(t.merchant_raw) LIKE LOWER(:q) "
            "OR LOWER(t.merchant_normalized) LIKE LOWER(:q) "
            "OR LOWER(COALESCE(t.notes, '')) LIKE LOWER(:q))"
        )
        params["q"] = f"%{q.strip()}%"
    if status in {"pending", "counted", "voided", "review"}:
        clauses.append("t.status = :status")
        params["status"] = status
    if kind in {"purchase", "credit"}:
        clauses.append("t.kind = :kind")
        params["kind"] = kind
    if category in {"gas", "not_gas", "needs_review"}:
        clauses.append("t.category = :category")
        params["category"] = category
    if source in {"ingest", "manual", "csv"}:
        clauses.append("t.source = :source")
        params["source"] = source
    if date_from:
        clauses.append("t.txn_date >= :date_from")
        params["date_from"] = date_from
    if date_to:
        clauses.append("t.txn_date <= :date_to")
        params["date_to"] = date_to

    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    total = int(
        connection.execute(text("SELECT COUNT(*) FROM transactions t" + where), params).scalar_one()
    )

    page_count = max(1, (total + per_page - 1) // per_page)
    page = min(page, page_count)
    offset = (page - 1) * per_page

    rows = connection.execute(
        text(
            "SELECT t.id, t.txn_date, t.occurred_at, t.merchant_raw, "
            "t.amount_cents, t.kind, t.status, t.category, t.source, "
            "t.litres_ml_override, t.price_per_litre_milli "
            "FROM transactions t"
            + where
            + f" ORDER BY {order_column} {direction.upper()}, t.id DESC "
            "LIMIT :limit OFFSET :offset"
        ),
        {**params, "limit": per_page, "offset": offset},
    ).all()

    items = tuple(
        TransactionSummary(
            id=int(row[0]),
            txn_date=str(row[1]),
            occurred_at=str(row[2]),
            merchant=str(row[3]),
            amount_cents=int(row[4]),
            kind=str(row[5]),
            status=str(row[6]),
            category=str(row[7]),
            source=str(row[8]),
            estimated_litres_ml=_estimated_litres_ml(
                connection, str(row[1]), row[9], row[10], int(row[4])
            ),
        )
        for row in rows
    )
    return TransactionPage(items=items, total=total, page=page, per_page=per_page)


def get_transaction_detail(connection, transaction_id: int) -> TransactionDetail | None:
    row = connection.execute(
        text(
            "SELECT id, txn_date, occurred_at, merchant_raw, merchant_normalized, "
            "merchant_truncated, amount_cents, kind, status, category, category_locked, "
            "source, bank_category_hint, settle_at, notes, price_per_litre_milli, "
            "price_source, litres_ml_override "
            "FROM transactions WHERE id = :id"
        ),
        {"id": transaction_id},
    ).first()
    if row is None:
        return None

    linked_ids = tuple(
        int(link_row[0])
        for link_row in connection.execute(
            text(
                "SELECT CASE WHEN from_id = :id THEN to_id ELSE from_id END "
                "FROM transaction_links WHERE from_id = :id OR to_id = :id "
                "ORDER BY id"
            ),
            {"id": transaction_id},
        ).all()
    )

    return TransactionDetail(
        id=int(row[0]),
        txn_date=str(row[1]),
        occurred_at=str(row[2]),
        merchant_raw=str(row[3]),
        merchant_normalized=str(row[4]),
        merchant_truncated=int(row[5]),
        amount_cents=int(row[6]),
        kind=str(row[7]),
        status=str(row[8]),
        category=str(row[9]),
        category_locked=int(row[10]),
        source=str(row[11]),
        bank_category_hint=str(row[12]) if row[12] is not None else None,
        settle_at=str(row[13]) if row[13] is not None else None,
        notes=str(row[14]) if row[14] is not None else None,
        price_per_litre_milli=int(row[15]) if row[15] is not None else None,
        price_source=str(row[16]) if row[16] is not None else None,
        litres_ml_override=int(row[17]) if row[17] is not None else None,
        estimated_litres_ml=_estimated_litres_ml(
            connection, str(row[1]), row[17], row[15], int(row[6])
        ),
        linked_ids=linked_ids,
    )
