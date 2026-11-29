"""Concurrent load against a real server process. Not part of the pull request gate: run with RUN_LOAD=1."""

import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.support import Server

pytestmark = [
    pytest.mark.load,
    pytest.mark.timeout(600),
    pytest.mark.skipif(os.environ.get("RUN_LOAD") != "1", reason="set RUN_LOAD=1 to run the load test"),
]


def test_concurrent_analyses_all_succeed(tmp_path):
    server = Server(tmp_path / "state.sqlite3")
    try:
        skus = [item["competitor_sku"] for item in server.get("/catalog/competitor")]

        def analyze(index):
            t0 = time.perf_counter()
            response = server.post("/intelligence/analyze", json={"competitor_sku": skus[index % len(skus)]})
            return response.status_code, (time.perf_counter() - t0) * 1000

        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(analyze, range(500)))
        elapsed = time.perf_counter() - started
        latencies = sorted(ms for _, ms in results)
        print(f"requests=500 seconds={elapsed:.1f} p50_ms={latencies[249]:.0f} p99_ms={latencies[494]:.0f}")
        assert {code for code, _ in results} == {200}
        assert server.get("/audit/verify")["intact"] is True
    finally:
        server.stop()
