"""Collection worker, partner feed contract, product master import and their link to the analysis."""

import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from retail_intel.api.main import app
from retail_intel.collection.cron import is_due, parse_cron
from retail_intel.collection.partner_feed import FeedError, PartnerFeedAdapter, check_feed_config
from retail_intel.collection.runs import CollectionError, CollectionService, RunStatus
from retail_intel.core.config import settings
from retail_intel.data_engineering.dataset_generator import generate_gtin14
from retail_intel.domain.sources import CompetitorSource, ComplianceError, FeedConfig, SourcePolicy, SourceType

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
PAGES = {None: "partner_feed_page1.json", "page-2": "partner_feed_page2.json"}
# A little after the real time, so that runs queued through the API are due for the test clock.
START = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=5)


def _page(cursor):
    return (ROOT / "tests" / "fixtures" / PAGES[cursor]).read_bytes()


class Feed:
    """Recorded fixtures behind an httpx transport. `script` replaces the next answers."""

    def __init__(self):
        self.requests, self.script = [], []

    def __call__(self, request):
        self.requests.append(request)
        if self.script:
            answer = self.script.pop(0)
            if isinstance(answer, Exception):
                raise answer
            if answer is not None:
                return answer
        return httpx.Response(200, content=_page(request.url.params.get("cursor")))


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


def _source(url="https://feed.partner.example/v1/listings", **changes):
    policy = changes.pop("policy", SourcePolicy(permitted=True, basis="Partner agreement 2026-11"))
    return CompetitorSource(
        **{
            "source_id": "partner",
            "competitor_id": "COMP-PARTNER",
            "merchant": "Partner Shop",
            "country": "US",
            "currency": "USD",
            "source_type": SourceType.PARTNER_FEED,
            "policy": policy,
            "feed": FeedConfig(url=url, token_env="FEED_TOKEN_DEMO_PARTNER"),
            **changes,
        }
    )


@pytest.fixture
def setup(test_client, monkeypatch):
    monkeypatch.setattr(settings, "feed_allowed_hosts", "feed.partner.example,127.0.0.1")
    monkeypatch.setenv("FEED_TOKEN_DEMO_PARTNER", "test-token")
    state, feed, clock = app.state.tenants["demo"], Feed(), Clock()
    service = CollectionService(state, PartnerFeedAdapter(httpx.MockTransport(feed), resolve=lambda f: None), clock)
    state.source_registry.upsert(_source())
    return test_client, state, service, feed, clock


# ---- contract and incremental collection ---------------------------------------------------------------------


def test_on_demand_collection_reads_all_pages_with_provenance_and_quarantine(setup):
    client, state, service, feed, _ = setup
    queued = client.post("/api/v1/sources/partner/runs").json()
    assert queued["status"] == "QUEUED"
    run = service.work_once("w1")
    assert (run.status, run.pages, run.rows, run.rows_rejected, run.rows_quarantined) == (
        RunStatus.SUCCEEDED,
        2,
        5,
        1,
        1,
    )
    assert run.listings_added == 3 and run.listings_not_comparable == ["P-EUR"]

    first, second = feed.requests
    assert first.headers["authorization"] == "Bearer test-token"
    assert dict(first.url.params) == {"limit": "100"} and second.url.params["cursor"] == "page-2"

    [obs] = client.get("/api/v1/observations/history?kind=price&listing_id=P-COFFEE").json()
    prov = obs["provenance"]
    assert (prov["collection_method"], prov["run_id"], prov["source_url"]) == (
        "PARTNER_FEED",
        run.run_id,
        "https://feed.partner.example/v1/listings",
    )
    assert state.observations.get_evidence(prov["evidence_uri"].rsplit("/", 1)[1]) == _page(None)
    assert prov["payload_hash"] == prov["evidence_uri"].rsplit("/", 1)[1]
    assert client.get("/api/v1/observations/history?kind=price&listing_id=P-HOSTILE").json() == []
    assert client.get(f"/api/v1/collection/runs/{run.run_id}").json()["status"] == "SUCCEEDED"
    assert client.get("/api/v1/audit/verify").json()["intact"] is True


