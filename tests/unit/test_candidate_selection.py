"""Tier 2 candidate selection: the highest valid cross-encoder score wins, not the first retrieved."""

import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from retail_intel.api.routes.intelligence import analyze_competitor_sku
from retail_intel.api.schemas import IntelligenceRequest
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizedProductRecord
from retail_intel.datascience.tier2_ml.cross_encoder import (
    CrossEncoderScorer,
    DecisionSplit,
    ScoredCandidatePair,
)
from retail_intel.domain.listing_signals import ListingSignals

pytestmark = pytest.mark.unit


def _record(sku):
    return NormalizedProductRecord(
        source_id="s",
        sku=sku,
        title_clean=sku,
        brand_clean="b",
        gpc_category_code="10000000",
        gpc_category_name="n",
        base_price=100.0,
        effective_price=100.0,
        unit_price=100.0,
        unit_measure_standard="count",
        pack_size=1,
        stock_status="IN_STOCK",
        fulfillment_latency_days=1,
        image_url="",
        pdp_url="",
        raw_payload_ref={"cost_of_goods": 60.0},
    )


def _pair(sku, score):
    if score >= 0.92:
        decision = DecisionSplit.AUTO_COMMIT
    elif score >= 0.65:
        decision = DecisionSplit.AGENTIC_ESCALATION
    elif score >= 0.40:
        decision = DecisionSplit.HUMAN_REVIEW
    else:
        decision = DecisionSplit.REJECT
    return ScoredCandidatePair(
        competitor_sku="C-1",
        internal_sku=sku,
        score=score,
        decision=decision,
        brand_match=True,
        category_match=True,
        price_ratio=1.0,
        feature_compatibility={},
    )


async def _analyze(scores):
    """Runs the route with candidates retrieved in the order of `scores` ({sku: cross-encoder score})."""
    state = MagicMock()
    state.signals.return_value = ListingSignals(listing_id="C-1")
    state.competitor_raw_dict = {"C-1": {"competitor_sku": "C-1"}}
    state.normalizer.normalize_competitor_payload.return_value = _record("C-1")
    state.rule_engine.evaluate.return_value.is_resolved = False
    state.bi_encoder.retrieve_candidates.return_value = [(sku, 0.9, _record(sku)) for sku in scores]
    state.cross_encoder.score_pair.side_effect = lambda comp, rec, sim: _pair(rec.sku, scores[rec.sku])
    state.cross_encoder.escalation_threshold = 0.65
    state.anomaly_detector.evaluate_price_change.return_value.model_dump.return_value = {}
    state.supervisor.execute_reasoning_flow = AsyncMock(
        return_value=MagicMock(verdict="DIRECT_SUBSTITUTE", confidence=0.8, reasoning_summary="agent summary")
    )
    request = SimpleNamespace(state=SimpleNamespace(app_state=state))
    result = await analyze_competitor_sku(IntelligenceRequest(competitor_sku="C-1"), request)
    return result, state.supervisor.execute_reasoning_flow


@pytest.mark.asyncio
async def test_agentic_tier_receives_the_cross_encoder_winner():
    result, agent = await _analyze({"FIRST": 0.70, "BEST": 0.85, "LAST": 0.66})
    assert agent.await_args.kwargs["candidate_internal_rec"].sku == "BEST"
    assert agent.await_args.kwargs["initial_tau"] == 0.85
    assert result["target_internal_sku"] == "BEST"
    assert [c["internal_sku"] for c in result["ml_candidates"]] == ["FIRST", "BEST", "LAST"]


@pytest.mark.asyncio
async def test_auto_commit_uses_the_cross_encoder_winner():
    result, agent = await _analyze({"FIRST": 0.70, "BEST": 0.95})
    assert result["resolution_tier"] == "TIER_2_CLASSICAL_ML"
    assert result["target_internal_sku"] == "BEST"
    assert result["confidence"] == 0.95
    agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_tie_keeps_the_earlier_retrieval_rank():
    result, _ = await _analyze({"LOW": 0.70, "TIE-A": 0.80, "TIE-B": 0.80})
    assert result["target_internal_sku"] == "TIE-A"


@pytest.mark.asyncio
async def test_non_finite_scores_are_excluded():
    result, _ = await _analyze({"NAN": math.nan, "INF": math.inf, "VALID": 0.70})
    assert result["target_internal_sku"] == "VALID"
    assert [c["internal_sku"] for c in result["ml_candidates"]] == ["VALID"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scores, reason",
    [
        ({}, "No compatible candidates surfaced by retrieval engine."),
        ({"NAN": math.nan}, "No retrieved candidate received a valid score."),
    ],
)
async def test_no_usable_candidate(scores, reason):
    result, agent = await _analyze(scores)
    assert result["verdict"] == "NO_INTERNAL_EQUIVALENT"
    assert result["target_internal_sku"] is None
    assert result["reasoning"] == reason
    assert result["ml_candidates"] == []
    agent.assert_not_awaited()


@pytest.mark.parametrize("similarity", [math.nan, math.inf, -math.inf])
def test_scorer_does_not_turn_invalid_similarity_into_a_valid_score(similarity):
    pair = CrossEncoderScorer().score_pair(_record("C-1"), _record("INT-1"), similarity)
    assert math.isnan(pair.score)
    assert pair.decision == DecisionSplit.REJECT
