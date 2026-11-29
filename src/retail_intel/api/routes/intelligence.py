"""Intelligence route: orchestrates the Four-Tier Hybrid Intelligence Pipeline with SSE streaming."""

import json
import math
import time
import uuid
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from retail_intel.core.logging import get_logger
from retail_intel.api.auth import can_analyze, can_read
from retail_intel.api.dependencies import get_app_state
from retail_intel.api.schemas import IntelligenceRequest
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizedProductRecord
from retail_intel.datascience.tier1_rules.deterministic_engine import RuleResolution
from retail_intel.datascience.tier2_ml.cross_encoder import DecisionSplit
from retail_intel.agents.boundary import content_flags
from retail_intel.agents.llm_arbiter import LLMInvocation
from retail_intel.agents.supervisor import ComprehensiveAgentIntelligence
from retail_intel.domain.listing_price import QuoteRequest
from retail_intel.domain.listing_signals import ListingSignals
from retail_intel.domain.match_classes import (
    LEGACY_VERDICT_TO_CLASS, MatchClass, MatchDecision, MatchEvidence, MatchTier,
    guard_auto_match, listing_conflicts,
)

logger = get_logger("api.routes.intelligence")
router = APIRouter(prefix="/api/v1/intelligence", tags=["intelligence"])

# Findings about the competitor listing itself. The route reports them even when the match score is low.
WARNING_VERDICTS = ("UNFULFILLED_PHANTOM", "CONTRADICTORY_LISTING")


# Versions of what produced a decision. Change one when the behaviour of that tier changes.
MODEL_VERSIONS = {
    MatchTier.DETERMINISTIC: "rules-v1",
    MatchTier.CLASSICAL_ML: "heuristic-cross-encoder-v1",
    MatchTier.AGENTIC: "rule-agents-v1",
}