def test_collected_listings_reach_the_analysis_that_the_api_uses(setup):
    client, _, service, _, _ = setup
    client.post("/api/v1/sources/partner/runs")
    service.work_once("w1")
    catalog = {c["competitor_sku"]: c for c in client.get("/api/v1/catalog/competitor").json()}
    coffee = catalog["P-COFFEE"]
    assert (coffee["effective_price"], coffee["list_price"], coffee["competitor_name"]) == (
        13.49,
        15.99,
        "Partner Shop",
    )
    assert "P-HOSTILE" not in catalog
    # No FX table: the EUR listing is visible, and has no price rather than a one-to-one conversion.
    assert catalog["P-EUR"]["effective_price"] is None and "FX_RATE_MISSING" in catalog["P-EUR"]["price"]["flags"]
    data = client.post("/api/v1/intelligence/analyze", json={"competitor_sku": "P-COFFEE"}).json()
    assert data["competitor_effective_price"] == 13.49 and data["match_decision"]["competitor_listing_id"] == "P-COFFEE"
    assert data["content_flags"] == []


def test_a_second_run_is_incremental_and_counts_duplicates(setup):
    client, _, service, feed, _ = setup
    service.enqueue("partner", "t")
    first = service.work_once("w1")
    service.enqueue("partner", "t")
    second = service.work_once("w1")
    assert feed.requests[2].url.params["updated_since"] == "2026-11-28T11:00:00Z"
    assert second.observations_stored == 0 and second.observations_duplicate == first.observations_stored
    assert (second.listings_added, second.listings_updated) == (0, 0)

    changed = json.loads(_page(None))
    changed["listings"][0].update(price="12.00", observed_at="2026-11-29T09:00:00Z")
    changed["next_cursor"] = None
    feed.script = [httpx.Response(200, json=changed)]
    service.enqueue("partner", "t")
    third = service.work_once("w1")
    assert third.listings_updated == 1
    assert len(client.get("/api/v1/observations/history?kind=price&listing_id=P-COFFEE").json()) == 2
    catalog = client.get("/api/v1/catalog/competitor").json()
    assert next(c for c in catalog if c["competitor_sku"] == "P-COFFEE")["effective_price"] == 12.0


def test_one_active_run_per_source(setup):
    _, _, service, _, _ = setup
    assert service.enqueue("partner", "a").run_id == service.enqueue("partner", "b").run_id


def test_a_sku_that_the_analysis_refuses_is_rejected_with_a_reason(setup):
    client, _, service, feed, _ = setup
    page = json.loads(_page(None))
    page["listings"][0]["competitor_sku"] = "P COFFEE/1"
    page["next_cursor"] = None
    feed.script = [httpx.Response(200, json=page)]
    client.post("/api/v1/sources/partner/runs")
    run = service.work_once("w1")
    assert run.status == RunStatus.SUCCEEDED and run.rows_rejected == 1
    [reason] = client.get(f"/api/v1/collection/runs/{run.run_id}").json()["rejections"]
    assert reason.startswith("page 1 row 1: competitor_sku must")
    assert "P COFFEE/1" not in {c["competitor_sku"] for c in client.get("/api/v1/catalog/competitor").json()}


def test_a_file_import_reports_a_refused_sku_and_stores_nothing_for_it(setup):
    client, _, _, _, _ = setup
    rows = [{"competitor_sku": "ACME 1", "title": "T", "price": "10", "currency": "USD"}]
    summary = client.post("/api/v1/imports?source_id=partner&fmt=json", content=json.dumps(rows)).json()
    assert summary["observations_stored"] == 0
    [rejected] = summary["rejected"]
    assert rejected["row"] == 1 and rejected["reason"].startswith("competitor_sku must")
    assert client.post("/api/v1/intelligence/analyze", json={"competitor_sku": "ACME 1"}).status_code == 404


# ---- permission ----------------------------------------------------------------------------------------------


