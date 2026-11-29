"""Metrics controller: returns live 5-Plane telemetry."""

from fastapi import APIRouter, Depends, Request

from retail_intel.core.logging import get_logger
from retail_intel.api.auth import can_read
from retail_intel.api.dependencies import get_app_state
from retail_intel.metrics.engine import Comprehensive5PlaneMetrics

logger = get_logger("api.routes.metrics")
router = APIRouter(prefix="/api/v1/metrics", tags=["metrics"])


@router.get("", response_model=Comprehensive5PlaneMetrics, response_model_exclude_none=True, dependencies=[Depends(can_read)])
async def get_metrics(request: Request):
    """Returns real-time aggregated metrics across Business, Agentic, RAG, ML, and System planes."""
    state = get_app_state(request)
    prices = [
        c["final_effective_price"]
        for c in state.competitor_raw_list
        if c.get("final_effective_price") is not None
    ]
    drift_rep = state.drift_radar.run_comprehensive_audit(prices) if prices else None
    return state.metrics_engine.compute_metrics(
        psi_score=drift_rep.psi_score if drift_rep else None,
        wasserstein_dist=drift_rep.wasserstein_embedding_distance if drift_rep else None,
        active_catalog_size=len(state.competitor_raw_list),
        mapped_count=len(state.internal_records),
        dlq_depth=None,
    )
