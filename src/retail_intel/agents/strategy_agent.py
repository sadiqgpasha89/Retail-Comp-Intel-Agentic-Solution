"""Autonomous Strategic Reasoning & Causal Impact Agent."""

from typing import List

from pydantic import BaseModel, Field

from retail_intel.core.logging import get_logger
from retail_intel.agents.boundary import prepare
from retail_intel.agents.tools.tool_registry import ToolRegistry
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizedProductRecord
from retail_intel.domain.availability import AvailabilityState
from retail_intel.domain.listing_price import PURCHASABLE

logger = get_logger("agents.strategy")


# Placeholder unit volumes used to turn a per-unit gap into a dollar figure. They are DEMO ASSUMPTIONS, not
# measured sales; real impact needs internal sales/elasticity inputs (see domain.recommendations.estimate_margin_impact).
ASSUMED_UNITS_PHANTOM = 50.0
ASSUMED_UNITS_UNDERCUT = 30.0
ASSUMED_UNITS_ROUTINE = 20.0


class StrategicHypothesis(BaseModel):
    """A *hypothesis* about why a competitor price looks the way it does. `causal_intent` is a label for the
    most consistent explanation among a few rules; competitor intent cannot be verified from listing data."""
    competitor_sku: str
    target_internal_sku: str
    causal_intent: str  # "PREDATORY_UNDERCUTTING", "INVENTORY_LIQUIDATION", "PHANTOM_STOCK_LURE", "ROUTINE_COMPETITION"
    gross_margin_protected_usd: float
    margin_destruction_risk_usd: float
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
        internal_cogs: float = 100.0,
    ) -> StrategicHypothesis:
        """Evaluates causal competitor intent and margin trade-offs."""
        competitor_rec, internal_rec = prepare(competitor_rec), prepare(internal_rec)
        tools_executed = []

        # 1. Verify Fulfillment Viability
        tools_executed.append("verify_fulfillment_inventory")
        fulfill_check = self.tools.call(
            "strategy", "verify_fulfillment_inventory",
            competitor_sku=competitor_rec.sku,
            latency_days=competitor_rec.fulfillment_latency_days,
            stock_status=competitor_rec.stock_status,
        )

        state = AvailabilityState(fulfill_check["availability"])

        def unresolved(intent: str, action: str, briefing: str) -> StrategicHypothesis:
            """No price move and no amount: the facts that one needs are missing."""
            return StrategicHypothesis(
                competitor_sku=competitor_rec.sku, target_internal_sku=internal_rec.sku, causal_intent=intent,
                gross_margin_protected_usd=0.0, margin_destruction_risk_usd=0.0, recommended_action=action,
                strategic_briefing=briefing, tools_executed=tools_executed)

        i_price = internal_rec.effective_price
        quote = competitor_rec.price
        # Compare like with like: the competitor's per-item price at our pack size.
        compared = quote.for_pack(internal_rec.pack_size)
        c_price = None if compared is None else float(compared)
        if c_price is None or i_price is None:
            reason = quote.gap or "a price is missing"
            return unresolved("PRICE_NOT_COMPARABLE", "ESCALATE_HITL",
                              f"No price comparison: {reason}. Suggested action: resolve the gap first.")
        if state == AvailabilityState.UNKNOWN:
            return unresolved("AVAILABILITY_UNVERIFIED", "ESCALATE_HITL",
                              "The competitor's availability is unknown. This is not a stockout finding. "
                              "Suggested action: verify availability before any price change.")
        diff_usd = i_price - c_price

        # Check Phantom Stock
        if fulfill_check.get("is_phantom_stock"):
            margin_saved = max(0.0, diff_usd) * ASSUMED_UNITS_PHANTOM
            return StrategicHypothesis(
                competitor_sku=competitor_rec.sku,
                target_internal_sku=internal_rec.sku,
                causal_intent="PHANTOM_STOCK_LURE",
                gross_margin_protected_usd=round(margin_saved, 2),
                margin_destruction_risk_usd=round(margin_saved, 2),
                recommended_action="ISOLATE_PHANTOM",
                strategic_briefing=(
                    f"Competitor listed ${c_price:.2f} on {competitor_rec.title_clean}, but its availability is "
                    f"{state.value} (delivery days: {competitor_rec.fulfillment_latency_days}). "
                    f"Hypothesis: the price may not be "
                    f"fulfillable (phantom inventory). Suggested action: exclude this offer from price-matching until "
                    f"availability is confirmed. Illustrative exposure ${margin_saved:.2f} (assumes {ASSUMED_UNITS_PHANTOM:.0f} units, demo placeholder)."
                ),
                tools_executed=tools_executed,
            )

        if state not in PURCHASABLE:
            return unresolved("NOT_YET_AVAILABLE", "HOLD_MARGIN",
                              f"The competitor listing is {state.value}. Its price is not matched until it ships.")

        # Check Predatory Undercutting below internal COGS
        if c_price < internal_cogs:
            margin_risk = (i_price - internal_cogs) * ASSUMED_UNITS_UNDERCUT
            return StrategicHypothesis(
                competitor_sku=competitor_rec.sku,
                target_internal_sku=internal_rec.sku,
                causal_intent="PREDATORY_UNDERCUTTING",
                gross_margin_protected_usd=round(margin_risk, 2),
                margin_destruction_risk_usd=round(margin_risk, 2),
                recommended_action="HOLD_MARGIN",
                strategic_briefing=(
                    f"Competitor price of ${c_price:.2f} is below internal COGS (${internal_cogs:.2f}). "
                    f"Matching would produce a negative gross margin. Suggested action: hold price at ${i_price:.2f}. "
                    f"Illustrative exposure ${margin_risk:.2f} (assumes {ASSUMED_UNITS_UNDERCUT:.0f} units, demo placeholder)."
                ),
                tools_executed=tools_executed,
            )

        # Standard healthy competition
        if c_price < i_price:
            return StrategicHypothesis(
                competitor_sku=competitor_rec.sku,
                target_internal_sku=internal_rec.sku,
                causal_intent="ROUTINE_COMPETITION",
                gross_margin_protected_usd=0.0,
                margin_destruction_risk_usd=round(diff_usd * ASSUMED_UNITS_ROUTINE, 2),
                recommended_action="AUTO_REPRICE",
                strategic_briefing=(
                    f"Competitor active price ${c_price:.2f} is above COGS (${internal_cogs:.2f}). "
                    f"Suggested action: review repricing toward ${c_price:.2f} (subject to margin floor and approval)."
                ),
                tools_executed=tools_executed,
            )

        return StrategicHypothesis(
            competitor_sku=competitor_rec.sku,
            target_internal_sku=internal_rec.sku,
            causal_intent="ROUTINE_COMPETITION",
            gross_margin_protected_usd=0.0,
            margin_destruction_risk_usd=0.0,
            recommended_action="HOLD_MARGIN",
            strategic_briefing="Internal pricing is already competitive or superior.",
            tools_executed=tools_executed,
        )
