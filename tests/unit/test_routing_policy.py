"""Routing policy for the match score tau: auto-commit, agents, human review, no match."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from retail_intel.agents.matcher_agent import MatcherAgent
from retail_intel.agents.tools.tool_registry import ToolRegistry
from retail_intel.api.routes.intelligence import analyze_competitor_sku
from retail_intel.api.schemas import IntelligenceRequest
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizedProductRecord
from retail_intel.domain.listing_signals import ListingSignals
from retail_intel.datascience.tier2_ml.cross_encoder import CrossEncoderScorer, DecisionSplit

pytestmark = pytest.mark.unit


def _record(sku):
    return NormalizedProductRecord(
        source_id="s", sku=sku, title_clean="office chair", brand_clean="b", gpc_category_code="10000000",
        gpc_category_name="n", base_price=100.0, effective_price=100.0, unit_price=100.0,
        unit_measure_standard="count", pack_size=1, stock_status="IN_STOCK", fulfillment_latency_days=1,
        image_url="", pdp_url="", raw_payload_ref={"cost_of_goods": 60.0},
    )


def _similarity_for(tau):
    """Two records that agree on title, brand, category and price score 0.55 * similarity + 0.45."""
    return (tau - 0.45) / 0.55


def _score(scorer, tau):
    return scorer.score_pair(_record("C-1"), _record("INT-1"), _similarity_for(tau))


@pytest.mark.parametrize(
    "tau, decision",
    [
        (0.3999, DecisionSplit.REJECT),
        (0.40, DecisionSplit.HUMAN_REVIEW),
        (0.4001, DecisionSplit.HUMAN_REVIEW),
        (0.6499, DecisionSplit.HUMAN_REVIEW),
        (0.65, DecisionSplit.AGENTIC_ESCALATION),
        (0.6501, DecisionSplit.AGENTIC_ESCALATION),
        (0.9199, DecisionSplit.AGENTIC_ESCALATION),
        (0.92, DecisionSplit.AUTO_COMMIT),
        (0.9201, DecisionSplit.AUTO_COMMIT),
    ],
)
def test_threshold_boundaries(tau, decision):
    pair = _score(CrossEncoderScorer(), tau)
    assert (pair.score, pair.decision) == (tau, decision)


def test_scorer_uses_the_configured_thresholds():
    scorer = CrossEncoderScorer(auto_commit_threshold=0.80, escalation_threshold=0.70, reject_threshold=0.60)
    assert _score(scorer, 0.59).decision == DecisionSplit.REJECT
    assert _score(scorer, 0.69).decision == DecisionSplit.HUMAN_REVIEW
    assert _score(scorer, 0.79).decision == DecisionSplit.AGENTIC_ESCALATION
    assert _score(scorer, 0.80).decision == DecisionSplit.AUTO_COMMIT


def test_reject_threshold_wins_over_a_lower_escalation_threshold():
    assert _score(CrossEncoderScorer(reject_threshold=0.70), 0.68).decision == DecisionSplit.REJECT


async def _analyze(tau, agent_verdict, force_agentic=False):
    state = MagicMock()
    state.signals.return_value = ListingSignals(listing_id="C-1")
    state.competitor_raw_dict = {"C-1": {"competitor_sku": "C-1"}}
    state.normalizer.normalize_competitor_payload.return_value = _record("C-1")
    state.rule_engine.evaluate.return_value.is_resolved = False
    state.bi_encoder.retrieve_candidates.return_value = [("INT-1", _similarity_for(tau), _record("INT-1"))]
    state.cross_encoder = CrossEncoderScorer()
    state.anomaly_detector.evaluate_price_change.return_value.model_dump.return_value = {}
    state.supervisor.execute_reasoning_flow = AsyncMock(
        return_value=MagicMock(verdict=agent_verdict, confidence=tau, reasoning_summary="agent summary")
    )
    request = SimpleNamespace(state=SimpleNamespace(app_state=state))
    body = IntelligenceRequest(competitor_sku="C-1", force_agentic=force_agentic)
    return await analyze_competitor_sku(body, request), state


@pytest.mark.asyncio
@pytest.mark.parametrize("force_agentic", [False, True])
@pytest.mark.parametrize("agent_verdict", ["DIRECT_SUBSTITUTE", "EQUIVALENT_PRIVATE_LABEL", "EXACT_MATCH"])
async def test_below_reject_threshold_is_never_a_match(agent_verdict, force_agentic):
    result, state = await _analyze(0.3999, agent_verdict, force_agentic)
    assert result["verdict"] == "NO_INTERNAL_EQUIVALENT"
    assert result["resolution_tier"] == "TIER_2_CLASSICAL_ML"
    assert result["confidence"] == 0.3999
    assert result["target_internal_sku"] is None
    assert result["price_anomaly"] is None
    assert result["agentic_intelligence"] is None
    state.hitl_queue.enqueue_task.assert_not_called()
    assert state.metrics_engine.record_analysis.call_args.kwargs["gross_margin_protected"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("force_agentic", [False, True])
@pytest.mark.parametrize("tau", [0.40, 0.6499])
@pytest.mark.parametrize("agent_verdict", ["DIRECT_SUBSTITUTE", "EQUIVALENT_PRIVATE_LABEL", "EXACT_MATCH"])
async def test_review_band_goes_to_a_human(agent_verdict, tau, force_agentic):
    result, state = await _analyze(tau, agent_verdict, force_agentic)
    assert result["verdict"] == "NEEDS_REVIEW"
    assert result["resolution_tier"] == "ESCALATED_HITL"
    queued = state.hitl_queue.enqueue_task.call_args.kwargs
    assert (queued["internal_sku_candidate"], queued["tau_score"]) == ("INT-1", tau)
    assert queued["escalation_reason"] == result["reasoning"] != "agent summary"
    assert state.metrics_engine.record_analysis.call_args.kwargs["gross_margin_protected"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("tau", [0.10, 0.3999, 0.40, 0.6499])
@pytest.mark.parametrize("warning", ["UNFULFILLED_PHANTOM", "CONTRADICTORY_LISTING"])
async def test_low_score_warnings_are_reported_to_a_human(warning, tau):
    result, state = await _analyze(tau, warning)
    assert result["verdict"] == warning
    assert result["resolution_tier"] == "ESCALATED_HITL"
    assert result["confidence"] == tau
    state.hitl_queue.enqueue_task.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tau", [0.65, 0.9199])
async def test_agentic_band_accepts_the_agent_verdict(tau):
    result, state = await _analyze(tau, "DIRECT_SUBSTITUTE")
    assert (result["verdict"], result["resolution_tier"]) == ("DIRECT_SUBSTITUTE", "TIER_3_AGENTIC")
    assert result["target_internal_sku"] == "INT-1"
    state.hitl_queue.enqueue_task.assert_not_called()


@pytest.mark.asyncio
async def test_auto_commit_does_not_call_the_agents():
    result, state = await _analyze(0.92, "unused")
    assert (result["verdict"], result["resolution_tier"]) == ("DIRECT_SUBSTITUTE", "TIER_2_CLASSICAL_ML")
    state.supervisor.execute_reasoning_flow.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_agent_branch_does_not_raise_a_low_score():
    res = await MatcherAgent(ToolRegistry()).arbitrate_match(_record("C-1"), _record("INT-1"), initial_tau=0.30)
    assert (res.match_type, res.confidence) == ("DIRECT_SUBSTITUTE", 0.30)
