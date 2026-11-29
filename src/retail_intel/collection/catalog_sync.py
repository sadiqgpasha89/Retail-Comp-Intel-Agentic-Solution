"""Puts imported observations and internal product records into the catalog that the analysis reads."""

from typing import Any, Dict, Iterable, List, Optional

from pydantic import BaseModel

from retail_intel.domain.sources import CompetitorSource

CATALOG_CURRENCY = "USD"  # the analysis compares amounts without conversion


class SyncReport(BaseModel):
    added: int = 0
    updated: int = 0
    skipped_currency: List[str] = []
    skipped_conflict: List[str] = []   # the listing ID already belongs to another competitor


_STOCK = {"IN_STOCK": "IN_STOCK", "LOW_STOCK": "LOW_STOCK", "OUT_OF_STOCK": "OUT_OF_STOCK",
          "BACKORDER": "BACKORDER", "PREORDER": "PREORDER"}


def _listing(state, source: CompetitorSource, listing_id: str) -> Optional[Dict[str, Any]]:
    """The catalog record of one listing from its latest usable (not quarantined) observations."""
    query = dict(tenant_id=state.tenant_id, listing_id=listing_id, competitor_id=source.competitor_id)
    price = state.observations.latest(kind="price", **query)
    if price is None:
        return None
    values = price.values
    amount = float(values.get("sale_price") or values["list_price"])
    stock = state.observations.latest(kind="availability", **query)
    availability = stock.values if stock else {}
    status = str(availability.get("state") or availability.get("status") or "").upper()
    days = availability.get("delivery_max_days")
    return {
        "competitor_id": source.competitor_id, "competitor_name": source.merchant, "competitor_sku": listing_id,
        "gtin": values.get("gtin") or "", "title": values["title"], "brand": values.get("brand") or "",
        "raw_category": values.get("category") or "",
        # The pipeline subtracts coupons from the base price, so the base is the current selling price.
        "scraped_base_price": amount, "list_price": float(values["list_price"]),
        "on_page_coupon": 0.0, "cart_discount": 0.0, "final_effective_price": amount, "unit_measure": "count",
        "pack_size": values.get("pack_size") or 1, "stock_status": _STOCK.get(status, "UNKNOWN"),
        "fulfillment_latency_days": int(days) if days is not None else 0, "pdp_url": values.get("url") or "",
        "image_url": "", "specifications": {}, "customer_reviews_summary": "",
        "is_honeypot": False, "is_phantom_stock": False, "currency": price.currency,
        "observation_id": price.observation_id, "observed_at": price.observed_at.isoformat(),
        "source_id": price.provenance.source_id, "evidence_uri": price.provenance.evidence_uri,
    }


def sync_listings(state, source: CompetitorSource, listing_ids: Iterable[str]) -> SyncReport:
    """Adds or updates the listings in the competitor catalog, atomically across processes."""
    report = SyncReport()
    with state.observations.transaction():
        state.refresh_catalog()
        catalog = {item["competitor_sku"]: item for item in state.competitor_raw_list}
        for listing_id in sorted(set(listing_ids)):
            item = _listing(state, source, listing_id)
            if item is None:
                continue
            existing = catalog.get(listing_id)
            if (item["currency"] or "").upper() != CATALOG_CURRENCY:
                report.skipped_currency.append(listing_id)
            elif existing and existing.get("competitor_id") != source.competitor_id:
                report.skipped_conflict.append(listing_id)
            elif existing != item:
                report.updated += bool(existing)
                report.added += not existing
                catalog[listing_id] = item
        if report.added or report.updated:
            state.publish_catalog(state.internal_raw_list, list(catalog.values()), state.catalog_has_graph)
    return report
