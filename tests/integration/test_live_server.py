"""The real ASGI app behind a real server, over HTTP: status codes, auth guards, streaming and lifecycle."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from tests.support import Server, free_port

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def server(tmp_path):
    running = Server(tmp_path / "state.sqlite3")
    yield running
    if running.process.poll() is None:
        running.stop(kill=True)


def test_status_codes(server):
    assert server.http.get("/health").status_code == 200
    assert server.http.get("/api/v1/nothing").status_code == 404
    assert server.post("/intelligence/analyze", json={"competitor_sku": "NOPE"}).status_code == 404
    assert server.post("/intelligence/analyze", json={}).status_code == 422
    assert server.post("/intelligence/analyze", json={"competitor_sku": "APX-AURA-99"}).status_code == 200


def test_demo_mode_refuses_forwarded_and_cross_site_requests(server):
    for headers in ({"X-Forwarded-For": "203.0.113.7"}, {"Origin": "https://evil.example"}, {"Host": "evil.example"}):
        assert server.http.get("/api/v1/catalog/internal", headers=headers).status_code == 403, headers


def test_the_stream_arrives_in_steps_and_ends_with_the_result(server):
    url = "/api/v1/intelligence/stream?competitor_sku=ZEN-TV-65-OLED"
    events, arrivals = [], []
    with server.http.stream("GET", url) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        for line in response.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[len("data: ") :]))
                arrivals.append(time.monotonic())
    assert [e["type"] for e in events] == ["step"] * 5 + ["complete"]
    assert [e["data"]["phase"] for e in events[:-1]] == ["PLAN", "EXECUTE", "EXECUTE", "REFLECT", "EXECUTE"]
    assert events[-1]["data"]["competitor_sku"] == "ZEN-TV-65-OLED"
    # The server pauses between steps, so a buffered response would deliver them all at once.
    assert arrivals[-1] - arrivals[0] > 0.1


def test_lifecycle_transitions_survive_a_restart(tmp_path):
    database = tmp_path / "state.sqlite3"
    first = Server(database)
    try:
        action = first.get("/recommendations")["top_actions"][0]
        path = f"/recommendations/{action['workflow_id']}"
        assert first.post(f"{path}/approve", json={}).status_code == 409  # not yet reviewed
        assert first.post(f"{path}/execute", json={"idempotency_key": "key-00000001"}).status_code == 409
        assert first.post(f"{path}/review", json={}).status_code == 200
        assert first.post(f"{path}/review", json={}).status_code == 409
        approve = first.post(f"{path}/approve", json={})
        assert approve.status_code == 200, approve.text
        dry = first.post(f"{path}/execute", json={"idempotency_key": "key-00000001"})
        assert dry.status_code == 200 and dry.json()["dry_run"] is True
        write = first.post(f"{path}/execute", json={"idempotency_key": "key-00000002", "dry_run": False})
        assert write.status_code == 409
    finally:
        first.stop(kill=True)

    second = Server(database)
    try:
        stored = second.get(f"/recommendations/workflow/{action['workflow_id']}")
        assert stored["status"] == "APPROVED"
        assert [d["action"] for d in stored["decisions"]] == ["review", "approve"]
        assert second.get("/audit/verify")["intact"] is True
    finally:
        second.stop()


def test_token_mode_guards_every_api_request(tmp_path):
    """No identity provider is needed to prove that an anonymous or invalid request is refused."""
    port = free_port()
    env = dict(
        os.environ,
        AUTH_MODE="oidc",
        OIDC_ISSUER="https://idp.invalid/",
        OIDC_AUDIENCE="retail-intel",
        OIDC_JWKS_URL="https://idp.invalid/jwks.json",
        OBSERVATION_DB_PATH=str(tmp_path / "state.sqlite3"),
        LOCAL_STORAGE_DIR=str(tmp_path / "payloads"),
        PYTHONPATH=str(ROOT / "src"),
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "retail_intel.api.main:app", "--port", str(port)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30, trust_env=False) as http:
            deadline = time.time() + 60
            while True:
                try:
                    assert http.get("/health").status_code == 200
                    break
                except httpx.TransportError:
                    assert time.time() < deadline and process.poll() is None, "The server did not start"
                    time.sleep(0.2)
            assert "internal_catalog_size" not in http.get("/health").json()  # tenant data stays private
            for method, path in (
                ("GET", "/catalog/internal"),
                ("POST", "/intelligence/analyze"),
                ("PUT", "/fx-rates"),
                ("GET", "/intelligence/stream"),
            ):
                response = http.request(method, f"/api/v1{path}")
                assert response.status_code == 401, (method, path, response.status_code)
                assert response.headers["www-authenticate"] == "Bearer"
            bad = http.get("/api/v1/catalog/internal", headers={"Authorization": "Bearer not-a-token"})
            assert bad.status_code == 401
    finally:
        process.terminate()
        process.wait(timeout=30)