def test_revoked_or_missing_permission_stops_collection(setup):
    client, state, service, feed, _ = setup
    service.enqueue("partner", "t")
    state.source_registry.revoke("partner")
    run = service.work_once("w1")
    assert run.status == RunStatus.DEAD_LETTER and "revoked" in run.error and feed.requests == []
    assert client.post("/api/v1/sources/partner/runs").status_code == 403
    state.source_registry.upsert(_source(policy=SourcePolicy(permitted=False)))
    assert client.post("/api/v1/sources/partner/runs").status_code == 403
    state.source_registry.upsert(_source(policy=SourcePolicy(permitted=True, basis="b", allowed_actions=[])))
    with pytest.raises(ComplianceError, match="allowed actions"):
        service.enqueue("partner", "t")


def test_revocation_during_a_request_keeps_nothing(setup):
    _, state, service, feed, _ = setup

    def revoke_then_answer(request):
        state.source_registry.revoke("partner")
        return httpx.Response(200, content=_page(None))

    service.adapter = PartnerFeedAdapter(httpx.MockTransport(revoke_then_answer), resolve=lambda f: None)
    service.enqueue("partner", "t")
    run = service.work_once("w1")
    assert (run.status, run.pages, run.observations_stored) == (RunStatus.DEAD_LETTER, 0, 0)


@pytest.mark.parametrize("source_type", [SourceType.PUBLIC_WEB, SourceType.OFFICIAL_API, SourceType.MANUAL_UPLOAD])
def test_unsupported_source_types_are_never_collected(setup, source_type):
    _, state, service, feed, _ = setup
    state.source_registry.upsert(_source(source_type=source_type))
    with pytest.raises(CollectionError, match="PARTNER_FEED"):
        service.enqueue("partner", "t")
    assert feed.requests == []


def test_rate_limit_delays_the_run_without_a_failure(setup):
    _, state, service, feed, clock = setup
    state.source_registry.upsert(_source(policy=SourcePolicy(permitted=True, basis="b", rate_limit_per_minute=1)))
    service.enqueue("partner", "t")
    run = service.work_once("w1")
    assert (run.status, run.pages, run.failures, len(feed.requests)) == (RunStatus.WAITING, 1, 0, 1)
    assert run.not_before == START + timedelta(seconds=60)
    assert service.work_once("w1") is None
    clock.advance(seconds=60)
    run = service.work_once("w1")
    assert (run.status, run.pages, len(feed.requests)) == (RunStatus.SUCCEEDED, 2, 2)


# ---- failures, retry, dead letter, cancel, lease -------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(500),
        httpx.Response(429, headers={"retry-after": "5"}),
        httpx.ConnectError("down"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_transient_failures_retry_from_the_failed_page(setup, failure):
    _, _, service, feed, clock = setup
    feed.script = [None, failure]
    service.enqueue("partner", "t")
    run = service.work_once("w1")
    assert (run.status, run.failures, run.pages, run.cursor) == (RunStatus.WAITING, 1, 1, "page-2")
    assert run.not_before == START + timedelta(seconds=30)
    clock.advance(seconds=30)
    assert service.work_once("w1").status == RunStatus.SUCCEEDED
    assert feed.requests[-1].url.params["cursor"] == "page-2"


def test_repeated_failures_dead_letter_then_retry(setup):
    client, _, service, feed, clock = setup
    feed.script = [httpx.Response(503)] * 4
    queued = service.enqueue("partner", "t")
    waits = []
    for _ in range(4):
        run = service.work_once("w1")
        waits.append((run.not_before - clock.now).total_seconds() if run.status == RunStatus.WAITING else None)
        clock.advance(hours=1)
    assert waits == [30, 60, 120, None] and run.status == RunStatus.DEAD_LETTER and "503" in run.error
    assert service.cursors.get("partner").watermark is None
    assert [r["run_id"] for r in client.get("/api/v1/collection/runs?status=DEAD_LETTER").json()] == [queued.run_id]
    retried = client.post(f"/api/v1/collection/runs/{queued.run_id}/retry").json()
    assert retried["status"] == "QUEUED" and retried["run_id"] != queued.run_id


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401),
        httpx.Response(302, headers={"location": "https://evil.test/"}),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"schema_version": "2", "listings": []}),
        httpx.Response(200, json={"schema_version": "1", "listings": [], "extra": 1}),
        httpx.Response(200, content=b" " * (5 * 1024 * 1024 + 1)),
    ],
)
def test_permanent_failures_dead_letter_at_once(setup, answer):
    _, _, service, feed, _ = setup
    feed.script = [answer]
    service.enqueue("partner", "t")
    run = service.work_once("w1")
    assert (run.status, run.failures, len(feed.requests)) == (RunStatus.DEAD_LETTER, 1, 1)


