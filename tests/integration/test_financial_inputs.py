"""Live API: no money figure without supplied inputs; supplied inputs give a reproducible, sourced range."""

from datetime import date, timedelta

import pytest

pytestmark = pytest.mark.integration

OURS = {
    "sku": "INT-1",
    "gtin": "",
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
    "target_internal_sku": "INT-1",
    "gtin": "",
    "title": OURS["title"],
    "brand": "Acme",
    "raw_category": "Phones",
    "scraped_base_price": 80.0,
    "currency": "USD",
    "unit_measure": "count",
    "pack_size": 1,
    "stock_status": "IN_STOCK",
    "fulfillment_latency_days": 1,
    "pdp_url": "https://c.example/p",
    "image_url": "",
    "specifications": {},
}
INPUT_NAMES = ["unit_cost", "weekly_units", "elasticity_low", "elasticity_expected", "elasticity_high"]
REMOVED = (
    "gross_margin_protected",
    "revenue_at_risk",
    "revenue_uplift",
    "margin_destruction",
    "financial_impact",
    "protected_margin",
    "margin_protected",
)


def _days_ago(days):
    return (date.today() - timedelta(days=days)).isoformat()


def _inputs(**changes):
    return {
        "period_start": _days_ago(35),
        "period_end": _days_ago(7),
        "source": "ERP sales export",
        "unit_cost": "50",
        "weekly_units": "100",
        "elasticity_low": "-1",
        "elasticity_expected": "-2",
        "elasticity_high": "-3",
        **changes,
    }


def _load(client, ours=None, drop=(), **theirs):
    internal = {k: v for k, v in {**OURS, **(ours or {})}.items() if k not in drop}
    body = {"internal_catalog": [internal], "competitor_catalog": [{**THEIRS, **theirs}]}
    assert client.post("/api/v1/pipelines/load-realworld", json=body).status_code == 200


def _action(client):
    res = client.get("/api/v1/recommendations")
    assert res.status_code == 200, res.text
    [action] = res.json()["top_actions"]
    return action


def _supply(client, **changes):
    res = client.put("/api/v1/economics/INT-1", json=_inputs(**changes))
    assert res.status_code == 200, res.text
    return res.json()


def _review(client, rec_id):
    assert client.post(f"/api/v1/recommendations/{rec_id}/review", json={}).status_code == 200
    return client.post(f"/api/v1/recommendations/{rec_id}/approve", json={})


def test_without_inputs_there_is_a_gap_and_no_money_figure(test_client):
    _load(test_client, ours={"weekly_velocity_units": 900, "price_elasticity": -1.8})
    action = _action(test_client)
    assert action["action_type"] == "AUTO_REPRICE_VOLUME_DEFENSE"
    assert action["estimate"] is None and action["estimate_gap"]["missing"] == INPUT_NAMES
    stored = test_client.get(f"/api/v1/recommendations/workflow/{action['workflow_id']}").json()
    assert stored["estimate"] is None and stored["estimate_gap"]["missing"] == INPUT_NAMES


@pytest.mark.parametrize("missing", INPUT_NAMES)
def test_each_missing_input_is_named(test_client, missing):
    _load(test_client)
    _supply(test_client, **{missing: None})
    action = _action(test_client)
    assert action["estimate"] is None and action["estimate_gap"]["missing"] == [missing]


def test_supplied_inputs_give_a_reproducible_range_with_provenance(test_client):
    _load(test_client)
    record = _supply(test_client)
    first, second = _action(test_client), _action(test_client)
    estimate = first["estimate"]
    assert estimate == second["estimate"] and first["workflow_id"] == second["workflow_id"]
    # Price 100 -> 80, cost 50, 100 units: base margin 5000; units 120/140/160 at margin 30.
    assert [float(estimate[k]) for k in ("margin_delta_low", "margin_delta_expected", "margin_delta_high")] == [
        -1400.0,
        -800.0,
        -200.0,
    ]
    assert estimate["basis"] == "MODELLED_ESTIMATE" and estimate["assumptions"]
    provenance = estimate["provenance"]
    assert provenance["source"] == "ERP sales export" and provenance["evidence_ref"] == record["evidence_ref"]
    assert provenance["period"] == f"{_days_ago(35)} to {_days_ago(7)}"
    assert first["cogs"] == 50.0 and "ERP sales export" in first["cost_source"]
    assert test_client.get("/api/v1/audit/verify").json()["intact"] is True


