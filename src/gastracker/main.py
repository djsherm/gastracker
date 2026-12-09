"""FastAPI application factory."""

from fastapi import FastAPI

from gastracker.config import load_settings
from gastracker.ingest import create_ingest_app as create_hardened_ingest_app


def create_app() -> FastAPI:
    settings = load_settings()
    app = FastAPI(title=settings.name)
    app.state.settings = settings

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "timezone": settings.timezone.key}

    return app


def create_ingest_app() -> FastAPI:
    return create_hardened_ingest_app()
