"""FastAPI application factory."""

from collections.abc import Generator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from gastracker.config import load_settings
from gastracker.dashboard import build_dashboard_data, empty_dashboard_data
from gastracker.db import create_database_engine
from gastracker.ingest import create_ingest_app as create_hardened_ingest_app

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

    return app


def create_ingest_app() -> FastAPI:
    return create_hardened_ingest_app()
