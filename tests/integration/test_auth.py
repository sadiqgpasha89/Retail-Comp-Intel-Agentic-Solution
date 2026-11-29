"""Authentication, role and tenant isolation tests for the API."""

import asyncio
import json
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from retail_intel.api.auth import ROLES, build_authenticator
from retail_intel.api.main import _observation_db_path, app
from retail_intel.core.config import AuthMode, settings
from retail_intel.data_engineering.ingestion.ingestion_pipeline import IngestionPipeline
from retail_intel.domain.sources import CompetitorSource, SourcePolicy, SourceType

pytestmark = pytest.mark.integration

ANY = set(ROLES)
ANALYSTS = ANY - {"viewer"}
APPROVERS = ANALYSTS - {"analyst"}
ADMIN = {"admin"}

# Each API route and the roles that may call it. A new route fails the test below until it is listed here.
ROUTES = {
    ("get", "/api/v1/catalog/internal"): ANY,
    ("get", "/api/v1/catalog/competitor"): ANY,
    ("get", "/api/v1/catalog/competitor/{listing_id}/signals"): ANY,
    ("get", "/api/v1/fx-rates"): ANY,
    ("get", "/api/v1/economics/{sku}"): ANY,
    ("put", "/api/v1/economics/{sku}"): ADMIN,
    ("put", "/api/v1/fx-rates"): ADMIN,
    ("get", "/api/v1/metrics"): ANY,
    ("get", "/api/v1/drift"): ANY,
    ("get", "/api/v1/graph/subgraph"): ANY,
    ("post", "/api/v1/intelligence/analyze"): ANALYSTS,
    ("get", "/api/v1/intelligence/stream"): ANALYSTS,
    ("get", "/api/v1/intelligence/decisions/{decision_id}"): ANY,
    ("get", "/api/v1/hitl/queue"): ANY,
    ("post", "/api/v1/hitl/decision"): ANALYSTS,
    ("post", "/api/v1/hitl/resolve/{task_id}"): ANALYSTS,
    ("post", "/api/v1/pipelines/generate-dataset"): ADMIN,
    ("post", "/api/v1/pipelines/load-realworld"): ADMIN,
    ("post", "/api/v1/pipelines/run-eval"): ADMIN,
    ("post", "/api/v1/pipelines/run-ingest"): ADMIN,
    ("post", "/api/v1/pipelines/run-full-lifecycle"): ADMIN,
    ("get", "/api/v1/chaos/status"): ANY,
    ("post", "/api/v1/chaos/inject"): ADMIN,
    ("post", "/api/v1/chaos/reset"): ADMIN,
    ("get", "/api/v1/recommendations"): ANY,
    ("get", "/api/v1/recommendations/summary"): ANY,
    ("post", "/api/v1/recommendations/orchestrate"): ANALYSTS,
    ("get", "/api/v1/recommendations/workflow"): ANY,
    ("get", "/api/v1/recommendations/workflow/{rec_id}"): ANY,
    ("post", "/api/v1/recommendations/{rec_id}/review"): ANALYSTS,
    # The workflow itself limits approval to approver roles, so that it can audit each denial.
    ("post", "/api/v1/recommendations/{rec_id}/approve"): ANY,
    ("post", "/api/v1/recommendations/{rec_id}/reject"): ANALYSTS,
    ("post", "/api/v1/recommendations/{rec_id}/execute"): APPROVERS,
    ("post", "/api/v1/recommendations/{rec_id}/outcome"): ANALYSTS,
    ("get", "/api/v1/audit"): APPROVERS,
    ("get", "/api/v1/audit/verify"): APPROVERS,
    ("get", "/api/v1/sources"): ANY,
    ("put", "/api/v1/sources/{source_id}"): ADMIN,
    ("post", "/api/v1/imports"): ANALYSTS,
    ("get", "/api/v1/observations/history"): ANY,
    ("post", "/api/v1/sources/{source_id}/runs"): ANALYSTS,
    ("get", "/api/v1/collection/runs"): ANY,
    ("get", "/api/v1/collection/runs/{run_id}"): ANY,
    ("post", "/api/v1/collection/runs/{run_id}/cancel"): ANALYSTS,
    ("post", "/api/v1/collection/runs/{run_id}/retry"): ANALYSTS,
    ("post", "/api/v1/catalog/internal/import"): ADMIN,
}


