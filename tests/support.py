"""A real server process for the tests that need HTTP, processes and restarts."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """A real server process in demo mode."""

    def __init__(self, database):
        port = free_port()
        env = dict(
            os.environ,
            AUTH_MODE="demo",
            APP_ENV="development",
            TENANT_ID="demo",
            ADDITIONAL_TENANT_IDS="",
            OBSERVATION_DB_PATH=str(database),
            LOCAL_STORAGE_DIR=str(database.parent / "payloads"),
            PYTHONPATH=str(ROOT / "src"),
        )
        self.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "retail_intel.api.main:app", "--port", str(port)],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60, trust_env=False)
        deadline = time.time() + 60
        while time.time() < deadline and self.process.poll() is None:
            try:
                self.http.get("/health").raise_for_status()
                return
            except httpx.TransportError:
                time.sleep(0.2)
        self.stop()
        raise AssertionError("The server did not start")

    def get(self, path):
        res = self.http.get("/api/v1" + path)
        assert res.status_code == 200, (path, res.text)
        return res.json()

    def post(self, path, **kwargs):
        return self.http.post("/api/v1" + path, **kwargs)

    def stop(self, kill=False):
        self.process.kill() if kill else self.process.terminate()
        self.process.wait(timeout=30)
        self.http.close()
