"""Autonomous Strategic Reasoning Agent."""

from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, Field

from retail_intel.agents.boundary import prepare
from retail_intel.agents.tools.tool_registry import ToolRegistry
from retail_intel.core.config import settings
from retail_intel.core.logging import get_logger
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizedProductRecord
from retail_intel.domain.availability import AvailabilityState
from retail_intel.domain.economics import configured_floor, lowest_allowed_price
from retail_intel.domain.listing_price import PURCHASABLE

logger = get_logger("agents.strategy")


class StrategicHypothesis(BaseModel):
    """A *hypothesis* about why a competitor price looks the way it does. `causal_intent` is a label for the
    most consistent explanation among a few rules; competitor intent cannot be verified from listing data."""

    competitor_sku: str
    target_internal_sku: str
    causal_intent: str  # "PREDATORY_UNDERCUTTING", "INVENTORY_LIQUIDATION", "PHANTOM_STOCK_LURE", "ROUTINE_COMPETITION"
    # Observed per unit: our price minus the competitor's, at our pack size. No volume is assumed.
    price_gap_per_unit_usd: Optional[float] = None
    unit_cost_usd: Optional[float] = None  # None when no cost is known; never derived from the price
    recommended_action: str  # "AUTO_REPRICE", "HOLD_MARGIN", "ISOLATE_PHANTOM", "ESCALATE_HITL"
    strategic_briefing: str
    tools_executed: List[str] = Field(default_factory=list)


class StrategyAgent:
    """Causal reasoning agent evaluating economic intent, margin risk, and counter-actions."""

    def __init__(self, tools: ToolRegistry):
        self.tools = tools

    async def evaluate_strategy(
        self,
        competitor_rec: NormalizedProductRecord,
        internal_rec: NormalizedProductRecord,
        internal_cogs: Optional[float] = None,
    ) -> StrategicHypothesis:
        """Labels the competitor price and suggests an action. It estimates no money amounts."""
        competitor_rec, internal_rec = prepare(competitor_rec), prepare(internal_rec)
        tools_executed = []

        # 1. Verify Fulfillment Viability
        tools_executed.append("verify_fulfillment_inventory")
        fulfill_check = self.tools.call(
            "strategy",
            "verify_fulfillment_inventory",
            competitor_sku=competitor_rec.sku,
            latency_days=competitor_rec.fulfillment_latency_days,
            stock_status=competitor_rec.stock_status,
        )

        state = AvailabilityState(fulfill_check["availability"])

        def unresolved(intent: str, action: str, briefing: str) -> StrategicHypothesis:
            """No price move and no amount: the facts that one needs are missing."""
            return StrategicHypothesis(
                competitor_sku=competitor_rec.sku,
                target_internal_sku=internal_rec.sku,
                causal_intent=intent,
                unit_cost_usd=internal_cogs,
                recommended_action=action,
                strategic_briefing=briefing,
                tools_executed=tools_executed,
            )

        i_price = internal_rec.effective_price
        quote = competitor_rec.price
        # Compare like with like: the competitor's per-item price at our pack size.
        compared = quote.for_pack(internal_rec.pack_size)
        c_price = None if compared is None else float(compared)
        if c_price is None or i_price is None:
            reason = quote.gap or "a price is missing"
            return unresolved(
                "PRICE_NOT_COMPARABLE",
                "ESCALATE_HITL",
                f"No price comparison: {reason}. Suggested action: resolve the gap first.",
            )
        if state == AvailabilityState.UNKNOWN:
            return unresolved(
                "AVAILABILITY_UNVERIFIED",
                "ESCALATE_HITL",
                "The competitor's availability is unknown. This is not a stockout finding. "
                "Suggested action: verify availability before any price change.",
            )
        diff_usd = i_price - c_price

        def conclude(intent: str, action: str, briefing: str) -> StrategicHypothesis:
            return unresolved(intent, action, briefing).model_copy(
                update={"price_gap_per_unit_usd": round(diff_usd, 2)}
            )

        # Check Phantom Stock
        if fulfill_check.get("is_phantom_stock"):
            return conclude(
                "PHANTOM_STOCK_LURE",
                "ISOLATE_PHANTOM",
                f"Competitor listed ${c_price:.2f} on {competitor_rec.title_clean}, but its availability is "
                f"{state.value} (delivery days: {competitor_rec.fulfillment_latency_days}). "
                f"Hypothesis: the price may not be fulfillable (phantom inventory). Suggested action: exclude this "
                f"offer from price-matching until availability is confirmed.",
            )

        if state not in PURCHASABLE:
            return unresolved(
                "NOT_YET_AVAILABLE",
                "HOLD_MARGIN",
                f"The competitor listing is {state.value}. Its price is not matched until it ships.",
            )

        if c_price >= i_price:
            return conclude(
                "ROUTINE_COMPETITION", "HOLD_MARGIN", "Internal pricing is already competitive or superior."
            )

        if internal_cogs is None:
            return conclude(
                "COST_UNKNOWN",
                "ESCALATE_HITL",
                f"Competitor price ${c_price:.2f} is below ours, and the unit cost is unknown, so the margin floor "
                f"cannot be checked. Suggested action: supply the cost before any price change.",
            )

        # Check Predatory Undercutting below internal COGS
        if c_price < internal_cogs:
            return conclude(
                "PREDATORY_UNDERCUTTING",
                "HOLD_MARGIN",
                f"Competitor price of ${c_price:.2f} is below internal COGS (${internal_cogs:.2f}). "
                f"Matching would produce a negative gross margin. Suggested action: hold price at ${i_price:.2f}.",
            )

        floor = float(
            lowest_allowed_price(
                Decimal(str(internal_cogs)),
                Decimal(str(settings.min_gross_margin_pct)),
                configured_floor(internal_rec.raw_payload_ref or {}),
            )
        )
        if c_price < floor:
            return conclude(
                "ROUTINE_COMPETITION",
                "HOLD_MARGIN",
                f"Competitor price ${c_price:.2f} is below the margin floor (${floor:.2f}). "
                f"Suggested action: hold price at ${i_price:.2f}.",
            )

        return conclude(
            "ROUTINE_COMPETITION",
            "AUTO_REPRICE",
            f"Competitor active price ${c_price:.2f} is at or above the margin floor (${floor:.2f}). "
            f"Suggested action: review repricing toward ${c_price:.2f} (subject to approval).",
        )