def _call(client, method, path, headers=None):
    url = (
        path.replace("{task_id}", "x")
        .replace("{rec_id}", "x")
        .replace("{source_id}", "x")
        .replace("{decision_id}", "x")
        .replace("{run_id}", "x")
        .replace("{listing_id}", "x")
        .replace("{sku}", "x")
    )
    body = {"json": {}} if method in ("post", "put") else {}
    return client.request(method.upper(), url, headers=headers, **body)


def test_the_route_table_is_complete():
    served = {
        (method, path)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/api")
        for method in operations
    }
    assert served == set(ROUTES)


@pytest.mark.parametrize("method, path", ROUTES)
def test_route_requires_a_token(oidc_client, method, path):
    res = _call(oidc_client, method, path)
    assert res.status_code == 401
    assert res.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("method, path", ROUTES)
def test_route_admits_only_its_roles(oidc_client, bearer, method, path):
    for role in ROLES:
        status = _call(oidc_client, method, path, bearer(role)).status_code
        if role in ROUTES[(method, path)]:
            assert status not in (401, 403), role
        else:
            assert status == 403, role


# ---- token validation ----------------------------------------------------------------------------------------


def _catalog(client, token, **headers):
    return client.get("/api/v1/catalog/internal", headers={"Authorization": f"Bearer {token}", **headers})


@pytest.mark.parametrize(
    "changes",
    [
        {"exp": 1},
        {"iss": "https://other.example.test/"},
        {"aud": "another-api"},
        {"drop": ("exp",)},
        {"drop": ("sub",)},
        {"drop": ("aud",)},
    ],
)
def test_invalid_claims_are_rejected(oidc_client, make_token, changes):
    assert _catalog(oidc_client, make_token(**changes)).status_code == 401


def test_untrusted_signatures_are_rejected(oidc_client, make_token):
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for token in (
        make_token(key=other_key),
        make_token(key="a-shared-secret-of-at-least-32-bytes!", algorithm="HS256"),
        make_token(key="", algorithm="none"),
        "not-a-token",
    ):
        assert _catalog(oidc_client, token).status_code == 401


@pytest.mark.parametrize(
    "changes",
    [
        {"tenant": "unknown-tenant"},
        {"tenant": ["demo"]},
        {"drop": ("tenant_id",)},
        {"drop": ("roles",)},
        {"role": "superuser"},
    ],
)
def test_valid_token_without_a_served_tenant_or_role_is_forbidden(oidc_client, make_token, changes):
    assert _catalog(oidc_client, make_token(**changes)).status_code == 403


def test_headers_do_not_grant_a_role(oidc_client, make_token):
    res = oidc_client.post(
        "/api/v1/chaos/reset",
        headers={"Authorization": f"Bearer {make_token('viewer')}", "X-Actor-Role": "admin", "X-Actor-Id": "root"},
    )
    assert res.status_code == 403
    assert oidc_client.post("/api/v1/chaos/reset", headers={"X-Actor-Role": "admin"}).status_code == 401


def test_role_map_translates_provider_values_and_ignores_the_rest(oidc_client, make_token):
    app.state.authenticator.role_map = {"retail-admins": "admin"}
    mapped = make_token(roles=["retail-admins"])
    unmapped = make_token(roles=["admin"])
    assert oidc_client.post("/api/v1/chaos/reset", headers={"Authorization": f"Bearer {mapped}"}).status_code == 200
    assert _catalog(oidc_client, unmapped).status_code == 403


def test_signing_key_is_selected_from_the_provider_key_set(oidc_client, make_token, signing_key):
    """Runs the real PyJWKClient: only the HTTPS download of the key set is replaced."""
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    client = jwt.PyJWKClient("https://idp.example.test/jwks.json")
    client.fetch_data = lambda: {"keys": [dict(jwk, kid="test", use="sig", alg="RS256")]}
    app.state.authenticator.keys = client
    assert _catalog(oidc_client, make_token()).status_code == 200

    client.fetch_data = lambda: {"keys": [dict(jwk, kid="rotated-away", use="sig", alg="RS256")]}
    app.state.authenticator.keys = jwt.PyJWKClient("https://idp.example.test/jwks.json")
    app.state.authenticator.keys.fetch_data = client.fetch_data
    assert _catalog(oidc_client, make_token()).status_code == 401


def test_unreachable_identity_provider_is_503(oidc_client, make_token):
    def unreachable(token):
        raise jwt.exceptions.PyJWKClientConnectionError("down")

    app.state.authenticator.keys = SimpleNamespace(get_signing_key_from_jwt=unreachable)
    assert _catalog(oidc_client, make_token()).status_code == 503


