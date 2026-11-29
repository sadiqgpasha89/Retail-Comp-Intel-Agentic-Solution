"""Collection runs and the internal product master. The API only queues runs; the worker collects."""

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from retail_intel.api.auth import Principal, can_administer, can_analyze, can_read
from retail_intel.api.dependencies import get_app_state
from retail_intel.collection.product_master import ProductImportRequest, Reconciliation, import_products
from retail_intel.collection.runs import CollectionError, CollectionRun, CollectionService, RunStatus
from retail_intel.domain.sources import ComplianceError

router = APIRouter(prefix="/api/v1", tags=["collection"])


def _call(action):
    try:
        return action()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown collection run {exc}")
    except ComplianceError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except CollectionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/sources/{source_id}/runs", response_model=CollectionRun, status_code=202)
async def queue_collection(source_id: str, request: Request, principal: Principal = Depends(can_analyze)):
    """Queues a collection now. A worker process (scripts/run_worker.py) must be running to execute it."""
    state = get_app_state(request)
    if state.source_registry.get(source_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown source '{source_id}'")
    return _call(lambda: CollectionService(state).enqueue(source_id, principal.subject))


@router.get("/collection/runs", response_model=List[CollectionRun], dependencies=[Depends(can_read)])
async def list_runs(request: Request, source_id: Optional[str] = None, status: Optional[RunStatus] = None,
                    limit: int = Query(100, ge=1, le=1000)):
    """Run history, newest last."""
    runs = CollectionService(get_app_state(request)).runs.values()
    return [r for r in runs if source_id in (None, r.source_id) and status in (None, r.status)][-limit:]


@router.get("/collection/runs/{run_id}", response_model=CollectionRun, dependencies=[Depends(can_read)])
async def get_run(run_id: str, request: Request):
    return _call(lambda: CollectionService(get_app_state(request)).runs[run_id])


@router.post("/collection/runs/{run_id}/cancel", response_model=CollectionRun)
async def cancel_run(run_id: str, request: Request, principal: Principal = Depends(can_analyze)):
    return _call(lambda: CollectionService(get_app_state(request)).cancel(run_id, principal.subject))


@router.post("/collection/runs/{run_id}/retry", response_model=CollectionRun, status_code=202)
async def retry_run(run_id: str, request: Request, principal: Principal = Depends(can_analyze)):
    return _call(lambda: CollectionService(get_app_state(request)).retry(run_id, principal.subject))


@router.post("/catalog/internal/import", response_model=Reconciliation)
async def import_internal_products(body: ProductImportRequest, request: Request,
                                   principal: Principal = Depends(can_administer)):
    """Validates and reconciles internal products. `dry_run` (the default) only reports."""
    try:
        return import_products(get_app_state(request), body, principal.subject)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
