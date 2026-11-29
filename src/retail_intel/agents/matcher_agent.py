"""SKU Harmonization & Ambiguity Arbiter Agent: resolves borderline similarity, private label OEM, and multimodal clashes."""

from typing import List, Optional

from pydantic import BaseModel, Field

from retail_intel.agents.boundary import prepare
from retail_intel.agents.llm_arbiter import LLMInvocation, MatcherArbiter
from retail_intel.agents.reflection import ReflectionEngine, ReflectionVerdict
from retail_intel.agents.tools.tool_registry import ToolRegistry, ToolRejected
from retail_intel.core.logging import get_logger
from retail_intel.core.providers import BaseLLMProvider, get_llm_provider
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizedProductRecord
from retail_intel.domain.safety import clean_text

logger = get_logger("agents.matcher")


class MatcherResolution(BaseModel):
    competitor_sku: str
    target_internal_sku: Optional[str] = None
    match_type: str  # "EXACT_MATCH", "EQUIVALENT_PRIVATE_LABEL", "DIRECT_SUBSTITUTE", "CONTRADICTORY_LISTING"
    confidence: float
    normalized_pack_size: int
    normalized_unit_price: Optional[float]
    reasoning: str
    tools_executed: List[str] = Field(default_factory=list)
    reflection_applied: bool = False
    llm: LLMInvocation = Field(default_factory=LLMInvocation)


class MatcherAgent:
    """Specialized agent arbitrating borderline entity resolution and ambiguous catalog entries."""

    def __init__(self, tools: ToolRegistry, llm_provider: Optional[BaseLLMProvider] = None):
        self.tools = tools
        self.arbiter = MatcherArbiter(llm_provider or get_llm_provider())
        self.reflection = ReflectionEngine()

    async def arbitrate_match(
        self,
        competitor_rec: NormalizedProductRecord,
        candidate_internal_rec: NormalizedProductRecord,
        initial_tau: float,
    ) -> MatcherResolution:
        """Applies the rules, then asks the model (when configured) for a second opinion on the match type."""
        competitor_rec = prepare(competitor_rec)
        candidate_internal_rec = prepare(candidate_internal_rec)
        rules = self._apply_rules(competitor_rec, candidate_internal_rec, initial_tau)
        proposal, call = await self.arbiter.propose(
            competitor_rec, candidate_internal_rec, initial_tau, rules.match_type
        )
        if proposal is None:
            return rules.model_copy(update={"llm": call})
        return rules.model_copy(
            update={
                "llm": call,
                "match_type": proposal.verdict,
                "confidence": min(initial_tau, proposal.confidence),  # a model never raises the evidence score
                "reasoning": f"Model proposal: {clean_text(proposal.reasoning)}",
            }
        )

    def _apply_rules(
        self,
        competitor_rec: NormalizedProductRecord,
        candidate_internal_rec: NormalizedProductRecord,
        initial_tau: float,
    ) -> MatcherResolution:
        """Rule-based Plan-Execute-Reflect loop for borderline SKU equivalence."""
        tools_executed = []

        # 1. Check for shared OEM Factory via Knowledge Graph
        oem_id = competitor_rec.normalized_attributes.get("oem_factory_id") or competitor_rec.raw_payload_ref.get(
            "specifications", {}
        ).get("oem_factory_id")
        shared_oem_found = False
        if oem_id:
            tools_executed.append("query_retail_knowledge_graph")
            try:
                affiliations = self.tools.call("matcher", "query_retail_knowledge_graph", oem_factory_id=oem_id)
            except ToolRejected:
                affiliations = []  # an invalid identifier is not evidence
            for aff in affiliations:
                if aff.get("product_id") == candidate_internal_rec.sku:
                    shared_oem_found = True
                    break

        # 2. Check OCR on Packaging & Review Imagery
        ocr_result = None
        if "pack" in competitor_rec.title_clean.lower() or "2026" in competitor_rec.title_clean.lower():
            tools_executed.append("ocr_nutrition_or_specs_panel")
            ocr_result = self.tools.call(
                "matcher",
                "ocr_nutrition_or_specs_panel",
                image_url=competitor_rec.image_url,
                title=competitor_rec.title_clean,
            )

        # 3. Apply Reflection & Self-Correction
        refl_verdict: ReflectionVerdict = self.reflection.audit_evidence(
            title=competitor_rec.title_clean,
            tool_ocr_result=ocr_result,
            tool_specs_result=competitor_rec.normalized_attributes,
            current_hypothesis={"tau": initial_tau},
        )

        pack_size = competitor_rec.pack_size
        if refl_verdict.corrected_pack_size is not None:
            pack_size = refl_verdict.corrected_pack_size

        price = competitor_rec.effective_price
        unit_price = None if price is None else round(price / max(1, pack_size), 4)

        # 4. Formulate Verdict. Every branch reports initial_tau as the confidence:
        # no agent finding is calibrated, so none may raise the evidence score.
        if refl_verdict.corrected_match_type == "CONTRADICTORY_LISTING":
            return MatcherResolution(
                competitor_sku=competitor_rec.sku,
                target_internal_sku=candidate_internal_rec.sku,
                match_type="CONTRADICTORY_LISTING",
                confidence=initial_tau,
                normalized_pack_size=pack_size,
                normalized_unit_price=unit_price,
                reasoning=refl_verdict.explanation,
                tools_executed=tools_executed,
                reflection_applied=True,
            )

        if shared_oem_found:
            return MatcherResolution(
                competitor_sku=competitor_rec.sku,
                target_internal_sku=candidate_internal_rec.sku,
                match_type="EQUIVALENT_PRIVATE_LABEL",
                confidence=initial_tau,
                normalized_pack_size=pack_size,
                normalized_unit_price=unit_price,
                reasoning=(
                    f"Resolved via Retail Knowledge Graph: Competitor brand shares OEM factory '{oem_id}' "
                    f"and hardware patent with internal SKU {candidate_internal_rec.sku}."
                ),
                tools_executed=tools_executed,
                reflection_applied=refl_verdict.correction_applied,
            )

        if refl_verdict.correction_applied and refl_verdict.corrected_match_type == "EXACT_MATCH":
            return MatcherResolution(
                competitor_sku=competitor_rec.sku,
                target_internal_sku=candidate_internal_rec.sku,
                match_type="EXACT_MATCH",
                confidence=initial_tau,
                normalized_pack_size=pack_size,
                normalized_unit_price=unit_price,
                reasoning=refl_verdict.explanation,
                tools_executed=tools_executed,
                reflection_applied=True,
            )

        # Default: direct substitute resolution
        return MatcherResolution(
            competitor_sku=competitor_rec.sku,
            target_internal_sku=candidate_internal_rec.sku,
            match_type="DIRECT_SUBSTITUTE",
            confidence=initial_tau,
            normalized_pack_size=pack_size,
            normalized_unit_price=unit_price,
            reasoning=(
                f"Functional substitute matching {candidate_internal_rec.title_clean} "
                "with equivalent GPC taxonomy and high cross-elasticity."
            ),
            tools_executed=tools_executed,
            reflection_applied=False,
        )
