"""Puts imported observations and internal product records into the catalog that the analysis reads."""

from typing import Any, Dict, Iterable, List, Optional

from pydantic import BaseModel

from retail_intel.domain.listing_price import quote_listing
from retail_intel.domain.listing_signals import observation_record, observed_availability
from retail_intel.domain.sources import CompetitorSource


class SyncReport(BaseModel):
    added: int = 0
    updated: int = 0
    not_comparable: List[str] = []  # in the catalog, but without a comparable price (for example no FX rate)
    skipped_conflict: List[str] = []  # the listing ID already belongs to another competitor


def _listing(state, source: CompetitorSource, listing_id: str) -> Optional[Dict[str, Any]]:
    """The catalog record of one listing from its latest usable (not quarantined) observations.
    The record holds the observed price facts; `quote_listing` calculates every price from them."""
    query = dict(tenant_id=state.tenant_id, listing_id=listing_id, competitor_id=source.competitor_id)
    price = state.observations.latest(kind="price", **query)
    if price is None:
        return None
    values = price.values
    promotion = state.observations.latest(kind="promotion", **query)
    stock = state.observations.latest(kind="availability", **query)
    # A status observed before the current price does not describe the current listing.
    current = stock is not None and stock.observed_at >= price.observed_at
    availability = observed_availability(stock.values if current else {})
    return {
        "competitor_id": source.competitor_id,
        "competitor_name": source.merchant,
        "competitor_sku": listing_id,
        "gtin": values.get("gtin") or "",
        "title": values["title"],
        "brand": values.get("brand") or "",
        "raw_category": values.get("category") or "",
        **observation_record(price, promotion),
        "list_price": float(values["list_price"]),
        "scraped_base_price": float(values.get("sale_price") or values["list_price"]),
        "unit_measure": "count",
        "stock_status": availability.state.value,
        "fulfillment_latency_days": availability.delivery_days_max,
        "pdp_url": values.get("url") or "",
        "image_url": "",
        "specifications": {},
        "customer_reviews_summary": "",
        "is_honeypot": False,
        "is_phantom_stock": False,
        "observation_id": price.observation_id,
        "observed_at": price.observed_at.isoformat(),
        "source_id": price.provenance.source_id,
        "evidence_uri": price.provenance.evidence_uri,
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
            if existing and existing.get("competitor_id") != source.competitor_id:
                report.skipped_conflict.append(listing_id)
                continue
            if not quote_listing(item, fx=state.fx_rates()).comparable:
                report.not_comparable.append(listing_id)
            if existing != item:
                report.updated += bool(existing)
                report.added += not existing
                catalog[listing_id] = item
        if report.added or report.updated:
            state.publish_catalog(state.internal_raw_list, list(catalog.values()), state.catalog_has_graph)
    return report
