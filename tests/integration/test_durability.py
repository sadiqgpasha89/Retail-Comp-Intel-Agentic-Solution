"""Records in a database file are shared by server processes and survive a restart."""

import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from retail_intel.api.main import check_storage_settings
from retail_intel.core.config import settings
from retail_intel.domain.sources import CompetitorSource, SourcePolicy, SourceType
from retail_intel.domain.store import SCHEMA_VERSION, ObservationStore

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


class Server:
    """A real server process in demo mode."""

    def __init__(self, database):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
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


@pytest.fixture
def start(tmp_path):
    servers = []

    def _start():
        servers.append(Server(tmp_path / "state.sqlite3"))
        return servers[-1]

    yield _start
    for server in servers:
        if server.process.poll() is None:
            server.stop(kill=True)


def _source(source_id):
    return CompetitorSource(
        source_id=source_id,
        competitor_id="c1",
        merchant="M",
        country="US",
        currency="USD",
        source_type=SourceType.MANUAL_UPLOAD,
        policy=SourcePolicy(permitted=True, basis="contract"),
    ).model_dump(mode="json")


CSV = b"competitor_sku,title,price,currency,availability\nC-1,Widget,19.99,USD,in stock\n"
HISTORY = "/observations/history?kind=price&listing_id=C-1"


def test_two_processes_share_records_and_a_restart_keeps_them(start):
    first, second = start(), start()

    # Create through the first process, read through the second
    assert first.http.put("/api/v1/sources/s1", json=_source("s1")).status_code == 200
    assert first.post("/imports?source_id=s1&fmt=csv", content=CSV).status_code == 200
    rid = first.get("/recommendations")["top_actions"][0]["workflow_id"]
    assert first.post(f"/recommendations/{rid}/review", json={}).status_code == 200
    assert first.post("/intelligence/analyze", json={"competitor_sku": "ACT-RUN-AERO10"}).status_code == 200

    assert [s["source_id"] for s in second.get("/sources")] == ["s1"]
    assert len(second.get(HISTORY)) == 1
    assert second.get(f"/recommendations/workflow/{rid}")["status"] == "REVIEWED"
    assert [r["recommendation_id"] for r in second.get("/recommendations/workflow?status=REVIEWED")] == [rid]
    [task] = second.get("/hitl/queue")

    # Change through the second process, read through the first
    resolve = second.post(f"/hitl/resolve/{task['task_id']}", json={"decision": "APPROVE"})
    assert resolve.status_code == 200
    assert second.post(f"/recommendations/{rid}/reject", json={"reason": "test"}).status_code == 200
    assert first.get("/hitl/queue") == []
    assert first.get(f"/recommendations/workflow/{rid}")["status"] == "REJECTED"

    # A new catalog reaches the other process: list, GTIN index, vector index and graph
    assert first.post("/pipelines/generate-dataset", json={"total_datapoints": 200}).status_code == 200
    catalog = first.get("/catalog/internal")
    assert second.get("/catalog/internal") == catalog
    assert second.get("/graph/subgraph") == first.get("/graph/subgraph")
    sku = first.get("/catalog/competitor")[0]["competitor_sku"]
    assert second.post("/intelligence/analyze", json={"competitor_sku": sku}).status_code == 200
    audit = first.get("/audit?limit=2000")

    # Kill both processes (no clean shutdown) and start a new one
    first.stop(kill=True)
    second.stop(kill=True)
    restarted = start()
    assert [s["source_id"] for s in restarted.get("/sources")] == ["s1"]
    assert len(restarted.get(HISTORY)) == 1
    assert restarted.get(f"/recommendations/workflow/{rid}")["status"] == "REJECTED"
    assert restarted.get("/catalog/internal") == catalog
    assert restarted.get("/audit?limit=2000")[: len(audit)] == audit
    assert restarted.get("/audit/verify")["intact"] is True
    assert restarted.post(f"/hitl/resolve/{task['task_id']}", json={"decision": "REJECT"}).status_code == 200


def test_concurrent_writes_from_two_processes_stay_consistent(start):
    servers = [start(), start()]
    ids = [f"s{i}" for i in range(40)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda pair: servers[pair[0] % 2].http.put(f"/api/v1/sources/{pair[1]}", json=_source(pair[1])),
                enumerate(ids),
            )
        )
    assert {r.status_code for r in results} == {200}
    assert len(servers[0].get("/sources")) == 40
    assert servers[1].get("/audit/verify") == {"intact": True, "events": 40}

    # Both processes review the same recommendation at once: exactly one wins
    actions = servers[0].get("/recommendations")["top_actions"]
    for action in actions:
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = sorted(
                pool.map(
                    lambda s: s.post(f"/recommendations/{action['workflow_id']}/review", json={}).status_code, servers
                )
            )
        assert codes == [200, 409]
    assert servers[1].get("/audit/verify")["intact"] is True


@pytest.mark.parametrize("path", ["", ":memory:", "file::memory:?cache=shared"])
def test_production_rejects_ephemeral_storage(monkeypatch, path):
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "observation_db_path", path)
    with pytest.raises(RuntimeError, match="OBSERVATION_DB_PATH"):
        check_storage_settings()


def test_production_accepts_a_database_file(monkeypatch):
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "observation_db_path", "/data/state.sqlite3")
    check_storage_settings()


def test_schema_version_is_upgraded_and_a_newer_database_is_refused(tmp_path):
    path = str(tmp_path / "db.sqlite3")
    ObservationStore(path).close()
    import sqlite3

    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    conn.execute("DROP TABLE document")
    conn.execute("PRAGMA user_version=0")
    conn.close()
    ObservationStore(path).close()  # upgrades the older database
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM document").fetchone()[0] == 0
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(RuntimeError, match="schema"):
        ObservationStore(path)


def test_processes_can_open_a_new_database_at_the_same_time(tmp_path):
    """Workers start together. The switch to WAL mode ignores the busy timeout, so the store retries it."""
    script = (
        "import sys, time\n"
        "from retail_intel.domain.store import ObservationStore\n"
        "for i in range(40):\n"
        "    time.sleep(max(0, float(sys.argv[2]) + i * 0.05 - time.time()))\n"
        "    ObservationStore(f'{sys.argv[1]}/db{i}.sqlite3').close()\n"
    )
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    start_at = str(time.time() + 3)  # all processes open each database at the same moment
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path), start_at],
            cwd=ROOT,
            env=env,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(6)
    ]
    errors = [p.communicate(timeout=120)[1] for p in processes]
    assert [p.returncode for p in processes] == [0] * 6, "".join(errors)[-2000:]


def test_failed_transaction_leaves_no_partial_record(tmp_path):
    store = ObservationStore(str(tmp_path / "db.sqlite3"))
    docs = store.documents("source", CompetitorSource)
    with pytest.raises(ValueError), store.transaction():
        docs["s1"] = CompetitorSource(**_source("s1"))
        raise ValueError("stop")
    assert len(docs) == 0


def test_backup_script_makes_a_restorable_copy(tmp_path):
    database = tmp_path / "state.sqlite3"
    store = ObservationStore(str(database))
    store.documents("source", CompetitorSource)["s1"] = CompetitorSource(**_source("s1"))
    env = dict(os.environ, OBSERVATION_DB_PATH=str(database), TENANT_ID="demo", ADDITIONAL_TENANT_IDS="")
    run = subprocess.run(
        [sys.executable, "scripts/backup_db.py", str(tmp_path / "backups")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr
    [copy] = (tmp_path / "backups").glob("*/state.sqlite3")
    assert list(ObservationStore(str(copy)).documents("source", CompetitorSource)) == ["s1"]
