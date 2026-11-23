"""Run a Gas Tracker service with python -m gastracker."""

import argparse
import os
import signal
import time
from pathlib import Path

import uvicorn

from gastracker.config import load_settings


def run_web() -> None:
    settings = load_settings()
    uvicorn.run(
        "gastracker.main:create_app",
        factory=True,
        host=settings.web_host,
        port=settings.web_port,
        log_level=settings.log_level.lower(),
    )


def run_ingest() -> None:
    """Skeleton listener; hardened ingest is implemented in a later step."""
    settings = load_settings()
    uvicorn.run(
        "gastracker.main:create_app",
        factory=True,
        host=os.environ.get("INGEST_HOST", "127.0.0.1"),
        port=int(os.environ.get("INGEST_PORT", "8765")),
        log_level=settings.log_level.lower(),
    )


def run_worker() -> None:
    """Skeleton worker; inbox processing is implemented in a later step."""
    stopped = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    ready = Path("/tmp/worker.ready")
    ready.touch()
    while not stopped:
        time.sleep(1)
    ready.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("service", nargs="?", default="web", choices=("web", "ingest", "worker"))
    args = parser.parse_args()

    if args.service == "ingest":
        run_ingest()
    elif args.service == "worker":
        run_worker()
    else:
        run_web()


if __name__ == "__main__":
    main()