def test_new_inputs_make_a_new_recommendation(test_client):
    _load(test_client)
    _supply(test_client)
    first = _action(test_client)
    _supply(test_client, weekly_units="200")
    second = _action(test_client)
    assert first["workflow_id"] != second["workflow_id"]
    assert float(second["estimate"]["margin_delta_expected"]) == -1600.0


def test_outdated_inputs_are_not_used(test_client):
    _load(test_client)
    _supply(test_client, period_start=_days_ago(500), period_end=_days_ago(400), unit_cost="95")
    action = _action(test_client)
    assert action["estimate"] is None and "more than 90 days" in action["estimate_gap"]["message"]
    assert action["cogs"] == 40.0  # the outdated cost does not apply either


@pytest.mark.parametrize(
    "changes",
    [
        {"period_end": _days_ago(-3)},
        {"period_start": _days_ago(1), "period_end": _days_ago(5)},
        {"source": ""},
        {"weekly_units": "-1"},
        {"unit_cost": "NaN"},
        {"elasticity_expected": "-9"},
        {"margin": 1},
    ],
)
def test_unusable_inputs_are_refused(test_client, changes):
    _load(test_client)
    assert test_client.put("/api/v1/economics/INT-1", json=_inputs(**changes)).status_code == 422


def test_inputs_of_an_unknown_product_are_404(test_client):
    assert test_client.put("/api/v1/economics/NOPE", json=_inputs()).status_code == 404


def test_without_a_cost_nothing_is_derived_from_the_price(test_client):
    _load(test_client, drop=("cost_of_goods",))
    action = _action(test_client)
    assert action["action_type"] == "VERIFY_BEFORE_PRICING" and "cost is unknown" in action["strategic_rationale"]
    assert (action["cogs"], action["current_gross_margin_pct"], action["projected_margin_pct"]) == (None, None, None)
    data = test_client.post(
        "/api/v1/intelligence/analyze", json={"competitor_sku": "COMP-1", "force_agentic": True}
    ).json()
    strategy = (data["agentic_intelligence"] or {}).get("strategy")
    assert strategy and strategy["causal_intent"] == "COST_UNKNOWN" and strategy["unit_cost_usd"] is None
    assert strategy["recommended_action"] == "ESCALATE_HITL"


@pytest.mark.parametrize("cost, strategy_action, approved", [("50", "AUTO_REPRICE", 200), ("75", "HOLD_MARGIN", 422)])
def test_strategy_and_approval_use_the_same_cost_and_floor(test_client, cost, strategy_action, approved):
    _load(test_client)
    _supply(test_client)
    action = _action(test_client)
    _supply(test_client, unit_cost=cost)  # approval reads the cost that applies now
    data = test_client.post(
        "/api/v1/intelligence/analyze", json={"competitor_sku": "COMP-1", "force_agentic": True}
    ).json()
    strategy = data["agentic_intelligence"]["strategy"]
    assert (strategy["unit_cost_usd"], strategy["recommended_action"]) == (float(cost), strategy_action)
    res = _review(test_client, action["workflow_id"])
    assert res.status_code == approved, res.text
    if approved == 422:
        assert "MARGIN_FLOOR" in [v["code"] for v in res.json()["detail"]["violations"]]


def test_a_configured_floor_binds_both_the_engine_and_approval(test_client):
    _load(test_client, ours={"margin_floor": 90.0})
    assert test_client.get("/api/v1/recommendations").json()["top_actions"] == []


def test_no_map_flag_without_a_supplied_map(test_client):
    _load(test_client, scraped_base_price=97.0)
    assert "ENFORCE_MAP_POLICY" not in [
        a["action_type"] for a in test_client.get("/api/v1/recommendations").json()["top_actions"]
    ]
    _load(test_client, ours={"map_price": 99.0}, scraped_base_price=97.0)
    assert _action(test_client)["action_type"] == "ENFORCE_MAP_POLICY"


def test_no_response_carries_the_old_money_fields(test_client):
    paths = [
        ("get", "/api/v1/recommendations"),
        ("get", "/api/v1/recommendations/summary"),
        ("get", "/api/v1/metrics"),
        ("post", "/api/v1/pipelines/run-full-lifecycle"),
    ]
    test_client.post("/api/v1/intelligence/analyze", json={"competitor_sku": "ZEN-TV-65-OLED"})
    bodies = [getattr(test_client, method)(path).text for method, path in paths]
    bodies.append(test_client.post("/api/v1/recommendations/orchestrate", json={}).text)
    bodies.append(
        test_client.post(
            "/api/v1/intelligence/analyze", json={"competitor_sku": "ZEN-TV-65-OLED", "force_agentic": True}
        ).text
    )
    for body in bodies:
        assert not [name for name in REMOVED if name in body]
