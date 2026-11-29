"""API Routes for Retail Merchandising Recommendations & Strategic Directives."""

import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from retail_intel.api.auth import Principal, can_analyze, can_approve, can_read
from retail_intel.api.dependencies import get_app_state
from retail_intel.core.config import settings
from retail_intel.core.logging import get_logger
from retail_intel.data_engineering.dataset_generator import DatasetGenerator
from retail_intel.datascience.recommendation_engine import (
    MerchandisingAction,
    RecommendationsSummary,
    recommendation_engine,
)
from retail_intel.domain.economics import configured_floor, map_price, unit_cost
from retail_intel.domain.listing_price import listing_availability
from retail_intel.domain.recommendations import (
    InvalidTransition,
    NotAuthorized,
    PolicyBlocked,
    Recommendation,
    RecStatus,
    RecType,
    SkuContext,
    WorkflowError,
    WritesDisabled,
)

logger = get_logger("api.routes.recommendations")
router = APIRouter(prefix="/api/v1/recommendations", tags=["Executive Recommendations"])


class OrchestrateRecommendationRequest(BaseModel):
    competitor_sku: Optional[str] = Field(None, description="Specific competitor SKU to arbitrate")
    force_refresh: bool = Field(default=False, description="Re-run full catalog generation")


class DecisionRequest(BaseModel):
    notes: str = ""


class RejectRequest(BaseModel):
    reason: str


class ExecuteRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=8)
    dry_run: bool = True


class OutcomeRequest(BaseModel):
    measured: Dict[str, Any]


_ACTION_TO_TYPE = {
    "AUTO_REPRICE_VOLUME_DEFENSE": RecType.REVIEW_PRICE,
    "HOLD_MARGIN_PHANTOM_DEFENSE": RecType.HOLD_PRICE,
    "ENFORCE_MAP_POLICY": RecType.ESCALATE_COMPLIANCE,
    "OEM_PRIVATE_LABEL_ARBITRAGE": RecType.SOURCE_EQUIVALENT,
    "BASKET_BUILDER_BUNDLE": RecType.EVALUATE_PROMOTION,
    "VERIFY_BEFORE_PRICING": RecType.INVESTIGATE,
}
_PRICE_TYPES = {RecType.REVIEW_PRICE, RecType.HOLD_PRICE, RecType.EVALUATE_PROMOTION}


def _stable_id(a: MerchandisingAction) -> str:
    # A changed competitor price, availability, cost or estimate is a new recommendation,
    # not an edit of an approved one.
    inputs = a.estimate.provenance.get("evidence_ref") if a.estimate else None
    key = "|".join(
        str(part)
        for part in (
            a.action_type,
            a.internal_sku,
            a.competitor_sku,
            a.competitor_price,
            a.competitor_availability,
            a.cogs,
            a.recommended_price,
            inputs,
        )
    )
    return "rec_" + hashlib.sha256(key.encode()).hexdigest()[:16]


def _generate(state, internal, competitor) -> RecommendationsSummary:
    return recommendation_engine.generate_recommendations(
        internal,
        competitor,
        fx=state.fx_rates(),
        economics=state.economics,
        review_reasons=lambda listing_id: state.signals(listing_id).review_reasons,
    )


