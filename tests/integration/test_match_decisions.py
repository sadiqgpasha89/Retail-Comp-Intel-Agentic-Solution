"""Live API: hard conflicts block automatic matches, and each analysis stores a match decision."""

import pytest

from retail_intel.data_engineering.dataset_generator import generate_gtin14

pytestmark = pytest.mark.integration

GTIN, OTHER_GTIN = generate_gtin14(1), generate_gtin14(2)
OURS = {
    "sku": "INT-1",
    "gtin": GTIN,
    "title": "Acme Phone X Series 2 128GB",
    "brand": "Acme",
    "gpc_category": "99999999",
    "current_price": 500.0,
    "cost_of_goods": 300.0,
    "unit_measure": "count",
    "pack_size": 1,
    "specifications": {"model_number": "AX-2", "storage_gb": 128},
}
THEIRS = {
    "competitor_id": "C",
    "competitor_name": "Comp",
    "competitor_sku": "COMP-1",
    "gtin": GTIN,
    "title": OURS["title"],
    "brand": "Acme",
    "raw_category": "Phones",
    "scraped_base_price": 490.0,
    "final_effective_price": 490.0,
    "unit_measure": "count",
    "pack_size": 1,
    "stock_status": "IN_STOCK",
    "fulfillment_latency_days": 1,
    "pdp_url": "https://c.example/p",
    "image_url": "/x.jpg",
    "specifications": {"model_number": "AX-2", "storage_gb": 128},
}


def _analyze(client, **changes):
    """Loads one internal product and one competitor listing, then analyzes the listing."""
    body = {"internal_catalog": [OURS], "competitor_catalog": [dict(THEIRS, **changes)]}
    assert client.post("/api/v1/pipelines/load-realworld", json=body).status_code == 200
    res = client.post("/api/v1/intelligence/analyze", json={"competitor_sku": "COMP-1"})
    assert res.status_code == 200, res.text
    return res.json()


def test_identical_facts_give_an_exact_match(test_client):
    data = _analyze(test_client)
    assert (data["resolution_tier"], data["match_class"], data["verdict"]) == (
        "TIER_1_DETERMINISTIC",
        "EXACT_MATCH",
        "EXACT_MATCH",
    )
    assert data["match_decision"]["conflicts"] == []


@pytest.mark.parametrize(
    "field, changes",
    [
        ("pack_size", {"pack_size": 3}),
        ("pack_size", {"title": OURS["title"] + " 3-Pack"}),
        ("model", {"specifications": {"model_number": "AX-3", "storage_gb": 128}}),
        ("generation", {"title": "Acme Phone X Series 3 128GB"}),
        ("capacity", {"specifications": {"model_number": "AX-2", "storage_gb": 256}}),
        ("capacity", {"title": "Acme Phone X Series 2 256GB"}),
        ("bundle", {"title": OURS["title"] + " Bundle with Free Case"}),
        ("brand", {"brand": "Other"}),
    ],
)
def test_a_hard_conflict_blocks_a_gtin_match(test_client, field, changes):
    data = _analyze(test_client, **changes)
    assert (data["match_class"], data["verdict"], data["resolution_tier"]) == (
        "NEEDS_REVIEW",
        "NEEDS_REVIEW",
        "ESCALATED_HITL",
    )
    assert field in [c["field"] for c in data["match_decision"]["conflicts"]]
    [task] = test_client.get("/api/v1/hitl/queue").json()
    assert task["decision_id"] == data["match_decision"]["decision_id"]


@pytest.mark.parametrize("gtin", [OTHER_GTIN, GTIN[:-1] + str((int(GTIN[-1]) + 1) % 10)])
@pytest.mark.parametrize("force_agentic", [False, True])
def test_contradictory_and_false_gtins_are_not_exact_matches(test_client, gtin, force_agentic):
    body = {"internal_catalog": [OURS], "competitor_catalog": [dict(THEIRS, gtin=gtin)]}
    test_client.post("/api/v1/pipelines/load-realworld", json=body)
    data = test_client.post(
        "/api/v1/intelligence/analyze", json={"competitor_sku": "COMP-1", "force_agentic": force_agentic}
    ).json()
    assert data["resolution_tier"] != "TIER_1_DETERMINISTIC"
    assert data["match_class"] != "EXACT_MATCH"
    if gtin == OTHER_GTIN:
        assert data["match_class"] in ("NEEDS_REVIEW", "NO_MATCH")
        if data["match_class"] == "NEEDS_REVIEW":
            assert "gtin" in [c["field"] for c in data["match_decision"]["conflicts"]]


