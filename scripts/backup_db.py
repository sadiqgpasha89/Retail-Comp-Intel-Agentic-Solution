#!/usr/bin/env python3
"""Backs up the database of each tenant. Safe while the application runs.

Usage: python scripts/backup_db.py DESTINATION_DIR
"""

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from retail_intel.api.main import _observation_db_path  # noqa: E402
from retail_intel.core.config import settings  # noqa: E402
from retail_intel.domain.store import ObservationStore, is_ephemeral  # noqa: E402


def main(destination: str) -> None:
    if is_ephemeral(settings.observation_db_path):
        sys.exit("OBSERVATION_DB_PATH is not a file, so there is nothing to back up")
    target = Path(destination) / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    sources = [Path(_observation_db_path(t)) for t in settings.tenant_ids]
    missing = [str(p) for p in sources if not p.is_file()]
    if missing:
        sys.exit(f"No database at: {', '.join(missing)}")
    target.mkdir(parents=True)  # fails instead of overwriting an earlier backup
    for source in sources:
        store = ObservationStore(str(source))
        store.backup(str(target / source.name))
        store.close()
        print(target / source.name)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
