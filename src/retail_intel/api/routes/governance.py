"""Governance routes: audit trail, source registry, listing import and as-of observation history.

These expose the domain layer (``retail_intel.domain``). Nothing here scrapes or contacts a competitor:
data enters only through an explicit upload against a registered, compliance-checked source.
"""

import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from retail_intel.api.auth import Principal, can_administer, can_analyze, can_approve, can_read
from retail_intel.api.dependencies import get_app_state
from retail_intel.collection.catalog_sync import SyncReport, sync_listings
from retail_intel.collection.cron import parse_cron
from retail_intel.collection.partner_feed import FeedError, check_feed_config
from retail_intel.core.logging import get_logger
from retail_intel.domain.economics import SkuEconomics, SkuEconomicsInput
from retail_intel.domain.pricing import FxRates
from retail_intel.domain.sources import (
    ComplianceError,
    CompetitorSource,
    ComplianceGate,
    import_listings,
)

logger = get_logger("api.routes.governance")
router = APIRouter(prefix="/api/v1", tags=["governance"])

MAX_IMPORT_BYTES = 5 * 1024 * 1024


class ImportSummary(BaseModel):
    run_id: str
    payload_hash: str
    rows_total: int
    observations_stored: int
    observations_duplicate: int
    rejected: List[Dict[str, Any]]
    catalog: Optional[SyncReport] = None  # effect on the catalog that the analysis reads
    quarantined_rows: List[int]
    source_id: str
    note: str = (
        "Rejected rows are reported, never silently repaired; quarantined rows are stored but excluded from decisions."
    )


@router.get("/audit", dependencies=[Depends(can_approve)])
async def list_audit(request: Request, entity_id: Optional[str] = None, limit: int = Query(200, ge=1, le=2000)):
    """Hash-chained audit events (newest last)."""
    state = get_app_state(request)
    events = state.audit_log.events(entity_id)
    return [e.model_dump(mode="json") for e in events[-limit:]]


@router.get("/audit/verify", dependencies=[Depends(can_approve)])
async def verify_audit(request: Request):
    """Recomputes the hash chain; `intact=false` means an event was altered, removed or reordered."""
    state = get_app_state(request)
    return {"intact": state.audit_log.verify(), "events": len(state.audit_log.events())}


@router.get("/sources", dependencies=[Depends(can_read)])
async def list_sources(request: Request, active_only: bool = False):
    state = get_app_state(request)
    if active_only:
        return [s.model_dump(mode="json") for s in state.source_registry.list_active(ComplianceGate())]
    return [s.model_dump(mode="json") for s in state.source_registry.list_all()]


