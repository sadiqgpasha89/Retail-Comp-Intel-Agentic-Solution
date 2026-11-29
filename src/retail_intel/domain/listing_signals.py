"""Price and availability history of one listing, with the change signals that policy reads."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from retail_intel.domain.availability import (
    Availability,
    AvailabilityChange,
    AvailabilitySample,
    Hypothesis,
    classify_availability,
    detect_availability_change,
    phantom_inventory_hypothesis,
)
from retail_intel.domain.listing_price import PriceQuote, quote_listing
from retail_intel.domain.observations import Observation
from retail_intel.domain.pricing import FxRates
from retail_intel.domain.signals import PriceChange, detect_price_changes, hypothesize_price_move

# Hypotheses that stop an automatic match or a price recommendation until a person has looked.
REVIEW_LABELS = frozenset({"POSSIBLE_DATA_ARTEFACT", "POSSIBLE_PHANTOM_INVENTORY"})


class PricePoint(BaseModel):
    observation_id: str
    observed_at: str
    quote: PriceQuote


class AvailabilityPoint(BaseModel):
    observation_id: str
    observed_at: str
    availability: Availability


class ListingSignals(BaseModel):
    listing_id: str
    price_history: List[PricePoint] = Field(default_factory=list)
    availability_history: List[AvailabilityPoint] = Field(default_factory=list)
    price_changes: List[PriceChange] = Field(default_factory=list)
    availability_changes: List[AvailabilityChange] = Field(default_factory=list)
    hypotheses: List[Hypothesis] = Field(default_factory=list)
    review_reasons: List[str] = Field(default_factory=list)


def observed_availability(values: Dict[str, Any]) -> Availability:
    """The availability of an observation. A record that only names a raw status is classified here."""
    if "state" in values:
        return Availability.model_validate(values)
    return classify_availability(values.get("status"), values.get("delivery_days_min"), values.get("delivery_days_max"))


def observation_record(price: Observation, promotion: Optional[Observation]) -> Dict[str, Any]:
    """The pricing fields of an observed price, with the offers observed together with it."""
    values = price.values
    # Offers belong to the price they were seen with. An older promotion is not assumed to still run.
    current = promotion is not None and promotion.observed_at == price.observed_at
    return {
        "scraped_base_price": values["sale_price"] if values.get("sale_price") is not None else values["list_price"],
        "currency": price.currency,
        "pack_size": values.get("pack_size") or 1,
        "shipping_fee": values.get("shipping_fee"),
        "free_shipping_threshold": values.get("free_shipping_threshold"),
        "tax_treatment": values.get("tax_treatment") or "UNKNOWN",
        "tax_rate": values.get("tax_rate"),
        "offers": (promotion.values.get("offers") or []) if current else [],
    }


def listing_signals(
    store, *, tenant_id: str, listing_id: str, competitor_id: Optional[str], fx: Optional[FxRates] = None
) -> ListingSignals:
    """Builds history and signals from the usable (not quarantined) observations of one listing."""
    query = dict(tenant_id=tenant_id, listing_id=listing_id, competitor_id=competitor_id)
    prices = store.history(kind="price", **query)
    promotions = {o.observed_at: o for o in store.history(kind="promotion", **query)}
    stock = store.history(kind="availability", **query)
    out = ListingSignals(listing_id=listing_id)

    for obs in prices:
        # Each point is priced as of the time it was observed. FX is the current table, and the quote names it.
        quote = quote_listing(observation_record(obs, promotions.get(obs.observed_at)), fx=fx, at=obs.observed_at)
        out.price_history.append(
            PricePoint(observation_id=obs.observation_id, observed_at=obs.observed_at.isoformat(), quote=quote)
        )

    samples = [
        AvailabilitySample(
            observation_id=o.observation_id, observed_at=o.observed_at, availability=observed_availability(o.values)
        )
        for o in stock
    ]
    out.availability_history = [
        AvailabilityPoint(
            observation_id=s.observation_id, observed_at=s.observed_at.isoformat(), availability=s.availability
        )
        for s in samples
    ]
    for before, after in zip(samples, samples[1:]):
        out.availability_changes += detect_availability_change(before.availability, after.availability)
    out.price_changes = detect_price_changes(prices)

    if out.price_changes and prices:
        change = out.price_changes[-1]
        if change.after_observation_id == prices[-1].observation_id:  # only the move to the current price
            out.hypotheses += hypothesize_price_move(
                change,
                concurrent_promotion=prices[-1].observed_at in promotions,
                availability=samples[-1].availability.state if samples else None,
                quality_flags=prices[-1].quality_flags,
            )
    phantom = phantom_inventory_hypothesis(samples)
    # An old contradiction that a later observation resolved is history, not a current finding.
    if phantom and samples[-1].observation_id in phantom.supporting_observation_ids:
        out.hypotheses.append(phantom)
    out.review_reasons = sorted({h.label for h in out.hypotheses if h.label in REVIEW_LABELS})
    return out
