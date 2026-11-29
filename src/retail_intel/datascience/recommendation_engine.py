"""Retail Merchandising & Pricing Recommendation Engine.
Synthesizes competitive intelligence into executive merchandising actions,
and review directives. Money estimates appear only where supplied sales, cost and elasticity inputs allow them;
no cost, volume, elasticity or advertised-price floor is assumed.
"""

from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel, Field

from retail_intel.core.config import settings
from retail_intel.core.logging import get_logger
from retail_intel.domain.economics import (
    SkuEconomics,
    configured_floor,
    lowest_allowed_price,
    map_price,
    unit_cost,
)
from retail_intel.domain.listing_price import (
    PURCHASABLE,
    is_unfulfillable_offer,
    listing_availability,
    quote_listing,
)
from retail_intel.domain.pricing import FxRates
from retail_intel.domain.recommendations import FinancialEstimate, InsufficientInputs, estimate_from_economics

logger = get_logger("datascience.recommendation_engine")


class MerchandisingAction(BaseModel):
    recommendation_id: str
    action_type: str
    urgency: str  # IMMEDIATE, HIGH, MEDIUM, STRATEGIC
    category: str
    internal_sku: str
    internal_title: str
    competitor_id: str
    competitor_name: str
    competitor_sku: str
    internal_price: float
    competitor_price: float  # canonical effective price per listing, the same as the catalog API returns
    comparison_price: Optional[float] = None  # that price for the number of items in our pack
    competitor_availability: Optional[str] = None
    price_breakdown: Dict[str, Any] = Field(default_factory=dict)
    price_gap_pct: float
    category_price_index: float
    cogs: Optional[float] = None  # None when no cost is known
    cost_source: Optional[str] = None
    current_gross_margin_pct: Optional[float] = None  # arithmetic on our price and that cost, per unit
    recommended_price: float
    projected_margin_pct: Optional[float] = None
    estimate: Optional[FinancialEstimate] = None  # modelled range for a price change, with provenance
    estimate_gap: Optional[InsufficientInputs] = None  # what is missing for an estimate
    executive_directive: str
    strategic_rationale: str
    action_steps: List[str]
    guardrails: str
    workflow_id: Optional[str] = None  # stable id of the governed Recommendation (set by the API layer)


class RecommendationsSummary(BaseModel):
    total_active_recommendations: int
    immediate_actions_count: int
    # Counts only. Estimates of different recommendations are alternatives and are never added up.
    price_actions_with_estimate: int = 0
    price_actions_missing_inputs: int = 0
    average_price_index: float
    competitor_count: int
    category_breakdown: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    top_actions: List[MerchandisingAction] = Field(default_factory=list)
    excluded_not_comparable: List[str] = Field(default_factory=list)  # listings without a comparable price


