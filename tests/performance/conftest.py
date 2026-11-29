"""Collects the measured numbers of a run into reports/benchmarks.json (CI publishes the file)."""

import json
import os
import platform
from pathlib import Path

import pytest

_RESULTS = {}


@pytest.fixture
def record_benchmark():
    def record(name, **values):
        _RESULTS[name] = {k: round(v, 3) if isinstance(v, float) else v for k, v in values.items()}

    return record


def pytest_sessionfinish(session):
    if not _RESULTS:
        return
    path = Path(os.environ.get("BENCHMARK_OUTPUT", "reports/benchmarks.json"))
    path.parent.mkdir(parents=True, exist_ok=True)
    environment = {"python": platform.python_version(), "machine": platform.machine(), "data": "demo"}
    path.write_text(json.dumps({"environment": environment, "results": _RESULTS}, indent=2) + "\n")
