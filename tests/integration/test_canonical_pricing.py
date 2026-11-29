"""Live API: one governed price and explicit availability drive the catalog, the analysis and recommendations."""

import pytest

from retail_intel.api.main import app
from retail_intel.data_engineering.dataset_generator import generate_gtin14
from retail_intel.data_engineering.ingestion.ingestion_pipeline import IngestionPayload

pytestmark = pytest.mark.integration

GTIN = generate_gtin14(7)
OURS = {
    "sku": "INT-1",
    "gtin": GTIN,
    "title": "Acme Phone X 128GB",
    "brand": "Acme",
    "gpc_category": "99999999",
    "canonical_category": "Phones",
    "current_price": 100.0,
    "cost_of_goods": 40.0,
    "unit_measure": "count",
    "pack_size": 1,
    "specifications": {},
}
THEIRS = {
    "competitor_id": "C",
    "competitor_name": "Comp",
    "competitor_sku": "COMP-1",
    "gtin": GTIN,
    "title": OURS["title"],
    "brand": "Acme",
    "raw_category": "Phones",
    "scraped_base_price": 90.0,
    "currency": "USD",
    "unit_measure": "count",
    "pack_size": 1,
    "stock_status": "IN_STOCK",
    "fulfillment_latency_days": 1,
    "pdp_url": "https://c.example/p",
    "image_url": "",
    "specifications": {},
}


def _load(client, ours=None, **changes):
    body = {"internal_catalog": [dict(OURS, **(ours or {}))], "competitor_catalog": [dict(THEIRS, **changes)]}
    assert client.post("/api/v1/pipelines/load-realworld", json=body).status_code == 200


def _analyze(client, **request):
    res = client.post("/api/v1/intelligence/analyze", json={"competitor_sku": "COMP-1", **request})
    assert res.status_code == 200, res.text
    return res.json()


def _listing(client):
    [item] = client.get("/api/v1/catalog/competitor").json()
    return item


def _recommendations(client):
    res = client.get("/api/v1/recommendations")
    assert res.status_code == 200, res.text
    return res.json()


def _offer(offer_id="o1", offer_type="CART_DISCOUNT", kind="AMOUNT_OFF", value="10", **extra):
    return {"offer_id": offer_id, "offer_type": offer_type, "kind": kind, "value": value, **extra}


# ---- offers ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes, expected, flag",
    [
        ({"on_page_coupon": 9.0}, 81.0, "REQUIRES_CODE_OR_CLIP"),
        (
            {"offers": [_offer(offer_type="CLIPPED_COUPON", kind="PERCENT_OFF", conditions=["CLIP_REQUIRED"])]},
            81.0,
            "REQUIRES_CODE_OR_CLIP",
        ),
        ({"cart_discount": 5.0}, 85.0, "TAX_TREATMENT_UNKNOWN"),
        ({"offers": [_offer()]}, 80.0, "TAX_TREATMENT_UNKNOWN"),
    ],
)
def test_clipped_coupons_and_cart_discounts(test_client, changes, expected, flag):
    _load(test_client, **changes)
    data = _analyze(test_client)
    assert data["competitor_effective_price"] == expected == _listing(test_client)["effective_price"]
    assert flag in data["price_breakdown"]["flags"]
    assert any(line["offer_id"] and line["applied"] for line in data["price_breakdown"]["breakdown"]["lines"])


def test_a_legacy_final_price_is_never_used(test_client):
    _load(test_client, final_effective_price=1.0)
    assert _analyze(test_client)["competitor_effective_price"] == 90.0
    item = _listing(test_client)
    assert item["effective_price"] == 90.0 and "final_effective_price" not in item


def test_membership_only_offers_need_an_explicit_assumption(test_client):
    _load(test_client, offers=[_offer(offer_type="LOYALTY", value="20", conditions=["MEMBERSHIP"])])
    general = _analyze(test_client)
    assert general["competitor_effective_price"] == 90.0 == _listing(test_client)["effective_price"]
    assert general["price_breakdown"]["breakdown"]["unapplied_offer_ids"] == ["o1"]
    member = _analyze(test_client, assume_conditions=["MEMBERSHIP"])
    assert member["competitor_effective_price"] == 70.0
    assert member["price_breakdown"]["breakdown"]["basis"] == "ASSUMING_ELIGIBLE"
    assert "CONDITIONAL_PRICE" in member["price_breakdown"]["flags"]
    # Recommendations use the general price, the one that every shopper can get.
    [action] = _recommendations(test_client)["top_actions"]
    assert action["competitor_price"] == 90.0