def test_endless_pagination_is_stopped(setup):
    _, _, service, feed, _ = setup
    looping = httpx.Response(200, json={"schema_version": "1", "listings": [], "next_cursor": "same"})
    feed.script = [looping, looping, looping]
    service.enqueue("partner", "t")
    run = service.work_once("w1")
    assert run.status == RunStatus.DEAD_LETTER and "pagination" in run.error and run.pages == 2


def test_cancel_queued_and_running_runs(setup):
    client, _, service, feed, _ = setup
    run = service.enqueue("partner", "t")
    res = client.post(f"/api/v1/collection/runs/{run.run_id}/cancel")
    assert res.json()["status"] == "CANCELLED" and service.work_once("w1") is None
    assert client.post(f"/api/v1/collection/runs/{run.run_id}/cancel").status_code == 409

    second = service.enqueue("partner", "t")

    def cancel_during_request(request):
        service.cancel(second.run_id, "analyst")
        return httpx.Response(200, content=_page(None))

    service.adapter = PartnerFeedAdapter(httpx.MockTransport(cancel_during_request), resolve=lambda f: None)
    done = service.work_once("w1")
    assert (done.status, done.pages) == (RunStatus.CANCELLED, 1)


def test_an_expired_lease_is_taken_over_and_the_old_worker_writes_nothing(setup):
    _, _, service, _, clock = setup
    service.enqueue("partner", "t")
    first = service._claim("dead")
    assert service.work_once("other") is None
    clock.advance(seconds=settings.collection_lease_seconds)
    done = service.work_once("other")
    assert (done.status, done.failures) == (RunStatus.SUCCEEDED, 1)
    assert service._page(first.run_id, "dead") is False


# ---- scheduler -----------------------------------------------------------------------------------------------


def test_scheduler_queues_each_due_time_once(setup):
    _, state, service, _, clock = setup
    state.source_registry.upsert(_source(schedule_cron="*/15 * * * *"))
    clock.now = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)  # a quarter hour
    assert service.schedule_due() == []  # first sight starts the schedule
    clock.advance(minutes=14)
    assert service.schedule_due() == []
    clock.advance(minutes=1)
    [run] = service.schedule_due()
    assert (run.trigger, service.schedule_due()) == ("schedule", [])
    assert service.work_once("w1").status == RunStatus.SUCCEEDED
    clock.advance(hours=5)
    assert len(service.schedule_due()) == 1  # missed times give one run


@pytest.mark.parametrize(
    "expression, after, now, due",
    [
        ("0 9 * * *", "2026-11-29T08:00", "2026-11-29T09:00", True),
        ("0 9 * * *", "2026-11-29T09:00", "2026-11-29T23:59", False),
        ("30 6 * * 1", "2026-11-29T00:00", "2026-11-30T06:30", True),  # a Monday
        ("30 6 * * 7", "2026-11-29T00:00", "2026-11-29T06:30", True),  # 7 is Sunday
        ("0 0 1 * 1", "2026-11-30T12:00", "2026-12-01T00:00", True),  # day OR weekday
        ("5-10/5 1,2 * 12 *", "2026-11-29T00:00", "2026-11-29T01:05", False),
    ],
)
def test_cron(expression, after, now, due):
    def parse(text):
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)

    assert is_due(expression, parse(after), parse(now)) is due