def _register(state, actions: List[MerchandisingAction]) -> None:
    """Idempotently turn engine output into governed Recommendations (status PROPOSED)."""
    for a in actions:
        a.workflow_id = _stable_id(a)
        evidence_uri, _ = state.observations.put_evidence(
            {
                "competitor_listing_id": a.competitor_sku,
                "price": a.price_breakdown,
                "availability": a.competitor_availability,
            }
        )
        rec_type = _ACTION_TO_TYPE.get(a.action_type, RecType.INVESTIGATE)
        price_action = rec_type in _PRICE_TYPES
        cur = Decimal(str(a.internal_price))
        prop = Decimal(str(a.recommended_price)) if price_action else None
        state.workflow.propose(
            Recommendation(
                recommendation_id=a.workflow_id,
                tenant_id=state.tenant_id,
                rec_type=rec_type,
                internal_sku=a.internal_sku,
                competitor_listing_id=a.competitor_sku,
                currency="USD",
                current_price=cur,
                proposed_price=prop,
                competitor_price=Decimal(str(a.competitor_price)),
                competitor_availability=a.competitor_availability,
                price_breakdown=a.price_breakdown,
                evidence_ids=[evidence_uri],
                rationale=a.strategic_rationale,
                assumptions=[
                    "Demo/synthetic catalog data; a record without a currency is read as USD and flagged.",
                    "Engine rationale is a hypothesis, not a verified competitor intent.",
                ],
                estimate=a.estimate,
                estimate_gap=a.estimate_gap,
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            ),
            actor="recommendation_engine",
        )


def _context_for(state, rec: Recommendation) -> SkuContext:
    raw = next((i for i in state.internal_raw_list if i.get("sku") == rec.internal_sku), None)
    if raw is None:
        raise HTTPException(status_code=409, detail=f"Internal SKU {rec.internal_sku} is not in the active catalog")
    cost = unit_cost(raw, state.economics(rec.internal_sku), settings.economics_max_age_days)
    inv = raw.get("inventory_units")
    competitor: Dict[str, Any] = {}
    if rec.competitor_listing_id:  # also for a recommendation stored before these facts were recorded
        listing = state.competitor_raw_dict.get(rec.competitor_listing_id)
        quote = state.quote(listing) if listing else None
        competitor = {
            "competitor_checked": True,
            "competitor_price": quote.effective_price if quote else None,
            "competitor_availability": listing_availability(listing or {}).state,
            "competitor_review_reasons": state.signals(rec.competitor_listing_id).review_reasons,
        }
    return SkuContext(
        **competitor,
        internal_sku=rec.internal_sku,
        price=Decimal(str(raw["current_price"])),
        currency="USD",
        cogs=cost.unit_cost,
        price_floor=configured_floor(raw),
        inventory_units=int(inv) if inv is not None else None,
        map_price=map_price(raw),
    )


def _http(exc: WorkflowError) -> HTTPException:
    if isinstance(exc, NotAuthorized):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, PolicyBlocked):
        return HTTPException(
            status_code=422,
            detail={
                "error": "POLICY_BLOCKED",
                "violations": [v.model_dump() for v in exc.violations],
            },
        )
    if isinstance(exc, WritesDisabled):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, InvalidTransition):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=404 if str(exc).startswith("Unknown") else 400, detail=str(exc))


@router.get("", response_model=RecommendationsSummary, dependencies=[Depends(can_read)])
async def get_merchandising_recommendations(
    request: Request,
    category: Optional[str] = Query(None, description="Filter by retail category"),
    urgency: Optional[str] = Query(None, description="Filter by urgency: IMMEDIATE, HIGH, MEDIUM, STRATEGIC"),
    action_type: Optional[str] = Query(None, description="Filter by action type"),
):
    """Returns merchandising recommendations. A money estimate appears only where supplied inputs allow it."""
    state = get_app_state(request)

    internal = state.internal_raw_list
    competitor = state.competitor_raw_list

    if not internal or not competitor:
        gen = DatasetGenerator()
        ds = gen.generate_large_scale_dataset(20000)
        internal = ds["internal_catalog"]
        competitor = ds["competitor_catalog"]
        state.publish_catalog(internal, competitor)

    summary = _generate(state, internal, competitor)
    _register(state, summary.top_actions)

    # Filter actions if query parameters provided
    filtered_actions = summary.top_actions
    if category and category.lower() != "all":
        filtered_actions = [a for a in filtered_actions if a.category.lower() == category.lower()]
    if urgency and urgency.lower() != "all":
        filtered_actions = [a for a in filtered_actions if a.urgency.upper() == urgency.upper()]
    if action_type and action_type.lower() != "all":
        filtered_actions = [a for a in filtered_actions if a.action_type.upper() == action_type.upper()]

    summary.top_actions = filtered_actions
    return summary