@router.put("/sources/{source_id}")
async def upsert_source(
    source_id: str, source: CompetitorSource, request: Request, principal: Principal = Depends(can_administer)
):
    """Registers a source. Permission is NOT assumed: `policy.permitted` must be set to true with a documented
    `basis`, otherwise the compliance gate refuses every read from it."""
    if source.source_id != source_id:
        raise HTTPException(status_code=400, detail="source_id in path and body must match")
    state = get_app_state(request)
    try:
        if source.schedule_cron:
            parse_cron(source.schedule_cron)
        if source.feed:
            check_feed_config(source.feed, state.tenant_id)
    except (ValueError, FeedError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    state.source_registry.upsert(source)
    state.audit_log.record(
        principal.subject,
        "source_upsert",
        "source",
        source_id,
        {"type": source.source_type.value, "permitted": source.policy.permitted},
    )
    return source.model_dump(mode="json")


@router.post("/imports", response_model=ImportSummary)
async def import_listing_file(
    request: Request,
    source_id: str = Query(...),
    fmt: str = Query(..., pattern="^(csv|json)$"),
    principal: Principal = Depends(can_analyze),
):
    """Import a CSV/JSON listing file (raw request body) for a registered source."""
    state = get_app_state(request)
    source = state.source_registry.get(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail=f"Unknown source '{source_id}'")
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="Empty body")
    if len(body) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail=f"Import exceeds {MAX_IMPORT_BYTES} bytes")
    run_id = f"imp_{uuid.uuid4().hex[:12]}"
    gate = ComplianceGate()
    try:
        gate.assert_allowed(source, "read_listing")  # check permission before retaining anything
        evidence_uri, _ = state.observations.put_evidence(body, "text/csv" if fmt == "csv" else "application/json")
        result = import_listings(
            body, fmt, source, tenant_id=state.tenant_id, run_id=run_id, evidence_uri=evidence_uri, gate=gate
        )
    except ComplianceError as e:
        state.audit_log.record(principal.subject, "import_refused", "source", source_id, {"reason": str(e)})
        raise HTTPException(status_code=403, detail=str(e))
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(status_code=400, detail=f"Unparseable file: {e}")

    stored = sum(1 for o in result.observations if state.observations.append_observation(o))
    synced = sync_listings(state, source, [o.listing_id for o in result.observations if o.is_usable])
    state.audit_log.record(
        principal.subject,
        "import",
        "source",
        source_id,
        {
            "run_id": run_id,
            "payload_hash": result.payload_hash,
            "rows": result.rows_total,
            "stored": stored,
            "rejected": len(result.rejected),
        },
    )
    return ImportSummary(
        run_id=run_id,
        payload_hash=result.payload_hash,
        rows_total=result.rows_total,
        observations_stored=stored,
        observations_duplicate=len(result.observations) - stored,
        rejected=[r.model_dump() for r in result.rejected],
        quarantined_rows=result.quarantined_rows,
        source_id=source_id,
        catalog=synced,
    )


@router.get("/fx-rates", response_model=Optional[FxRates], dependencies=[Depends(can_read)])
async def get_fx_rates(request: Request):
    """The rate table used for cross-currency prices, or null. Without it such prices are not comparable."""
    return get_app_state(request).fx_rates()


@router.put("/fx-rates", response_model=FxRates)
async def put_fx_rates(rates: FxRates, request: Request, principal: Principal = Depends(can_administer)):
    """Supplies a dated rate table. `rates[c]` = units of currency c for 1 unit of `base`."""
    if rates.as_of.tzinfo is None:
        raise HTTPException(status_code=422, detail="as_of needs a time zone")
    get_app_state(request).set_fx_rates(rates, principal.subject)
    return rates


@router.get("/economics/{sku}", response_model=Optional[SkuEconomics], dependencies=[Depends(can_read)])
async def get_sku_economics(sku: str, request: Request):
    """The supplied sales, cost and elasticity inputs of one internal SKU, or null."""
    state = get_app_state(request)
    if sku not in state.internal_dict:
        raise HTTPException(status_code=404, detail=f"Unknown internal SKU '{sku}'")
    return state.economics(sku)


@router.put("/economics/{sku}", response_model=SkuEconomics)
async def put_sku_economics(
    sku: str, given: SkuEconomicsInput, request: Request, principal: Principal = Depends(can_administer)
):
    """Supplies the inputs of one sales period. An estimate needs all of cost, volume and the elasticity range."""
    state = get_app_state(request)
    if sku not in state.internal_dict:
        raise HTTPException(status_code=404, detail=f"Unknown internal SKU '{sku}'")
    return state.set_economics(sku, given, principal.subject)


@router.get("/observations/history", dependencies=[Depends(can_read)])
async def observation_history(
    request: Request,
    kind: str = Query(..., pattern="^(price|availability|promotion)$"),
    listing_id: str = Query(...),
    competitor_id: Optional[str] = None,
    region: Optional[str] = None,
    as_of: Optional[datetime] = Query(None, description="Only observations *retrieved* at or before this instant"),
    include_quarantined: bool = False,
):
    """Immutable observation history; `as_of` reproduces what was known at that time."""
    state = get_app_state(request)
    obs = state.observations.history(
        tenant_id=state.tenant_id,
        kind=kind,
        listing_id=listing_id,
        competitor_id=competitor_id,
        region=region,
        as_of=as_of,
        include_quarantined=include_quarantined,
    )
    return [o.model_dump(mode="json") for o in obs]