# ---- tenant isolation ----------------------------------------------------------------------------------------


def test_sources_observations_and_audit_stay_in_their_tenant(oidc_client, bearer):
    acme, demo = bearer("admin", "acme"), bearer("admin", "demo")
    source = CompetitorSource(
        source_id="s1",
        competitor_id="c1",
        merchant="M",
        country="US",
        currency="USD",
        source_type=SourceType.MANUAL_UPLOAD,
        policy=SourcePolicy(permitted=True, basis="contract"),
    ).model_dump(mode="json")
    csv = b"competitor_sku,title,price,currency,availability\nC-1,Widget,19.99,USD,in stock\n"
    history = "/api/v1/observations/history?kind=price&listing_id=C-1"

    assert oidc_client.put("/api/v1/sources/s1", json=source, headers=acme).status_code == 200
    assert oidc_client.post("/api/v1/imports?source_id=s1&fmt=csv", content=csv, headers=acme).status_code == 200
    assert len(oidc_client.get(history, headers=acme).json()) == 1

    assert oidc_client.get("/api/v1/sources", headers=demo).json() == []
    assert oidc_client.get(history, headers=demo).json() == []
    assert oidc_client.get("/api/v1/audit", headers=demo).json() == []
    assert oidc_client.post("/api/v1/imports?source_id=s1&fmt=csv", content=csv, headers=demo).status_code == 404


def test_recommendations_stay_in_their_tenant(oidc_client, bearer):
    acme, demo = bearer("admin", "acme"), bearer("admin", "demo")
    rid = oidc_client.get("/api/v1/recommendations", headers=acme).json()["top_actions"][0]["workflow_id"]
    assert oidc_client.post(f"/api/v1/recommendations/{rid}/review", json={}, headers=acme).status_code == 200

    assert oidc_client.get("/api/v1/recommendations/workflow", headers=demo).json() == []
    assert oidc_client.get(f"/api/v1/recommendations/workflow/{rid}", headers=demo).status_code == 404
    assert oidc_client.post(f"/api/v1/recommendations/{rid}/review", json={}, headers=demo).status_code == 404

    # The same catalog gives demo the same stable ID, with its own state
    oidc_client.get("/api/v1/recommendations", headers=demo)
    assert oidc_client.get(f"/api/v1/recommendations/workflow/{rid}", headers=demo).json()["status"] == "PROPOSED"
    item = oidc_client.get(f"/api/v1/recommendations/workflow/{rid}", headers=acme).json()
    assert (item["status"], item["tenant_id"]) == ("REVIEWED", "acme")


def test_review_queue_stays_in_its_tenant(oidc_client, bearer):
    acme, demo = bearer("admin", "acme"), bearer("admin", "demo")
    oidc_client.post("/api/v1/intelligence/analyze", json={"competitor_sku": "ACT-RUN-AERO10"}, headers=acme)
    [task] = oidc_client.get("/api/v1/hitl/queue", headers=acme).json()

    assert oidc_client.get("/api/v1/hitl/queue", headers=demo).json() == []
    resolve = f"/api/v1/hitl/resolve/{task['task_id']}"
    assert oidc_client.post(resolve, json={"decision": "APPROVE"}, headers=demo).status_code == 404
    assert len(oidc_client.get("/api/v1/hitl/queue", headers=acme).json()) == 1


def test_catalog_graph_vectors_and_chaos_stay_in_their_tenant(oidc_client, bearer):
    acme, demo = bearer("admin", "acme"), bearer("admin", "demo")
    catalog_before = oidc_client.get("/api/v1/catalog/internal", headers=demo).json()
    graph_before = oidc_client.get("/api/v1/graph/subgraph", headers=demo).json()

    own = {
        "internal_catalog": [dict(catalog_before[0], sku="ACME-INT-1")],
        "competitor_catalog": [
            dict(oidc_client.get("/api/v1/catalog/competitor", headers=demo).json()[0], competitor_sku="ACME-COMP-1")
        ],
    }
    assert oidc_client.post("/api/v1/pipelines/load-realworld", json=own, headers=acme).status_code == 200
    assert (
        oidc_client.post("/api/v1/chaos/inject", json={"attack_type": "CURRENCY_SHOCK"}, headers=acme).status_code
        == 200
    )

    assert oidc_client.get("/api/v1/catalog/internal", headers=demo).json() == catalog_before
    assert oidc_client.get("/api/v1/graph/subgraph", headers=demo).json() == graph_before
    assert oidc_client.get("/api/v1/chaos/status", headers=demo).json()["active_attacks"] == []
    analyze = {"competitor_sku": "ACME-COMP-1"}
    assert oidc_client.post("/api/v1/intelligence/analyze", json=analyze, headers=demo).status_code == 404
    demo_state, acme_state = app.state.tenants["demo"], app.state.tenants["acme"]
    assert "ACME-INT-1" in acme_state.feature_store.cached_features
    assert "ACME-INT-1" not in demo_state.feature_store.cached_features