def _finalize(state, comp_rec, response: Dict[str, Any], tier: MatchTier, candidate=None, proposed: Optional[str] = None,
              features: Optional[Dict[str, float]] = None, needs_review: bool = False,
              agentic_evidence: Optional[Dict[str, Any]] = None,
              llm: Optional[LLMInvocation] = None,
              signals: Optional[ListingSignals] = None) -> Tuple[Dict[str, Any], bool]:
    """The one exit of the analysis: maps the verdict to a match class, applies the hard-conflict guard,
    stores the decision and queues each NEEDS_REVIEW result. Returns the response and whether it was queued."""
    verdict = response["verdict"]
    # A verdict without a class (phantom stock) or an unknown verdict is never an accepted match.
    match_class = LEGACY_VERDICT_TO_CLASS.get(verdict) or MatchClass.NEEDS_REVIEW
    proposed_class = LEGACY_VERDICT_TO_CLASS.get(proposed or verdict)
    if needs_review:
        match_class = MatchClass.NEEDS_REVIEW

    conflicts = []
    if candidate is not None and match_class != MatchClass.NO_MATCH:
        conflicts = listing_conflicts(candidate.raw_payload_ref or {}, comp_rec.raw_payload_ref or {})
        guarded = guard_auto_match(match_class, conflicts)
        if guarded != match_class:
            match_class = guarded
            response["verdict"] = "NEEDS_REVIEW"  # older clients must not read a blocked result as a match
            response["reasoning"] = "Hard conflicts block an automatic match: " + "; ".join(
                f"{c.field} ({c.ours} / {c.theirs})" for c in conflicts)

    # Quarantine: a record with hostile or unapproved content never gives an accepted match.
    flags = content_flags(comp_rec, candidate)
    if flags and match_class != MatchClass.NO_MATCH:
        match_class = MatchClass.NEEDS_REVIEW
        response["verdict"] = "NEEDS_REVIEW" if verdict not in WARNING_VERDICTS else verdict
        response["reasoning"] = "Listing content needs review: " + ", ".join(flags)
        agentic_evidence = None
        if response.get("agentic_intelligence"):
            response["agentic_intelligence"] = None
    response["content_flags"] = flags

    # Change signals: a suspect price move or stock contradiction waits for a person before any acceptance.
    if signals and signals.review_reasons and match_class != MatchClass.NO_MATCH:
        match_class = MatchClass.NEEDS_REVIEW
        if response["verdict"] not in WARNING_VERDICTS:
            response["verdict"] = "NEEDS_REVIEW"
        response["reasoning"] = "Observed changes need review: " + ", ".join(signals.review_reasons)

    matched = candidate is not None and match_class != MatchClass.NO_MATCH
    decision = MatchDecision(
        decision_id=f"md_{uuid.uuid4().hex}",
        competitor_listing_id=comp_rec.sku,
        internal_sku=candidate.sku if matched else None,
        match_class=match_class,
        proposed_class=proposed_class,
        tier=tier,
        confidence=min(1.0, max(0.0, response["confidence"])),
        feature_scores=features or {},
        evidence=[MatchEvidence(kind="reasoning", detail=response["reasoning"])],
        conflicts=conflicts,
        model_version=f"{llm.model}/{llm.prompt_version}" if llm and llm.used else MODEL_VERSIONS[tier],
    )
    listings = {"competitor_listing": comp_rec.raw_payload_ref}
    if candidate is not None:
        listings["internal_product"] = candidate.raw_payload_ref
    # The exact price and availability that this decision saw, kept with the source records.
    listings["price_evidence"] = {key: response.get(key) for key in (
        "competitor_effective_price", "competitor_comparison_price", "price_breakdown", "internal_price_breakdown",
        "availability", "signal_review_reasons")}
    queued = match_class == MatchClass.NEEDS_REVIEW and candidate is not None
    with state.observations.transaction():  # never a NEEDS_REVIEW record without its review task
        state.record_match_decision(decision, listings)
        if queued:
            response["resolution_tier"] = "ESCALATED_HITL"
            state.hitl_queue.enqueue_task(
                competitor_sku=comp_rec.sku,
                internal_sku_candidate=candidate.sku,
                tau_score=response["confidence"],
                escalation_reason=response["reasoning"],
                agentic_evidence=agentic_evidence,
                decision_id=decision.decision_id,
            )
    # "rules" unless a real model proposal was applied; "llm" gives the details for the agentic tier.
    response["answer_source"] = "model" if llm and llm.used else "rules"
    response["llm"] = llm.model_dump() if llm else None
    response["match_class"] = match_class.value
    response["match_decision"] = decision.model_dump(mode="json")
    return response, queued


def _price_view(comp_rec: NormalizedProductRecord, internal_rec: Optional[NormalizedProductRecord],
                signals: ListingSignals) -> Dict[str, Any]:
    """The price, availability and signal fields of an analysis response."""
    quote = comp_rec.price
    compared = quote.for_pack(internal_rec.pack_size) if internal_rec else None
    return {
        "competitor_effective_price": comp_rec.effective_price,
        # The competitor price for the number of items in our pack: the figure that is compared with ours.
        "competitor_comparison_price": None if compared is None else float(compared),
        "price_breakdown": quote.model_dump(mode="json"),
        "internal_price_breakdown": internal_rec.price.model_dump(mode="json") if internal_rec else None,
        "availability": comp_rec.availability.model_dump(mode="json"),
        "price_changes": [c.model_dump(mode="json") for c in signals.price_changes],
        "availability_changes": [c.model_dump(mode="json") for c in signals.availability_changes],
        "hypotheses": [h.model_dump(mode="json") for h in signals.hypotheses],
        "signal_review_reasons": signals.review_reasons,
    }


def _anomaly(state, comp_rec: NormalizedProductRecord,
             internal_rec: Optional[NormalizedProductRecord]) -> Optional[Dict[str, Any]]:
    """The price anomaly check, only when both prices exist and compare."""
    if internal_rec is None or internal_rec.effective_price is None:
        return None
    compared = comp_rec.price.for_pack(internal_rec.pack_size)
    if compared is None:
        return None
    raw = internal_rec.raw_payload_ref or {}
    return state.anomaly_detector.evaluate_price_change(
        internal_price=internal_rec.effective_price,
        internal_cogs=float(raw.get("cost_of_goods", internal_rec.effective_price * 0.55)),
        competitor_price=float(compared),
    ).model_dump()