@router.get("/summary", dependencies=[Depends(can_read)])
async def get_executive_kpis(request: Request):
    """Returns top-level commercial executive KPIs for C-suite briefings."""
    state = get_app_state(request)

    internal = state.internal_raw_list
    competitor = state.competitor_raw_list

    if not internal or not competitor:
        gen = DatasetGenerator()
        ds = gen.generate_large_scale_dataset(20000)
        internal = ds["internal_catalog"]
        competitor = ds["competitor_catalog"]
        state.publish_catalog(internal, competitor)

    summary = _generate(state, internal, competitor)

    return {
        "price_actions_with_estimate": summary.price_actions_with_estimate,
        "price_actions_missing_inputs": summary.price_actions_missing_inputs,
        "average_price_index": summary.average_price_index,
        "total_active_recommendations": summary.total_active_recommendations,
        "immediate_actions_count": summary.immediate_actions_count,
        "competitor_count": summary.competitor_count,
        "categories": summary.category_breakdown,
    }


@router.post("/orchestrate", dependencies=[Depends(can_analyze)])
async def orchestrate_multi_agent_recommendation(
    req: OrchestrateRecommendationRequest,
    request: Request,
):
    """
    Triggers multi-agent reasoning flow (Supervisor, Promo, Matcher, Strategy agents)
    for a specific competitor SKU or synthesizes fresh directives across the catalog.
    """
    state = get_app_state(request)

    sku = req.competitor_sku
    if not sku:
        # Pick first competitor SKU or fallback
        if state.competitor_raw_list:
            sku = state.competitor_raw_list[0].get("competitor_sku", "ZEN-TV-65-OLED")
        else:
            sku = "ZEN-TV-65-OLED"

    comp_data = state.competitor_raw_dict.get(sku)
    if not comp_data and state.competitor_raw_list:
        comp_data = state.competitor_raw_list[0]
        sku = comp_data.get("competitor_sku", sku)

    if not comp_data:
        raise HTTPException(status_code=404, detail=f"Competitor SKU '{sku}' not found in catalog")

    comp_rec = state.normalizer.normalize_competitor_payload(comp_data)
    candidates = state.bi_encoder.retrieve_candidates(comp_rec, top_k=1)
    best_internal = candidates[0][2] if candidates else list(state.internal_dict.values())[0]

    cogs = state.unit_cost(best_internal.raw_payload_ref or {})

    # Execute full multi-agent reasoning flow
    intelligence = await state.supervisor.execute_reasoning_flow(
        competitor_rec=comp_rec,
        candidate_internal_rec=best_internal,
        initial_tau=0.78,
        internal_cogs=cogs,
    )

    # Formulate dynamic recommendation directive from agent output
    directive_action = "AUTO_REPRICE_VOLUME_DEFENSE"
    urgency = "HIGH"
    signals = state.signals(sku)
    unverified = ("AVAILABILITY_UNVERIFIED", "PRICE_NOT_COMPARABLE", "NOT_YET_AVAILABLE", "COST_UNKNOWN")
    if signals.review_reasons or intelligence.strategy.causal_intent in unverified:
        directive_action = "VERIFY_BEFORE_PRICING"
    elif intelligence.strategy.causal_intent == "PHANTOM_STOCK_LURE":
        directive_action = "HOLD_MARGIN_PHANTOM_DEFENSE"
        urgency = "IMMEDIATE"
    elif intelligence.verdict == "EQUIVALENT_PRIVATE_LABEL":
        directive_action = "OEM_PRIVATE_LABEL_ARBITRAGE"
        urgency = "STRATEGIC"
    elif intelligence.verdict == "CONTRADICTORY_LISTING":
        directive_action = "ENFORCE_MAP_POLICY"
        urgency = "HIGH"

    return {
        "status": "ORCHESTRATED",
        "competitor_sku": sku,
        "target_internal_sku": best_internal.sku,
        "verdict": intelligence.verdict,
        "confidence": intelligence.confidence,
        "causal_intent": intelligence.strategy.causal_intent,
        "recommended_action": intelligence.strategy.recommended_action,
        "competitor_effective_price": intelligence.effective_competitor_price,
        "availability": comp_rec.availability.model_dump(mode="json"),
        "price_breakdown": comp_rec.price.model_dump(mode="json"),
        "signal_review_reasons": signals.review_reasons,
        "price_gap_per_unit_usd": intelligence.strategy.price_gap_per_unit_usd,
        "unit_cost_usd": intelligence.strategy.unit_cost_usd,
        "directive_action": directive_action,
        "urgency": urgency,
        "strategic_briefing": intelligence.strategy.strategic_briefing,
        "reasoning_summary": intelligence.reasoning_summary,
        "plan_optimality_ratio": intelligence.plan_optimality_ratio,
        "total_steps_executed": intelligence.total_steps_executed,
    }