def test_multi_buy_applies_only_at_the_qualifying_quantity(test_client):
    _load(test_client, offers=[_offer(offer_type="MULTI_BUY", kind="BUY_N_GET_M_FREE", value="1", buy_quantity=2)])
    assert _analyze(test_client)["competitor_effective_price"] == 90.0
    three = _analyze(test_client, quantity=3)
    assert three["competitor_effective_price"] == 60.0
    assert three["price_breakdown"]["breakdown"]["comparable_price"] == "180.00"


def test_an_invalid_offer_is_flagged_and_not_applied(test_client):
    _load(test_client, offers=[_offer(kind="PERCENT_OFF", value="500")])
    data = _analyze(test_client)
    assert data["competitor_effective_price"] == 90.0 and "OFFER_INVALID" in data["price_breakdown"]["flags"]


def test_an_expired_offer_is_not_applied(test_client):
    _load(test_client, offers=[_offer(valid_to="2020-01-01T00:00:00")])
    assert _analyze(test_client)["competitor_effective_price"] == 90.0


# ---- tax, shipping, FX, pack ----------------------------------------------------------------------------------


def test_tax_inclusive_prices_are_compared_before_tax(test_client):
    _load(test_client, scraped_base_price=108.0, tax_treatment="INCLUSIVE", tax_rate=0.2)
    assert _analyze(test_client)["competitor_effective_price"] == 90.0


def test_tax_inclusive_without_a_rate_is_not_comparable(test_client):
    _load(test_client, tax_treatment="INCLUSIVE")
    data = _analyze(test_client)
    assert data["competitor_effective_price"] is None and data["price_anomaly"] is None
    assert "TAX_INCLUSIVE_RATE_UNKNOWN" in data["price_breakdown"]["flags"]


def test_shipping_is_added_on_request_and_never_guessed(test_client):
    _load(test_client, shipping_fee=6.5)
    assert _analyze(test_client)["competitor_effective_price"] == 90.0
    assert _analyze(test_client, include_shipping=True)["competitor_effective_price"] == 96.5
    _load(test_client)
    unknown = _analyze(test_client, include_shipping=True)
    assert unknown["competitor_effective_price"] is None
    assert "SHIPPING_FEE_UNKNOWN" in unknown["price_breakdown"]["flags"]


def test_without_an_fx_rate_there_is_no_price_and_no_recommendation(test_client):
    _load(test_client, currency="EUR")
    data = _analyze(test_client)
    assert data["competitor_effective_price"] is None and data["competitor_comparison_price"] is None
    assert "FX_RATE_MISSING" in data["price_breakdown"]["flags"]
    summary = _recommendations(test_client)
    assert summary["top_actions"] == [] and summary["excluded_not_comparable"] == ["COMP-1"]
    assert test_client.get("/api/v1/metrics").status_code == 200
    assert test_client.get("/api/v1/drift").status_code in (200, 422)


def test_a_supplied_fx_table_converts_and_is_named_in_the_result(test_client):
    _load(test_client, currency="EUR")
    table = {"base": "USD", "rates": {"eur": "0.9"}, "as_of": "2026-11-29T00:00:00Z", "source": "treasury"}
    assert test_client.put("/api/v1/fx-rates", json=table).status_code == 200
    data = _analyze(test_client)
    assert data["competitor_effective_price"] == 100.0 == _listing(test_client)["effective_price"]
    assert data["price_breakdown"]["fx"]["source"] == "treasury"
    assert data["price_breakdown"]["source_currency"] == "EUR"


@pytest.mark.parametrize("rate", ["0", "-1", "NaN"])
def test_an_unusable_fx_rate_is_refused(test_client, rate):
    table = {"base": "USD", "rates": {"EUR": rate}, "as_of": "2026-11-29T00:00:00Z", "source": "s"}
    assert test_client.put("/api/v1/fx-rates", json=table).status_code == 422


def test_unlike_packs_compare_per_item(test_client):
    _load(test_client, scraped_base_price=240.0, pack_size=3)
    data = _analyze(test_client)
    assert data["competitor_effective_price"] == 240.0
    assert data["competitor_comparison_price"] == 80.0
    assert data["price_breakdown"]["per_item_price"] == "80.00"
    [action] = _recommendations(test_client)["top_actions"]
    assert (action["competitor_price"], action["comparison_price"], action["price_gap_pct"]) == (240.0, 80.0, -20.0)