@router.get("/decisions/{decision_id}", response_model=MatchDecision, dependencies=[Depends(can_read)])
async def get_match_decision(decision_id: str, request: Request):
    """One stored match decision, with its reviewer override history."""
    decision = get_app_state(request).match_decisions.get(decision_id)
    if decision is None:
        raise HTTPException(status_code=404, detail=f"Unknown match decision '{decision_id}'")
    return decision


@router.post("/analyze", dependencies=[Depends(can_analyze)])
async def analyze_competitor_sku(req: IntelligenceRequest, request: Request):
    """
    Executes the complete Four-Tier Hybrid Resolution Pipeline:
      Tier 1: Deterministic GTIN + honeypot rules
      Tier 2: Bi-Encoder retrieval + Cross-Encoder scoring
      Tier 3: Multi-agent AI arbitration (if 0.65 <= tau < 0.92)
      Tier 4: HITL escalation (if 0.40 <= tau < 0.65, contradictory or low confidence)
    Below tau = 0.40 the result is NO_INTERNAL_EQUIVALENT. Below tau = 0.65 no match is accepted:
    the agents only report warnings (phantom stock, contradictory listing), which go to HITL.
    """
    t0 = time.time()
    # State retrieved via proper FastAPI dependency injection — no circular import
    state = get_app_state(request)

    # 1. Resolve competitor payload
    comp_data: Optional[Dict[str, Any]] = state.competitor_raw_dict.get(req.competitor_sku)
    if not comp_data:
        raise HTTPException(status_code=404, detail=f"Competitor SKU '{req.competitor_sku}' not found in catalog")

    pricing = QuoteRequest(quantity=req.quantity, assume_conditions=req.assume_conditions,
                           include_shipping=req.include_shipping)
    comp_rec: NormalizedProductRecord = state.normalizer.normalize_competitor_payload(comp_data, pricing)
    signals = state.signals(comp_rec.sku)

    # 2. TIER 1: Deterministic Rules
    rule_res: RuleResolution = state.rule_engine.evaluate(comp_rec)

    if rule_res.is_resolved and not req.force_agentic:
        target_sku = rule_res.internal_sku
        target_rec = state.internal_dict.get(target_sku) if target_sku else None

        # Use real internal product price for anomaly detection — NOT a hardcoded value
        internal_price = target_rec.effective_price if target_rec else None
        anomaly_rep = _anomaly(state, comp_rec, target_rec)

        duration = round((time.time() - t0) * 1000, 2)
        response = {
            "competitor_sku": comp_rec.sku,
            "resolution_tier": "TIER_1_DETERMINISTIC",
            "verdict": rule_res.verdict or "RESOLVED",
            "confidence": rule_res.confidence,
            "target_internal_sku": target_sku,
            "target_internal_title": target_rec.title_clean if target_rec else None,
            **_price_view(comp_rec, target_rec, signals),
            "internal_price": internal_price,
            "price_anomaly": anomaly_rep,
            "reasoning": rule_res.reason,
            "duration_ms": duration,
            "agentic_intelligence": None,
            "ml_candidates": [],
        }
        response, queued = _finalize(state, comp_rec, response, MatchTier.DETERMINISTIC, candidate=target_rec,
                                     signals=signals)
        state.metrics_engine.record_analysis(
            verdict=response["verdict"], was_hitl_escalated=queued, duration_ms=duration)
        return response

    # 3. TIER 2: Classical ML (Bi-Encoder + Cross-Encoder)
    candidates = state.bi_encoder.retrieve_candidates(comp_rec, top_k=req.top_k_candidates)

    scored_candidates = []
    top_candidate = None
    for sku, sim, internal_rec in candidates:
        pair_score = state.cross_encoder.score_pair(comp_rec, internal_rec, sim)
        if not math.isfinite(pair_score.score):
            logger.warning("Skipping candidate with non-finite score", internal_sku=sku)
            continue
        scored_candidates.append(pair_score.model_dump())
        # Strict ">" keeps the earlier retrieval rank on a tie.
        if top_candidate is None or pair_score.score > top_candidate[1].score:
            top_candidate = (internal_rec, pair_score)

    if not top_candidate:
        duration = round((time.time() - t0) * 1000, 2)
        response = {
            "competitor_sku": comp_rec.sku,
            "resolution_tier": "TIER_2_CLASSICAL_ML",
            "verdict": "NO_INTERNAL_EQUIVALENT",
            "confidence": 0.0,
            "target_internal_sku": None,
            **_price_view(comp_rec, None, signals),
            "reasoning": (
                "No retrieved candidate received a valid score."
                if candidates
                else "No compatible candidates surfaced by retrieval engine."
            ),
            "duration_ms": duration,
            "agentic_intelligence": None,
            "ml_candidates": [],
        }
        return _finalize(state, comp_rec, response, MatchTier.CLASSICAL_ML, signals=signals)[0]

    best_internal, best_score = top_candidate
    features = {"tau": best_score.score, **best_score.feature_compatibility}

    # Anomaly detection using REAL internal product data — fixed hardcoded values bug
    internal_raw = best_internal.raw_payload_ref or {}
    internal_cogs = float(internal_raw.get("cost_of_goods", (best_internal.effective_price or 0.0) * 0.55))
    anomaly_rep = _anomaly(state, comp_rec, best_internal)

    # Tier 2 auto-commit (tau >= 0.92)
    if best_score.decision == DecisionSplit.AUTO_COMMIT and not req.force_agentic:
        duration = round((time.time() - t0) * 1000, 2)
        response = {
            "competitor_sku": comp_rec.sku,
            "resolution_tier": "TIER_2_CLASSICAL_ML",
            "verdict": "DIRECT_SUBSTITUTE",
            "confidence": best_score.score,
            "target_internal_sku": best_internal.sku,
            "target_internal_title": best_internal.title_clean,
            **_price_view(comp_rec, best_internal, signals),
            "internal_price": best_internal.effective_price,
            "price_anomaly": anomaly_rep,
            "reasoning": f"High-confidence semantic equivalence (tau = {best_score.score}). Auto-committed.",
            "duration_ms": duration,
            "agentic_intelligence": None,
            "ml_candidates": scored_candidates,
        }
        response, queued = _finalize(state, comp_rec, response, MatchTier.CLASSICAL_ML, candidate=best_internal,
                                     features=features, signals=signals)
        state.metrics_engine.record_analysis(
            verdict=response["verdict"], was_hitl_escalated=queued, duration_ms=duration)
        return response

    # 4. TIER 3: Multi-Agent AI. Below the escalation threshold the agents can only raise a warning.
    intelligence: ComprehensiveAgentIntelligence = await state.supervisor.execute_reasoning_flow(
        competitor_rec=comp_rec,
        candidate_internal_rec=best_internal,
        initial_tau=best_score.score,
        internal_cogs=internal_cogs,
    )
    duration = round((time.time() - t0) * 1000, 2)

    # 5. Routing policy: an agent verdict cannot turn a low score into a match.
    below_threshold = best_score.decision in (DecisionSplit.HUMAN_REVIEW, DecisionSplit.REJECT)
    verdict = intelligence.verdict
    reasoning = intelligence.reasoning_summary
    if below_threshold and verdict not in WARNING_VERDICTS:
        if best_score.decision == DecisionSplit.REJECT:
            verdict = "NO_INTERNAL_EQUIVALENT"
            reasoning = (
                f"The best candidate score {best_score.score} is below the reject threshold "
                f"{state.cross_encoder.reject_threshold}."
            )
        else:
            verdict = "NEEDS_REVIEW"
            reasoning = (
                f"The candidate score {best_score.score} is below the escalation threshold "
                f"{state.cross_encoder.escalation_threshold}. A human must review the match."
            )
    no_match = verdict == "NO_INTERNAL_EQUIVALENT"

    # 6. Borderline, contradictory, warning or low-confidence outcomes need a human
    needs_review = not no_match and (
        below_threshold
        or verdict in WARNING_VERDICTS
        or intelligence.confidence < state.cross_encoder.escalation_threshold
    )
    response = {
        "competitor_sku": comp_rec.sku,
        "resolution_tier": "TIER_2_CLASSICAL_ML" if no_match else "TIER_3_AGENTIC",
        "verdict": verdict,
        "confidence": intelligence.confidence,
        "target_internal_sku": None if no_match else best_internal.sku,
        "target_internal_title": None if no_match else best_internal.title_clean,
        **_price_view(comp_rec, None if no_match else best_internal, signals),
        "internal_price": None if no_match else best_internal.effective_price,
        "price_anomaly": None if no_match else anomaly_rep,
        "reasoning": reasoning,
        "duration_ms": duration,
        "agentic_intelligence": None if no_match else intelligence.model_dump(),
        "ml_candidates": scored_candidates,
    }
    response, queued = _finalize(
        state, comp_rec, response, MatchTier.AGENTIC, candidate=None if no_match else best_internal,
        proposed=intelligence.verdict, features=features, needs_review=needs_review,
        agentic_evidence=intelligence.model_dump(exclude={"execution_trace"}),
        llm=intelligence.resolution.llm, signals=signals,
    )
    accepted = not no_match and response["match_class"] != MatchClass.NEEDS_REVIEW.value

    state.metrics_engine.record_analysis(
        verdict=response["verdict"],
        was_agentic=True,
        was_hitl_escalated=queued,
        plan_optimality=intelligence.plan_optimality_ratio,
        gross_margin_protected=intelligence.strategy.gross_margin_protected_usd if accepted else 0.0,
        reflection_applied=intelligence.resolution.reflection_applied,
        llm_status=intelligence.resolution.llm.status,
        tool_success=len(intelligence.resolution.tools_executed),
        duration_ms=duration,
    )
    return response


