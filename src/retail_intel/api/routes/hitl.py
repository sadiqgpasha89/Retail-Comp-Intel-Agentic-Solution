"""HITL controller: review queue and analyst decision submissions."""

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from retail_intel.api.auth import Principal, can_analyze, can_read
from retail_intel.api.dependencies import get_app_state
from retail_intel.core.logging import get_logger
from retail_intel.domain.match_classes import PRICE_COMPARABLE, MatchClass
from retail_intel.hitl.review_queue import HITLDecision, HITLTask

logger = get_logger("api.routes.hitl")
router = APIRouter(prefix="/api/v1/hitl", tags=["hitl"])


class HITLResolveRequest(BaseModel):
    decision: str = "APPROVE"
    notes: Optional[str] = ""
    override_target_sku: Optional[str] = None
    match_class: Optional[MatchClass] = None


def _decide(state, decision: HITLDecision, reviewer: str) -> HITLTask:
    """Records the analyst decision and adds it to the override history of the match decision."""
    if decision.override_target_sku and decision.override_target_sku not in state.internal_dict:
        raise HTTPException(status_code=422, detail=f"Unknown internal SKU '{decision.override_target_sku}'")
    with state.observations.transaction():
        task = state.hitl_queue.submit_decision(decision)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task '{decision.task_id}' not found")
        if decision.decision in ("APPROVE", "REJECT", "OVERRIDE"):
            task = state.hitl_queue.set_reviewer(task.task_id, reviewer)
            record = state.match_decisions.get(task.decision_id) if task.decision_id else None
            if record:
                if decision.decision == "REJECT":
                    new_class = MatchClass.NO_MATCH
                elif decision.match_class:
                    new_class = decision.match_class
                elif record.proposed_class in PRICE_COMPARABLE:
                    new_class = record.proposed_class
                else:
                    new_class = MatchClass.DIRECT_SUBSTITUTE  # the weakest class that allows price comparison
                record.apply_override(
                    reviewer,
                    new_class,
                    decision.analyst_notes or decision.decision,
                    internal_sku=decision.override_target_sku,
                )
                state.match_decisions[record.decision_id] = record
                state.audit_log.record(
                    reviewer,
                    "match_override",
                    "match_decision",
                    record.decision_id,
                    {"decision": decision.decision, "class": new_class.value},
                )
    # Feed into Page-Hinkley concept drift test
    state.drift_radar.record_match_feedback(is_correct=(decision.decision in ["APPROVE", "CONFIRM"]))
    return task


@router.get("/queue", response_model=List[HITLTask], dependencies=[Depends(can_read)])
async def get_hitl_queue(request: Request):
    """Returns pending ambiguous SKU matches requiring human merchant review."""
    state = get_app_state(request)
    # Only real escalations appear here (Tier-3 results that need a human). No demo tasks are injected.
    return state.hitl_queue.get_pending_tasks()


@router.post("/decision", response_model=HITLTask)
async def submit_hitl_decision(decision: HITLDecision, request: Request, principal: Principal = Depends(can_analyze)):
    """Submits analyst approval, rejection, or manual override."""
    return _decide(get_app_state(request), decision, principal.subject)


@router.post("/resolve/{task_id}")
async def resolve_hitl_task(
    task_id: str, req: HITLResolveRequest, request: Request, principal: Principal = Depends(can_analyze)
):
    """Convenience endpoint resolving HITL task by task_id in path."""
    decision = HITLDecision(
        task_id=task_id,
        decision=req.decision,
        analyst_notes=req.notes or "Resolved via dashboard",
        override_target_sku=req.override_target_sku,
        match_class=req.match_class,
    )
    return _decide(get_app_state(request), decision, principal.subject)
