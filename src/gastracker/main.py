"""FastAPI application factory."""

from collections.abc import Generator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from gastracker.config import load_settings
from gastracker.dashboard import build_dashboard_data, empty_dashboard_data
from gastracker.db import create_database_engine
from gastracker.ingest import create_ingest_app as create_hardened_ingest_app
from gastracker.transactions import (
    TransactionPage,
    build_transaction_page,
    get_transaction_detail,
)

PACKAGE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")


def get_db_session(request: Request) -> Generator[Session, None, None]:
    session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


def create_app() -> FastAPI:
    settings = load_settings()
    engine = create_database_engine(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(title=settings.name, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    app.mount(
        "/static",
        StaticFiles(directory=PACKAGE_DIR / "static"),
        name="static",
    )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "timezone": settings.timezone.key}

    @app.get("/", name="dashboard")
    def dashboard(request: Request):
        now = datetime.now(UTC)
        with request.app.state.session_factory() as session:
            try:
                dashboard_data = build_dashboard_data(session, now, settings.timezone)
            except SQLAlchemyError:
                dashboard_data = empty_dashboard_data(now, settings.timezone)
        synthetic_mode = settings.database_path.name.startswith("dev-")
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "app_name": settings.name,
                "dashboard": dashboard_data,
                "synthetic_mode": synthetic_mode,
            },
        )

    @app.get("/transactions", name="transactions")
    def transactions(
        request: Request,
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
    ):
        if page < 1:
            page = 1
        if per_page < 1:
            per_page = 20
        if per_page > 100:
            per_page = 100

        for date_value in (date_from, date_to):
            if date_value:
                try:
                    datetime.strptime(date_value, "%Y-%m-%d")
                except ValueError:
                    raise HTTPException(status_code=400, detail="Invalid date") from None

        with request.app.state.session_factory() as session:
            try:
                transaction_page = build_transaction_page(
                    session,
                    q=q,
                    status=status,
                    kind=kind,
                    category=category,
                    source=source,
                    date_from=date_from,
                    date_to=date_to,
                    sort=sort,
                    direction=direction,
                    page=page,
                    per_page=per_page,
                )
            except SQLAlchemyError:
                transaction_page = TransactionPage(items=(), total=0, page=1, per_page=per_page)

        synthetic_mode = settings.database_path.name.startswith("dev-")
        return templates.TemplateResponse(
            request=request,
            name="transactions.html",
            context={
                "app_name": settings.name,
                "synthetic_mode": synthetic_mode,
                "transaction_page": transaction_page,
                "filters": {
                    "q": q,
                    "status": status,
                    "kind": kind,
                    "category": category,
                    "source": source,
                    "date_from": date_from,
                    "date_to": date_to,
                    "sort": sort,
                    "direction": direction,
                },
            },
        )

    @app.get("/transactions/{transaction_id}", name="transaction_detail")
    def transaction_detail(request: Request, transaction_id: int):
        with request.app.state.session_factory() as session:
            try:
                transaction = get_transaction_detail(session, transaction_id)
            except SQLAlchemyError:
                transaction = None

        if transaction is None:
            raise HTTPException(status_code=404, detail="Transaction not found")

        synthetic_mode = settings.database_path.name.startswith("dev-")
        return templates.TemplateResponse(
            request=request,
            name="transaction_detail.html",
            context={
                "app_name": settings.name,
                "synthetic_mode": synthetic_mode,
                "transaction": transaction,
            },
        )

    @app.post("/transactions/{transaction_id}/decision", name="transaction_decision")
    def transaction_decision(
        request: Request,
        transaction_id: int,
        decision: str = Form(...),
    ):
        if decision not in {"approve", "deny"}:
            raise HTTPException(status_code=400, detail="Invalid decision")

        now_text = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        with request.app.state.session_factory() as session:
            row = session.execute(
                text("SELECT status, kind FROM transactions WHERE id = :id"),
                {"id": transaction_id},
            ).first()
            if row is None:
                raise HTTPException(status_code=404, detail="Transaction not found")
            if str(row[0]) != "review":
                raise HTTPException(
                    status_code=409, detail="Only review transactions can be resolved"
                )

            category = "gas" if decision == "approve" else "not_gas"
            session.execute(
                text(
                    "UPDATE transactions "
                    "SET status = 'counted', category = :category, category_locked = 1, "
                    "updated_at = :updated_at WHERE id = :id AND status = 'review'"
                ),
                {"category": category, "updated_at": now_text, "id": transaction_id},
            )
            session.commit()

        return RedirectResponse(url=f"/transactions/{transaction_id}", status_code=303)

    return app


def create_ingest_app() -> FastAPI:
    return create_hardened_ingest_app()