@router.get("/stream", dependencies=[Depends(can_analyze)])
async def stream_reasoning(
    request: Request,
    competitor_sku: Optional[str] = Query(None, description="Competitor SKU to stream thoughts for"),
    sku: Optional[str] = Query(None, description="Alias for competitor_sku"),
):
    """Server-Sent Events (SSE) streaming endpoint for live agent thought trajectories."""
    state = get_app_state(request)
    target_sku = competitor_sku or sku or "ZEN-TV-65-OLED"

    comp_data = state.competitor_raw_dict.get(target_sku)
    if not comp_data and state.competitor_raw_list:
        comp_data = next((c for c in state.competitor_raw_list if c.get("competitor_sku") == target_sku), None)
        if not comp_data:
            comp_data = state.competitor_raw_list[0]

    if not comp_data:
        from retail_intel.data_engineering.dataset_generator import DatasetGenerator
        gen = DatasetGenerator()
        ds = gen.generate_large_scale_dataset(20000)
        state.publish_catalog(ds["internal_catalog"], ds["competitor_catalog"])
        comp_data = state.competitor_raw_dict.get(target_sku, ds["competitor_catalog"][0])

    comp_rec = state.normalizer.normalize_competitor_payload(comp_data)
    candidates = state.bi_encoder.retrieve_candidates(comp_rec, top_k=1)
    if candidates:
        best_internal = candidates[0][2]
    elif state.internal_dict:
        best_internal = list(state.internal_dict.values())[0]
    else:
        # Fallback to normalized internal item
        best_internal = state.normalizer.normalize_internal_product(state.internal_raw_list[0])

    cogs_val = float((best_internal.raw_payload_ref or {}).get(
        "cost_of_goods", (best_internal.effective_price or 0.0) * 0.55))

    async def event_generator():
        """True incremental SSE: yields each step as it completes (not buffered)."""
        try:
            async for event in state.supervisor.stream_reasoning_steps(
                comp_rec,
                best_internal,
                initial_tau=0.78,
                internal_cogs=cogs_val,
            ):
                payload = json.dumps(event)
                yield f"data: {payload}\n\n"
        except Exception as exc:
            logger.error("SSE stream encountered error", error=str(exc))
            err_payload = json.dumps({"type": "error", "data": {"message": str(exc)}})
            yield f"data: {err_payload}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