@pytest.mark.parametrize("expression", ["", "* * * *", "61 * * * *", "*/0 * * * *", "a * * * *", "5-1 * * * *"])
def test_invalid_cron_is_refused(setup, expression):
    client = setup[0]
    with pytest.raises(ValueError):
        parse_cron(expression)
    if expression:
        body = _source(schedule_cron=expression).model_dump(mode="json")
        assert client.put("/api/v1/sources/partner", json=body).status_code == 422


# ---- feed configuration safety --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, token_env",
    [
        ("http://feed.partner.example/v1", None),
        ("https://evil.test/v1", None),
        ("https://user:pw@feed.partner.example/v1", None),
        ("https://feed.partner.example/v1?key=1", None),
        ("https://feed.partner.example/v1", "GEMINI_API_KEY"),
        ("https://feed.partner.example/v1", "FEED_TOKEN_ACME_PARTNER"),
    ],
)
def test_unsafe_feed_configuration_is_refused(setup, url, token_env):
    body = _source().model_dump(mode="json")
    body["feed"] = {"url": url, "token_env": token_env}
    assert setup[0].put("/api/v1/sources/partner", json=body).status_code == 422


def test_private_addresses_and_local_http_in_production_are_refused(monkeypatch):
    monkeypatch.setattr(settings, "feed_allowed_hosts", "localhost,127.0.0.1")
    with pytest.raises(FeedError, match="not public"):
        PartnerFeedAdapter().fetch(FeedConfig(url="https://localhost/v1"), "demo", None, None)
    monkeypatch.setattr(settings, "feed_allow_local_http", True)
    check_feed_config(FeedConfig(url="http://127.0.0.1:9/v1"), "demo")
    monkeypatch.setattr(settings, "app_env", "production")
    with pytest.raises(FeedError, match="https"):
        check_feed_config(FeedConfig(url="http://127.0.0.1:9/v1"), "demo")


# ---- real worker process against a controlled test endpoint ----------------------------------------------------


