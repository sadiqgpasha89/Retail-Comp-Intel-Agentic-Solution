"""Catalog controller: internal products and competitor inventory listings."""

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from retail_intel.core.logging import get_logger
from retail_intel.api.auth import can_read
from retail_intel.api.dependencies import get_app_state
from retail_intel.domain.listing_price import listing_availability
from retail_intel.domain.listing_signals import ListingSignals

logger = get_logger("api.routes.catalog")
router = APIRouter(prefix="/api/v1/catalog", tags=["catalog"])


@router.get("/internal", response_model=List[Dict[str, Any]], dependencies=[Depends(can_read)])
async def list_internal_catalog(request: Request):
    """Lists enterprise internal products."""
    state = get_app_state(request)
    return state.internal_raw_list


@router.get("/competitor", response_model=List[Dict[str, Any]], dependencies=[Depends(can_read)])
async def list_competitor_catalog(request: Request):
    """Lists competitor products with their canonical price, its breakdown, and the availability state."""
    state = get_app_state(request)
    return [_listing_view(state, item) for item in state.competitor_raw_list]


@router.get("/competitor/{listing_id}/signals", response_model=ListingSignals, dependencies=[Depends(can_read)])
async def get_listing_signals(listing_id: str, request: Request):
    """Price and availability history of one listing, the detected changes and labelled hypotheses."""
    state = get_app_state(request)
    if listing_id not in state.competitor_raw_dict:
        raise HTTPException(status_code=404, detail=f"Competitor SKU '{listing_id}' not found in catalog")
    return state.signals(listing_id)


def _listing_view(state, item: Dict[str, Any]) -> Dict[str, Any]:
    quote = state.quote(item)
    availability = listing_availability(item)
    view = {k: v for k, v in item.items() if k != "final_effective_price"}  # a legacy input, never a price
    view.update(
        effective_price=None if quote.effective_price is None else float(quote.effective_price),
        price=quote.model_dump(mode="json"),
        stock_status=availability.state.value,
        availability=availability.model_dump(mode="json"),
    )
    return view