def test_each_tenant_gets_its_own_database_file(monkeypatch):
    monkeypatch.setattr(settings, "observation_db_path", "/data/observations.sqlite3")
    assert _observation_db_path("demo") == "/data/observations.sqlite3"
    assert _observation_db_path("acme") == "/data/observations.acme.sqlite3"


@pytest.mark.parametrize("tenant", ["../other", "A", "a b", "a/b"])
def test_unsafe_tenant_ids_are_refused(monkeypatch, tenant):
    monkeypatch.setattr(settings, "additional_tenant_ids", tenant)
    with pytest.raises(ValueError):
        _ = settings.tenant_ids


def test_payload_text_cannot_leave_the_tenant_storage_folder():
    keys = []

    class Storage:
        async def put_payload(self, key, data):
            keys.append(key)
            return key

    first = json.loads(settings.competitor_catalog_path.read_text(encoding="utf-8"))[0]
    record = dict(first, competitor_id="../../demo", competitor_sku="../x")
    asyncio.run(IngestionPipeline(storage=Storage(), tenant_id="acme").ingest_record(record))
    assert keys[0].startswith("raw_ingest/acme/")
    assert ".." not in keys[0] and keys[0].count("/") == 3


# ---- demo mode and startup -----------------------------------------------------------------------------------


def _demo_get(monkeypatch, host="127.0.0.1", base_url="http://localhost", headers=None):
    monkeypatch.setattr(settings, "auth_mode", AuthMode.DEMO)
    with TestClient(app, base_url=base_url, client=(host, 50000)) as client:
        return client.get("/api/v1/catalog/internal", headers=headers)


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"host": "::1"},
        {"base_url": "http://127.0.0.1:8000"},
        {"headers": {"Origin": "http://localhost:3000"}},
    ],
)
def test_demo_mode_serves_this_computer(monkeypatch, kwargs):
    assert _demo_get(monkeypatch, **kwargs).status_code == 200


@pytest.mark.parametrize(
    "kwargs",
    [
        {"host": "10.0.0.7"},
        {"host": "172.17.0.1"},
        {"base_url": "http://retail.example.com"},
        {"headers": {"Origin": "https://evil.example.com"}},
        {"headers": {"Origin": "null"}},
        {"headers": {"Sec-Fetch-Site": "cross-site"}},
        {"headers": {"X-Forwarded-For": "203.0.113.9"}},
        {"headers": {"Forwarded": "for=203.0.113.9"}},
    ],
)
def test_demo_mode_refuses_everything_else(monkeypatch, kwargs):
    assert _demo_get(monkeypatch, **kwargs).status_code == 403


def test_demo_mode_cannot_start_in_production():
    cfg = settings.model_copy(update={"auth_mode": AuthMode.DEMO, "app_env": "Production"})
    with pytest.raises(RuntimeError, match="production"):
        build_authenticator(cfg)


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"oidc_issuer": "https://i/", "oidc_audience": "a"},
        {"oidc_issuer": "https://i/", "oidc_audience": "a", "oidc_jwks_url": "http://i/jwks"},
    ],
)
def test_startup_fails_without_a_complete_login_configuration(monkeypatch, changes):
    values = {"auth_mode": AuthMode.OIDC, "oidc_issuer": "", "oidc_audience": "", "oidc_jwks_url": "", **changes}
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)
    with pytest.raises(RuntimeError), TestClient(app):
        pass


def test_oidc_is_the_default_mode():
    assert type(settings).model_fields["auth_mode"].default == AuthMode.OIDC


def test_public_health_check_hides_tenant_data(oidc_client):
    data = oidc_client.get("/health").json()
    assert data["status"] == "HEALTHY"
    assert "internal_catalog_size" not in data and "competitor_catalog_size" not in data
