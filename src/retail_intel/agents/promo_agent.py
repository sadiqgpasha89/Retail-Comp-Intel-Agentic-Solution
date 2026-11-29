"""Promotional & Cart Dissection Agent: reports which offers the governed price calculation applied."""

from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, Field

from retail_intel.core.logging import get_logger
from retail_intel.agents.boundary import prepare
from retail_intel.agents.tools.tool_registry import ToolRegistry
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizedProductRecord
from retail_intel.domain.listing_price import PriceQuote
from retail_intel.domain.pricing import OfferType

logger = get_logger("agents.promo")


class PromoDissectionResult(BaseModel):
    competitor_sku: str
    base_msrp: float
    coupon_clipped: float            # amounts in the listing currency
    cart_discount: float
    final_effective_price: Optional[float]   # catalog currency; None when there is no comparable price
    effective_discount_pct: float
    requires_map_review: bool
    # "BASE_ONLY", "ON_PAGE_COUPON", "DYNAMIC_BASKET_DISCOUNT", "OTHER_OFFER"
    promotional_mechanic: str
    tools_executed: List[str] = Field(default_factory=list)


class PromoAgent:
    """Reads the price quote of a record. It calculates no price of its own."""

    def __init__(self, tools: ToolRegistry):
        self.tools = tools

    async def dissect_promotions(self, competitor_rec: NormalizedProductRecord) -> PromoDissectionResult:
        competitor_rec = prepare(competitor_rec)
        quote: PriceQuote = competitor_rec.price
        lines = quote.breakdown.lines if quote.breakdown else []
        savings: dict = {}
        for line in lines:
            if line.offer_id and line.applied:
                kind = quote.offer_types.get(line.offer_id)
                savings[kind] = savings.get(kind, Decimal(0)) - line.amount
        coupon = savings.get(OfferType.CLIPPED_COUPON, Decimal(0))
        cart = savings.get(OfferType.CART_DISCOUNT, Decimal(0))
        total = sum(savings.values(), Decimal(0))
        subtotal = quote.breakdown.list_price * quote.quantity if quote.breakdown else Decimal(0)
        discount_pct = total / subtotal * 100 if subtotal > 0 else Decimal(0)

        if cart > 0:
            mechanic = "DYNAMIC_BASKET_DISCOUNT"
        elif coupon > 0:
            mechanic = "ON_PAGE_COUPON"
        elif total > 0:
            mechanic = "OTHER_OFFER"
        else:
            mechanic = "BASE_ONLY"

        return PromoDissectionResult(
            competitor_sku=competitor_rec.sku,
            base_msrp=competitor_rec.base_price,
            coupon_clipped=float(coupon),
            cart_discount=float(cart),
            final_effective_price=competitor_rec.effective_price,
            effective_discount_pct=round(float(discount_pct), 2),
            # A discount below list is NOT evidence of a MAP violation (the MAP price is not known here);
            # it only means the effective price should be reviewed against MAP by a human.
            requires_map_review=total > 0,
            promotional_mechanic=mechanic,
        )
