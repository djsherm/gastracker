"""Run a Gas Tracker service with python -m gastracker."""

import argparse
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
    settings = load_settings()
    uvicorn.run(
        "gastracker.main:create_ingest_app",
        factory=True,
        host=settings.ingest.host,
        port=settings.ingest.port,
        log_level=settings.log_level.lower(),
    )


def run_worker() -> None:
    from gastracker.worker import process_once

    stopped = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    settings = load_settings()
    ready = Path("/tmp/worker.ready")
    ready.touch()
    try:
        while not stopped:
            process_once(settings)
            time.sleep(settings.worker.poll_interval_seconds)
    finally:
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
