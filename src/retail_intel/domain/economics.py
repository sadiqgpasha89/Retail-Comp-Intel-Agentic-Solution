"""Supplied sales, cost and elasticity inputs, and the one rule for which unit cost applies.

Nothing here has a default value for money, volume or elasticity. A missing or outdated input gives an
explicit gap, never an assumed number. The recommendation engine, the strategy agent and the approval
policy all read cost and price floors through this module.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

CATALOG_COST_SOURCE = "internal catalog record (no sales period)"


class SkuEconomicsInput(BaseModel):
    """What a person supplies for one SKU, for one sales period."""
    model_config = ConfigDict(extra="forbid")

    period_start: date
    period_end: date
    source: str = Field(min_length=3, max_length=500, description="Where the figures come from")
    unit_cost: Optional[Decimal] = Field(default=None, ge=0, le=1_000_000_000, description="USD per unit")
    weekly_units: Optional[Decimal] = Field(default=None, ge=0, le=1_000_000_000,
                                            description="Average units sold per week in the period")
    elasticity_low: Optional[Decimal] = Field(default=None, ge=-100, le=100)
    elasticity_expected: Optional[Decimal] = Field(default=None, ge=-100, le=100)
    elasticity_high: Optional[Decimal] = Field(default=None, ge=-100, le=100)

    @model_validator(mode="after")
    def _consistent(self) -> "SkuEconomicsInput":
        if self.period_end < self.period_start:
            raise ValueError("period_end is before period_start")
        if self.period_end > datetime.now(timezone.utc).date():
            raise ValueError("period_end is in the future; supply a completed period")
        low, mid, high = self.elasticity_low, self.elasticity_expected, self.elasticity_high
        if None not in (low, mid, high) and not (min(low, high) <= mid <= max(low, high)):
            raise ValueError("elasticity_expected must lie between elasticity_low and elasticity_high")
        return self


class SkuEconomics(SkuEconomicsInput):
    """A stored input with its provenance."""
    internal_sku: str
    recorded_by: str
    recorded_at: datetime
    evidence_ref: str

    # A stored record stays readable; the input rules were checked when it was supplied.
    @model_validator(mode="after")
    def _consistent(self) -> "SkuEconomics":
        return self

    def age_days(self, today: Optional[date] = None) -> int:
        return ((today or datetime.now(timezone.utc).date()) - self.period_end).days


class CostInput(BaseModel):
    unit_cost: Optional[Decimal] = None
    source: Optional[str] = None


def amount(value: Any) -> Optional[Decimal]:
    """A non-negative finite amount, or None. Zero is a real value."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def unit_cost(raw: Mapping[str, Any], record: Optional[SkuEconomics], max_age_days: int) -> CostInput:
    """The cost that applies now: the supplied cost of a recent period, else the catalog's, else none."""
    if record is not None and record.unit_cost is not None and record.age_days() <= max_age_days:
        return CostInput(unit_cost=record.unit_cost,
                         source=f"{record.source} ({record.period_start} to {record.period_end})")
    cost = amount(raw.get("cost_of_goods"))
    return CostInput(unit_cost=cost, source=None if cost is None else CATALOG_COST_SOURCE)


def configured_floor(raw: Mapping[str, Any]) -> Optional[Decimal]:
    return amount(raw.get("margin_floor"))


def map_price(raw: Mapping[str, Any]) -> Optional[Decimal]:
    """The supplied minimum advertised price. None is not replaced by a share of our price."""
    value = amount(raw.get("map_price"))
    return value if value is not None else amount(raw.get("map_policy_price"))


def lowest_allowed_price(cost: Decimal, min_margin_pct: Decimal, price_floor: Optional[Decimal] = None) -> Decimal:
    """The margin floor of the approval policy: the minimum margin on price, or a higher configured floor."""
    floor = cost / (1 - min_margin_pct / 100)
    return floor if price_floor is None else max(floor, price_floor)