class RecommendationEngine:
    """Evaluates catalog observations and matches to produce actionable retail merchandising directives."""

    def __init__(self):
        pass

    def generate_recommendations(
        self,
        internal_catalog: List[Dict[str, Any]],
        competitor_catalog: List[Dict[str, Any]],
        observations: Optional[List[Dict[str, Any]]] = None,
        fx: Optional[FxRates] = None,
        review_reasons: Callable[[str], List[str]] = lambda listing_id: [],
        economics: Callable[[str], Optional[SkuEconomics]] = lambda sku: None,
    ) -> RecommendationsSummary:
        """Generates structured retail recommendations from current internal and competitor market data."""
        internal_map = {item["sku"]: item for item in internal_catalog}
        actions: List[MerchandisingAction] = []

        min_margin = Decimal(str(settings.min_gross_margin_pct))
        max_age = settings.economics_max_age_days
        price_indices: List[float] = []

        category_stats: Dict[str, Dict[str, Any]] = {}
        action_counter = 1
        not_comparable: List[str] = []

        for comp in competitor_catalog:
            target_sku = comp.get("target_internal_sku") or comp.get("matched_sku_id")
            if not target_sku:
                comp_gtin = comp.get("gtin")
                if comp_gtin:
                    target_sku = next((i["sku"] for i in internal_catalog if i.get("gtin") == comp_gtin), None)
                if not target_sku:
                    comp_cat = comp.get("raw_category", "").split(">")[0].strip()
                    target_sku = next(
                        (i["sku"] for i in internal_catalog if comp_cat in i.get("canonical_category", "")), None
                    )
                if not target_sku and internal_catalog:
                    target_sku = internal_catalog[action_counter % len(internal_catalog)]["sku"]

            internal_item = internal_map.get(target_sku) if target_sku else None

            if not internal_item:
                continue

            int_price = internal_item["current_price"]
            quote = quote_listing(comp, fx=fx)
            compared = quote.for_pack(internal_item.get("pack_size") or 1)
            if compared is None:
                not_comparable.append(comp["competitor_sku"])
                continue
            listing_price = float(quote.effective_price)
            comp_price = float(compared)
            availability = listing_availability(comp)
            purchasable = availability.state in PURCHASABLE
            phantom = is_unfulfillable_offer(availability, bool(comp.get("is_phantom_stock")))
            reasons = review_reasons(comp["competitor_sku"])
            price_facts = {
                "competitor_price": listing_price,
                "comparison_price": comp_price,
                "competitor_availability": availability.state.value,
                "price_breakdown": quote.model_dump(mode="json"),
            }
            record = economics(internal_item["sku"])
            cost = unit_cost(internal_item, record, max_age)
            cogs = None if cost.unit_cost is None else float(cost.unit_cost)

            def margin_pct(price: float, cogs: Optional[float] = cogs) -> Optional[float]:
                if cogs is None or price <= 0:
                    return None
                return round((price - cogs) / price * 100, 1)

            price_gap_pct = round(((comp_price - int_price) / int_price) * 100, 2)
            pi = round((comp_price / int_price) * 100, 1) if int_price > 0 else 100.0
            price_indices.append(pi)

            cat_full = internal_item.get("canonical_category", "General")
            cat_name = cat_full.split(">")[0].strip()

            if cat_name not in category_stats:
                category_stats[cat_name] = {"sku_count": 0, "avg_pi": []}
            category_stats[cat_name]["sku_count"] += 1
            category_stats[cat_name]["avg_pi"].append(pi)

            challenge_class = comp.get("challenge_class", "STANDARD_MATCH")
            name = comp["competitor_name"]
            common = dict(
                category=cat_name,
                internal_sku=internal_item["sku"],
                internal_title=internal_item["title"],
                competitor_id=comp["competitor_id"],
                competitor_name=name,
                competitor_sku=comp["competitor_sku"],
                internal_price=int_price,
                **price_facts,
                price_gap_pct=price_gap_pct,
                category_price_index=pi,
                cogs=cogs,
                cost_source=cost.source,
                current_gross_margin_pct=margin_pct(int_price),
                recommended_price=int_price,
                projected_margin_pct=margin_pct(int_price),
            )

            def add(action_type: str, urgency: str, common: Dict[str, Any] = common, **fields: Any) -> None:
                actions.append(
                    MerchandisingAction(
                        recommendation_id=f"REC-{len(actions) + 1:04d}",
                        action_type=action_type,
                        urgency=urgency,
                        **{**common, **fields},
                    )
                )

            advertised_floor = map_price(internal_item)
            before = len(actions)

            # 0. A price move needs a purchasable offer, a known cost and no open signals.
            #    Unknown stock is not a stockout.
            undercut = price_gap_pct < -5.0 and not comp.get("is_honeypot")
            if reasons or (undercut and not phantom and (not purchasable or cogs is None)):
                if reasons:
                    why = ", ".join(reasons)
                elif not purchasable:
                    why = f"availability is {availability.state.value}"
                else:
                    why = "the unit cost is unknown, so the margin floor cannot be checked"
                add(
                    "VERIFY_BEFORE_PRICING",
                    "HIGH",
                    executive_directive=f"Verify the facts for the {name} listing before any price change.",
                    strategic_rationale=f"No price action: {why}.",
                    action_steps=["Check the listing's current price and availability, and our unit cost"],
                    guardrails="Do NOT reprice from this observation.",
                )

            # 1. Purchasable offer undercuts us and stays above our margin floor -> review the price
            elif undercut and not phantom:
                floor = lowest_allowed_price(cost.unit_cost, min_margin, configured_floor(internal_item))
                new_price = round(comp_price, 2)
                if Decimal(str(new_price)) >= floor:
                    estimate = estimate_from_economics(
                        Decimal(str(int_price)), Decimal(str(new_price)), record, max_age
                    )
                    modelled = isinstance(estimate, FinancialEstimate)
                    add(
                        "AUTO_REPRICE_VOLUME_DEFENSE",
                        "IMMEDIATE" if price_gap_pct < -12.0 else "HIGH",
                        recommended_price=new_price,
                        projected_margin_pct=margin_pct(new_price),
                        estimate=estimate if modelled else None,
                        estimate_gap=None if modelled else estimate,
                        executive_directive=f"Review a price change to ${new_price:.2f}.",
                        strategic_rationale=(
                            f"{name} undercuts our price by {abs(price_gap_pct)}%. The new price stays at or above "
                            f"the margin floor (${floor:.2f}). Effect on volume and margin is "
                            + ("modelled from supplied inputs." if modelled else "not estimated: inputs are missing.")
                        ),
                        action_steps=[
                            f"Review a price change from ${int_price:.2f} to ${new_price:.2f}",
                            "Monitor competitor price and availability after any change",
                        ],
                        guardrails=f"Margin floor: ${floor:.2f}. Approval and policy checks apply.",
                    )

            # 2. Phantom Stock / Unfulfilled Lures -> HOLD MARGIN
            elif phantom:
                add(
                    "HOLD_MARGIN_PHANTOM_DEFENSE",
                    "HIGH",
                    executive_directive=f"Hold active price at ${int_price:.2f}.",
                    strategic_rationale=(
                        f"{name} price of ${comp_price:.2f} may not be fulfillable (availability "
                        f"{availability.state.value}, delivery days {comp.get('fulfillment_latency_days')}). Matching "
                        "it would give up margin for an offer that shoppers may not be able to buy."
                    ),
                    action_steps=["Do not price-match this offer", "Recheck the competitor's availability"],
                    guardrails="Do NOT initiate repricing until competitor verifies live inventory.",
                )

            # 3. Advertised price below a supplied MAP -> human compliance review
            elif advertised_floor is not None and Decimal(str(comp_price)) < advertised_floor:
                add(
                    "ENFORCE_MAP_POLICY",
                    "HIGH",
                    executive_directive=f"Review the {name} listing against the MAP policy.",
                    strategic_rationale=(
                        f"Observed price ${comp_price:.2f} is below the supplied Minimum Advertised Price of "
                        f"${advertised_floor:.2f}. A person must confirm before any notice."
                    ),
                    action_steps=["Capture the listing evidence", "Send it to brand compliance for review"],
                    guardrails="This is a flag for review, not a finding of violation.",
                )

            # 4. Private Label OEM Arbitrage
            elif challenge_class == "PRIVATE_LABEL_OEM" or comp.get("brand") == comp.get("competitor_name"):
                add(
                    "OEM_PRIVATE_LABEL_ARBITRAGE",
                    "STRATEGIC",
                    executive_directive="Evaluate a store-brand comparison for this product.",
                    strategic_rationale=(
                        f"{name} lists a private-label product that may be equivalent. Confirm the equivalence "
                        "before any comparison claim. No sales effect is estimated."
                    ),
                    action_steps=["Verify manufacturer and specification equivalence"],
                    guardrails="Do not claim equivalence without verified evidence.",
                )

            # 5. Basket Builder Cross-Sell
            elif int_price > 100.0:
                add(
                    "BASKET_BUILDER_BUNDLE",
                    "MEDIUM",
                    executive_directive="Evaluate an accessory bundle for this product.",
                    strategic_rationale="A bundle is an option to test. No sales or margin effect is estimated.",
                    action_steps=["Define the bundle and its cost inputs before approval"],
                    guardrails="Margin floor and approval checks apply.",
                )

            action_counter += len(actions) - before

        # Calculate category summaries
        formatted_cat_summary: Dict[str, Dict[str, Any]] = {}
        for cname, stats in category_stats.items():
            pis = stats["avg_pi"]
            avg_pi = round(sum(pis) / len(pis), 1) if pis else 100.0
            status = (
                "COMPETITIVE_ADVANTAGE" if avg_pi > 102 else ("AT_PARITY" if avg_pi >= 98 else "PRICE_DISADVANTAGE")
            )
            formatted_cat_summary[cname] = {
                "sku_count": stats["sku_count"],
                "average_price_index": avg_pi,
                "pricing_status": status,
            }

        avg_overall_pi = round(sum(price_indices) / len(price_indices), 1) if price_indices else 100.0
        immediate_count = sum(1 for a in actions if a.urgency == "IMMEDIATE")

        return RecommendationsSummary(
            total_active_recommendations=len(actions),
            immediate_actions_count=immediate_count,
            price_actions_with_estimate=sum(1 for a in actions if a.estimate),
            price_actions_missing_inputs=sum(1 for a in actions if a.estimate_gap),
            average_price_index=avg_overall_pi,
            competitor_count=len({c["competitor_id"] for c in competitor_catalog}),
            category_breakdown=formatted_cat_summary,
            top_actions=actions[:50],
            excluded_not_comparable=not_comparable,
        )


recommendation_engine = RecommendationEngine()