# ---- availability ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status, state, action, phantom",
    [
        ("IN_STOCK", "IN_STOCK", "AUTO_REPRICE_VOLUME_DEFENSE", False),
        ("LOW_STOCK", "LOW_STOCK", "AUTO_REPRICE_VOLUME_DEFENSE", False),
        ("OUT_OF_STOCK", "OUT_OF_STOCK", "HOLD_MARGIN_PHANTOM_DEFENSE", True),
        ("BACKORDER", "BACKORDER", "HOLD_MARGIN_PHANTOM_DEFENSE", True),
        ("PREORDER", "PREORDER", "VERIFY_BEFORE_PRICING", False),
        ("UNKNOWN", "UNKNOWN", "VERIFY_BEFORE_PRICING", False),
        ("check failed", "UNKNOWN", "VERIFY_BEFORE_PRICING", False),
        (None, "UNKNOWN", "VERIFY_BEFORE_PRICING", False),
    ],
)
def test_each_availability_state_drives_the_policy(test_client, status, state, action, phantom):
    _load(test_client, scraped_base_price=80.0, stock_status=status)
    assert _listing(test_client)["availability"]["state"] == state
    data = _analyze(test_client, force_agentic=True)
    assert data["availability"]["state"] == state
    assert (data["verdict"] == "UNFULFILLED_PHANTOM") is phantom
    [found] = _recommendations(test_client)["top_actions"]
    assert (found["action_type"], found["competitor_availability"]) == (action, state)


@pytest.mark.parametrize(
    "changes",
    [
        {"fulfillment_latency_days": 90},
        {"is_phantom_stock": True},
        {"fulfillment_latency_days": 90, "is_phantom_stock": True},
    ],
)
def test_unknown_availability_is_never_out_of_stock_or_a_phantom_finding(test_client, changes):
    _load(test_client, scraped_base_price=50.0, stock_status="UNKNOWN", **changes)
    data = _analyze(test_client, force_agentic=True)
    assert data["availability"]["state"] == "UNKNOWN" and data["verdict"] != "UNFULFILLED_PHANTOM"
    strategy = (data["agentic_intelligence"] or {}).get("strategy")
    if strategy:
        assert strategy["causal_intent"] == "AVAILABILITY_UNVERIFIED"
        assert strategy["price_gap_per_unit_usd"] is None
    [action] = _recommendations(test_client)["top_actions"]
    assert action["action_type"] == "VERIFY_BEFORE_PRICING" and action["estimate"] is None
    payload = IngestionPayload(**{**THEIRS, "stock_status": "UNKNOWN", **changes})
    assert app.state.tenants["demo"].ingestion_pipeline.detect_phantom_stock(payload) is False


# ---- recommendations use the same price -----------------------------------------------------------------------


def _reviewed_price_recommendation(client):
    [action] = _recommendations(client)["top_actions"]
    assert action["action_type"] == "AUTO_REPRICE_VOLUME_DEFENSE"
    rec_id = action["workflow_id"]
    assert client.post(f"/api/v1/recommendations/{rec_id}/review", json={}).status_code == 200
    return action, rec_id


def test_recommendation_catalog_analysis_and_evidence_share_one_price(test_client):
    _load(test_client, scraped_base_price=90.0, on_page_coupon=10.0)
    action, rec_id = _reviewed_price_recommendation(test_client)
    analysis = _analyze(test_client)
    stored = test_client.get(f"/api/v1/recommendations/workflow/{rec_id}").json()
    assert (
        action["competitor_price"]
        == action["recommended_price"]
        == float(stored["competitor_price"])
        == float(stored["proposed_price"])
        == analysis["competitor_effective_price"]
        == _listing(test_client)["effective_price"]
        == 80.0
    )
    assert stored["price_breakdown"]["breakdown"]["lines"] and stored["evidence_ids"]
    evidence = [e for e in analysis["match_decision"]["evidence"] if e["kind"] == "price_evidence"]
    assert evidence and evidence[0]["reference"].startswith("evidence://")
    assert test_client.post(f"/api/v1/recommendations/{rec_id}/approve", json={}).status_code == 200