@router.get("/workflow", dependencies=[Depends(can_read)])
async def list_workflow(request: Request, status: Optional[RecStatus] = None):
    """Governed recommendations and their lifecycle state (PROPOSED -> ... -> MEASURED)."""
    state = get_app_state(request)
    return [r.model_dump(mode="json") for r in state.workflow.list(status)]


@router.get("/workflow/{rec_id}", dependencies=[Depends(can_read)])
async def get_workflow_item(rec_id: str, request: Request):
    state = get_app_state(request)
    try:
        return state.workflow.get(rec_id).model_dump(mode="json")
    except WorkflowError as e:
        raise _http(e)


@router.post("/{rec_id}/review")
async def review_recommendation(
    rec_id: str, body: DecisionRequest, request: Request, principal: Principal = Depends(can_analyze)
):
    state = get_app_state(request)
    try:
        return state.workflow.review(rec_id, principal.subject, principal.role, body.notes).model_dump(mode="json")
    except WorkflowError as e:
        raise _http(e)


@router.post("/{rec_id}/approve")
async def approve_recommendation(
    rec_id: str, body: DecisionRequest, request: Request, principal: Principal = Depends(can_read)
):
    """Approval is a *decision record only*: it runs the policy checks (margin floor, MAP, bounds, ...) and
    never changes a price anywhere. Execution is a separate, dry-run-by-default step.

    The route admits every role on purpose: the workflow permits approver roles only and audits each denial."""
    state = get_app_state(request)
    try:
        rec = state.workflow.get(rec_id)
        return state.workflow.approve(
            rec_id, principal.subject, principal.role, _context_for(state, rec), body.notes
        ).model_dump(mode="json")
    except WorkflowError as e:
        raise _http(e)


@router.post("/{rec_id}/reject")
async def reject_recommendation(
    rec_id: str, body: RejectRequest, request: Request, principal: Principal = Depends(can_analyze)
):
    state = get_app_state(request)
    try:
        return state.workflow.reject(rec_id, principal.subject, principal.role, body.reason).model_dump(mode="json")
    except WorkflowError as e:
        raise _http(e)


@router.post("/{rec_id}/execute")
async def execute_recommendation(
    rec_id: str, body: ExecuteRequest, request: Request, principal: Principal = Depends(can_approve)
):
    """Dry-run by default and idempotent per key. A real write needs WRITES_ENABLED=true *and* a configured
    write integration; neither ships with this repo, so `dry_run=false` is refused (409)."""
    state = get_app_state(request)
    try:
        return state.workflow.execute(rec_id, principal.subject, body.idempotency_key, dry_run=body.dry_run)
    except WorkflowError as e:
        raise _http(e)


@router.post("/{rec_id}/outcome")
async def record_outcome(
    rec_id: str, body: OutcomeRequest, request: Request, principal: Principal = Depends(can_analyze)
):
    state = get_app_state(request)
    try:
        return state.workflow.record_outcome(rec_id, principal.subject, body.measured).model_dump(mode="json")
    except WorkflowError as e:
        raise _http(e)
