#!/usr/bin/env python3
"""Collection worker: queues scheduled runs and processes due runs for each tenant.

Usage: python scripts/run_worker.py [--once]
Needs OBSERVATION_DB_PATH (the same database file as the API).
"""

import argparse
import asyncio
import os
import signal
import socket
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from retail_intel.api.main import load_tenant_states  # noqa: E402
from retail_intel.collection.runs import CollectionService  # noqa: E402
from retail_intel.core.config import settings  # noqa: E402
from retail_intel.core.logging import get_logger  # noqa: E402
from retail_intel.domain.store import is_ephemeral  # noqa: E402

logger = get_logger("collection.worker")


def tick(services, worker_id: str, stop: threading.Event) -> int:
    """One pass over all tenants. Returns the number of runs processed."""
    done = 0
    for service in services:
        try:
            service.state.refresh_catalog()
            service.schedule_due()
            while not stop.is_set() and (run := service.work_once(worker_id)):
                done += 1
                logger.info("Run processed", run=run.run_id, status=run.status.value, source=run.source_id)
        except Exception as exc:  # one tenant or a busy database must not stop the worker
            logger.error("Worker pass failed", tenant=service.state.tenant_id, error=type(exc).__name__)
    return done


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="process what is due now, then exit")
    args = parser.parse_args()
    if is_ephemeral(settings.observation_db_path):
        sys.exit("The worker needs OBSERVATION_DB_PATH set to the database file that the API uses")

    states = asyncio.run(load_tenant_states())
    services = [CollectionService(state) for state in states.values()]
    worker_id = f"{socket.gethostname()}-{os.getpid()}"
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    logger.info("Collection worker started", worker=worker_id, tenants=len(services))
    while not stop.is_set():
        tick(services, worker_id, stop)
        if args.once:
            break
        stop.wait(settings.collection_poll_seconds)
    logger.info("Collection worker stopped", worker=worker_id)


if __name__ == "__main__":
    main()