@pytest.mark.parametrize(
    "changes, code",
    [
        ({"scraped_base_price": 85.0}, "COMPETITOR_PRICE_CHANGED"),
        ({"scraped_base_price": 80.0, "stock_status": "UNKNOWN"}, "COMPETITOR_AVAILABILITY_UNKNOWN"),
        ({"scraped_base_price": 80.0, "stock_status": "OUT_OF_STOCK"}, "COMPETITOR_NOT_PURCHASABLE"),
        ({"scraped_base_price": 80.0, "currency": "EUR"}, "COMPETITOR_PRICE_NOT_COMPARABLE"),
    ],
)
def test_approval_is_blocked_when_the_competitor_facts_changed(test_client, changes, code):
    _load(test_client, scraped_base_price=80.0)
    _, rec_id = _reviewed_price_recommendation(test_client)
    _load(test_client, **changes)
    res = test_client.post(f"/api/v1/recommendations/{rec_id}/approve", json={})
    assert res.status_code == 422, res.text
    assert code in [v["code"] for v in res.json()["detail"]["violations"]]


# ---- observed history and signals -----------------------------------------------------------------------------

SOURCE = {
    "source_id": "upload",
    "competitor_id": "COMP-UP",
    "merchant": "Upload Shop",
    "country": "US",
    "currency": "USD",
    "source_type": "MANUAL_UPLOAD",
    "policy": {"permitted": True, "basis": "agreement"},
}
HEADER = "competitor_sku,title,price,currency,availability,delivery_days,observed_at,tax_treatment,tax_rate,offers"


def _import(client, *rows):
    assert client.put("/api/v1/sources/upload", json=SOURCE).status_code == 200
    body = "\n".join([HEADER, *rows]).encode()
    res = client.post("/api/v1/imports?source_id=upload&fmt=csv", content=body)
    assert res.status_code == 200, res.text
    return res.json()


def _row(price, day, availability="in stock", days="2", tax="UNKNOWN", rate="", offers=""):
    return f"U-1,Acme Phone X 128GB,{price},USD,{availability},{days},2026-11-{day:02d}T10:00:00Z,{tax},{rate},{offers}"


def _signals(client):
    res = client.get("/api/v1/catalog/competitor/U-1/signals")
    assert res.status_code == 200, res.text
    return res.json()


def _imported(client):
    return next(c for c in client.get("/api/v1/catalog/competitor").json() if c["competitor_sku"] == "U-1")


def test_imported_offers_and_tax_reach_the_price(test_client):
    offers = '"[{""offer_id"":""o1"",""offer_type"":""CART_DISCOUNT"",""kind"":""AMOUNT_OFF"",""value"":""10""}]"'
    _import(test_client, _row(120, 1, tax="INCLUSIVE", rate="0.2", offers=offers))
    assert _imported(test_client)["effective_price"] == 90.0
    # A later price without an offer must not keep the earlier discount.
    _import(test_client, _row(120, 2, tax="INCLUSIVE", rate="0.2"))
    assert _imported(test_client)["effective_price"] == 100.0
    assert [p["quote"]["effective_price"] for p in _signals(test_client)["price_history"]] == ["90.00", "100.00"]


def test_a_new_price_without_a_status_is_unknown_not_the_old_status(test_client):
    _import(test_client, _row(100, 1, availability="out of stock"))
    _import(test_client, _row(99, 2, availability="", days=""))
    assert _imported(test_client)["availability"]["state"] == "UNKNOWN"


def test_losing_visibility_is_not_a_stock_change(test_client):
    _import(test_client, _row(100, 1))
    _import(test_client, _row(100, 2, availability="check failed", days=""))
    assert [c["kind"] for c in _signals(test_client)["availability_changes"]] == ["OBSERVABILITY_CHANGE"]


def test_a_sharp_uncorroborated_drop_sends_the_match_to_review_and_blocks_pricing(test_client):
    _import(test_client, _row(100, 1))
    _import(test_client, _row(40, 2))
    signals = _signals(test_client)
    assert signals["price_changes"][-1]["direction"] == "DROP"
    assert signals["review_reasons"] == ["POSSIBLE_DATA_ARTEFACT"]
    data = test_client.post("/api/v1/intelligence/analyze", json={"competitor_sku": "U-1"}).json()
    assert data["signal_review_reasons"] == ["POSSIBLE_DATA_ARTEFACT"]
    assert data["match_class"] in ("NEEDS_REVIEW", "NO_MATCH")
    actions = [a for a in _recommendations(test_client)["top_actions"] if a["competitor_sku"] == "U-1"]
    assert [a["action_type"] for a in actions][0] == "VERIFY_BEFORE_PRICING"
    assert "AUTO_REPRICE_VOLUME_DEFENSE" not in [a["action_type"] for a in actions]


def test_signals_of_an_unknown_listing_are_404(test_client):
    assert test_client.get("/api/v1/catalog/competitor/NOPE/signals").status_code == 404