class Endpoint(BaseHTTPRequestHandler):
    def do_GET(self):
        query = parse_qs(urlsplit(self.path).query)
        if self.headers.get("authorization") != "Bearer test-token":
            self.send_response(401)
            self.end_headers()
            return
        body = _page(query.get("cursor", [None])[0])
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_worker_process_collects_from_an_http_endpoint(tmp_path):
    from retail_intel.domain.store import ObservationStore

    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        database = tmp_path / "state.sqlite3"
        store = ObservationStore(str(database))
        sources = store.documents("source", CompetitorSource)
        sources["partner"] = _source(f"http://127.0.0.1:{server.server_port}/feed")
        from retail_intel.collection.runs import CollectionRun

        now = datetime.now(timezone.utc)
        store.documents("collection_run", CollectionRun)["run_1"] = CollectionRun(
            run_id="run_1", source_id="partner", trigger="manual", requested_by="t", created_at=now, not_before=now
        )
        env = dict(
            os.environ,
            OBSERVATION_DB_PATH=str(database),
            TENANT_ID="demo",
            ADDITIONAL_TENANT_IDS="",
            APP_ENV="development",
            FEED_ALLOWED_HOSTS="127.0.0.1",
            FEED_ALLOW_LOCAL_HTTP="true",
            FEED_TOKEN_DEMO_PARTNER="test-token",
            LOCAL_STORAGE_DIR=str(tmp_path / "files"),
        )
        done = subprocess.run(
            [sys.executable, "scripts/run_worker.py", "--once"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert done.returncode == 0, done.stderr[-2000:]
        run = store.documents("collection_run", CollectionRun)["run_1"]
        assert (run.status, run.pages, run.listings_added) == (RunStatus.SUCCEEDED, 2, 3), run.error
    finally:
        server.shutdown()


# ---- manual import and product master --------------------------------------------------------------------------


def test_file_import_reaches_the_analysis(setup):
    client = setup[0]
    csv = b"competitor_sku,title,price,currency\nUP-1,VoltMaster 20V Drill,99.00,USD\n"
    res = client.post("/api/v1/imports?source_id=partner&fmt=csv", content=csv).json()
    assert res["catalog"]["added"] == 1
    assert client.post("/api/v1/intelligence/analyze", json={"competitor_sku": "UP-1"}).status_code == 200


@pytest.mark.parametrize("price", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_prices_are_rejected(setup, price):
    client = setup[0]
    csv = f"competitor_sku,title,price,currency\nUP-2,Drill,{price},USD\n".encode()
    res = client.post("/api/v1/imports?source_id=partner&fmt=csv", content=csv).json()
    assert len(res["rejected"]) == 1 and res["observations_stored"] == 0
    assert client.get("/api/v1/catalog/competitor").status_code == 200


def test_another_competitor_cannot_take_over_a_listing_id(setup):
    client = setup[0]
    csv = b"competitor_sku,title,price,currency\nZEN-TV-65-OLED,Fake,1.00,USD\n"
    res = client.post("/api/v1/imports?source_id=partner&fmt=csv", content=csv).json()
    assert res["catalog"]["skipped_conflict"] == ["ZEN-TV-65-OLED"]


PRODUCT = {
    "sku": "NEW-1",
    "title": "New Drill",
    "brand": "VoltMaster",
    "current_price": 80.0,
    "cost_of_goods": 40.0,
    "gtin": generate_gtin14(77),
}


def _import(client, products, **options):
    return client.post("/api/v1/catalog/internal/import", json={"products": products, **options})


def test_product_import_dry_run_then_apply_and_reconcile(setup):
    client = setup[0]
    before = client.get("/api/v1/catalog/internal").json()
    changed = {"sku": "INT-EL-002", "title": before[1]["title"], "brand": before[1]["brand"], "current_price": 1500.0}
    dry = _import(client, [PRODUCT, changed]).json()
    assert dry["dry_run"] and dry["created"] == ["NEW-1"] and dry["updated"] == {"INT-EL-002": ["current_price"]}
    assert client.get("/api/v1/catalog/internal").json() == before

    done = _import(client, [PRODUCT, changed], dry_run=False).json()
    assert done["total_after"] == len(before) + 1
    after = {p["sku"]: p for p in client.get("/api/v1/catalog/internal").json()}
    assert after["INT-EL-002"]["current_price"] == 1500.0
    assert after["INT-EL-002"]["cost_of_goods"] == before[1]["cost_of_goods"]  # upsert keeps other fields
    assert "NEW-1" in app.state.tenants["demo"].feature_store.cached_features
    data = client.post("/api/v1/intelligence/analyze", json={"competitor_sku": "ZEN-TV-65-OLED"}).json()
    assert data["internal_price"] in (None, 1500.0)
    assert _import(client, [PRODUCT], dry_run=False).json()["unchanged"] == ["NEW-1"]

    replaced = _import(client, [PRODUCT], mode="replace", dry_run=False).json()
    assert replaced["total_after"] == 1 and len(replaced["removed"]) == len(before)
    assert client.get("/api/v1/audit/verify").json()["intact"] is True


@pytest.mark.parametrize(
    "products",
    [
        [],
        [{**PRODUCT, "current_price": 0}],
        [{**PRODUCT, "gtin": "123"}],
        [{**PRODUCT, "sku": "../x"}],
        [{**PRODUCT, "currency": "EUR"}],
        [{**PRODUCT, "unknown": 1}],
        [PRODUCT, PRODUCT],
        [PRODUCT, {**PRODUCT, "sku": "NEW-2"}],
        [PRODUCT, {**PRODUCT, "sku": "NEW-2", "gtin": "", "brand": ""}],
    ],
)
def test_an_invalid_product_import_changes_nothing(setup, products):
    client = setup[0]
    before = client.get("/api/v1/catalog/internal").json()
    assert _import(client, products, dry_run=False).status_code == 422
    assert client.get("/api/v1/catalog/internal").json() == before