@pytest.mark.parametrize(
    "sku",
    [
        "APX-AURA-99",
        "ZEN-TV-65-OLED",
        "APX-COF-3PK-AMBIG",
        "NOV-CHAIR-ERGOPRO",
        "TTN-DRILL-PHANTOM",
        "ZEN-HONEYPOT-99",
        "ACT-RUN-AERO10",
        "APX-CLASH-NORDIC",
    ],
)
def test_every_analysis_stores_the_decision_that_it_returns(test_client, sku):
    data = test_client.post("/api/v1/intelligence/analyze", json={"competitor_sku": sku}).json()
    decision = data["match_decision"]
    assert decision["match_class"] == data["match_class"]
    assert decision["competitor_listing_id"] == sku and decision["model_version"] != "unversioned"
    assert "competitor_listing" in [e["kind"] for e in decision["evidence"]]
    assert all(e["reference"].startswith("evidence://") for e in decision["evidence"] if e["kind"] != "reasoning")
    assert test_client.get(f"/api/v1/intelligence/decisions/{decision['decision_id']}").json() == decision
    if data["match_class"] == "NEEDS_REVIEW":
        assert data["resolution_tier"] == "ESCALATED_HITL"
    elif data["match_class"] != "NO_MATCH":
        blocking = [
            c
            for c in decision["conflicts"]
            if not (data["match_class"] == "PRIVATE_LABEL_EQUIVALENT" and c["field"] in ("brand", "gtin"))
        ]
        assert blocking == []


@pytest.mark.parametrize(
    "verdict, extra, expected",
    [
        ("APPROVE", {}, "EXACT_MATCH"),
        ("APPROVE", {"match_class": "EQUIVALENT_VARIANT"}, "EQUIVALENT_VARIANT"),
        ("REJECT", {}, "NO_MATCH"),
        ("OVERRIDE", {"override_target_sku": "INT-1", "match_class": "RELATED_PRODUCT"}, "RELATED_PRODUCT"),
    ],
)
def test_reviewer_decisions_build_an_override_history(test_client, verdict, extra, expected):
    data = _analyze(test_client, pack_size=3)
    decision_id = data["match_decision"]["decision_id"]
    [task] = test_client.get("/api/v1/hitl/queue").json()
    url = f"/api/v1/hitl/resolve/{task['task_id']}"
    res = test_client.post(url, json={"decision": verdict, "notes": "checked", **extra})
    assert res.status_code == 200 and res.json()["reviewer"] == "demo-user"
    test_client.post(url, json={"decision": "REJECT", "notes": "second look"})

    stored = test_client.get(f"/api/v1/intelligence/decisions/{decision_id}").json()
    assert stored["match_class"] == "NEEDS_REVIEW"  # the original decision is kept
    first, second = stored["overrides"]
    assert (first["reviewer"], first["previous_class"], first["new_class"], first["reason"]) == (
        "demo-user",
        "NEEDS_REVIEW",
        expected,
        "checked",
    )
    assert (second["previous_class"], second["new_class"]) == (expected, "NO_MATCH")


def test_unknown_override_product_changes_nothing(test_client):
    _analyze(test_client, pack_size=3)
    [task] = test_client.get("/api/v1/hitl/queue").json()
    res = test_client.post(
        f"/api/v1/hitl/resolve/{task['task_id']}", json={"decision": "OVERRIDE", "override_target_sku": "NOPE"}
    )
    assert res.status_code == 422
    assert len(test_client.get("/api/v1/hitl/queue").json()) == 1
