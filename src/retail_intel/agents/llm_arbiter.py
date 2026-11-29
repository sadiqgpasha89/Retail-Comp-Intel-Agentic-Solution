"""The one bounded model task: a second opinion on the match type of a borderline pair.

The model output is an untrusted proposal. It can confirm the rule-based match type or make it weaker,
never stronger, and it cannot raise the confidence. The routing thresholds, the hard-conflict guard and
human review apply to the result as before. Each failure falls back to the rule-based result.
"""

import asyncio
import json
import time
from collections import deque
from typing import Callable, Deque, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from retail_intel.core.config import settings
from retail_intel.core.logging import get_logger
from retail_intel.core.providers import BaseLLMProvider
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizedProductRecord
from retail_intel.domain.safety import should_quarantine, wrap_for_llm
from retail_intel.llmops.prompts import PromptRegistry

logger = get_logger("agents.llm_arbiter")

MatchType = Literal["EXACT_MATCH", "DIRECT_SUBSTITUTE", "EQUIVALENT_PRIVATE_LABEL", "CONTRADICTORY_LISTING"]
_FIELDS = (
    "title",
    "brand",
    "gtin",
    "pack_size",
    "unit_measure",
    "specifications",
    "attributes",
    "customer_reviews_summary",
)
_MAX_LISTING_CHARS = 3000  # bounds the input tokens of each call


class MatcherProposal(BaseModel):
    """The only response shape that is accepted from a model."""

    model_config = ConfigDict(extra="forbid")

    verdict: MatchType
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    reasoning: str = Field(min_length=1, max_length=1000)


class LLMInvocation(BaseModel):
    """Says whether a real model contributed to an answer, and why not when it did not."""

    status: str = "not_configured"
    provider: Optional[str] = None
    model: Optional[str] = None
    prompt_version: Optional[str] = None
    attempts: int = 0

    @property
    def used(self) -> bool:
        return self.status == "used"


def _listing_text(record: NormalizedProductRecord) -> str:
    raw = record.raw_payload_ref or {}
    return json.dumps({k: raw[k] for k in _FIELDS if k in raw}, ensure_ascii=False, sort_keys=True, default=str)


class MatcherArbiter:
    def __init__(self, provider: Optional[BaseLLMProvider], clock: Callable[[], float] = time.monotonic):
        self.provider = provider
        self._clock = clock
        self._calls: Deque[float] = deque()  # call times in the last hour, for this tenant and process

    def _within_budget(self) -> bool:
        now = self._clock()
        while self._calls and now - self._calls[0] >= 3600:
            self._calls.popleft()
        if len(self._calls) >= settings.llm_max_calls_per_hour:
            return False
        self._calls.append(now)
        return True

    async def propose(
        self,
        competitor: NormalizedProductRecord,
        candidate: NormalizedProductRecord,
        tau: float,
        rule_match_type: str,
    ) -> Tuple[Optional[MatcherProposal], LLMInvocation]:
        """Returns an accepted proposal, or None with the reason for the fallback."""
        if self.provider is None:
            return None, LLMInvocation()
        call = LLMInvocation(
            provider=self.provider.name, model=self.provider.model, prompt_version=PromptRegistry.MATCHER_PROMPT_VERSION
        )

        def fallback(status: str) -> Tuple[None, LLMInvocation]:
            call.status = status
            logger.info("Rule-based result used", reason=status, sku=competitor.sku)
            return None, call

        if tau < settings.agentic_escalation_threshold:
            return fallback("skipped_below_threshold")
        if rule_match_type == "CONTRADICTORY_LISTING":
            return fallback("skipped_rule_contradiction")  # no proposal may remove this finding
        texts = [_listing_text(competitor), _listing_text(candidate)]
        flagged = competitor.content_flags or candidate.content_flags
        if flagged or should_quarantine(*texts).suspicious:
            return fallback("blocked_suspicious_content")

        prompt = "\n".join(
            [
                f"Similarity score: {tau}",
                f"Rule-based match type: {rule_match_type}",
                wrap_for_llm(texts[0][:_MAX_LISTING_CHARS], "competitor_listing"),
                wrap_for_llm(texts[1][:_MAX_LISTING_CHARS], "internal_product"),
            ]
        )
        status = "budget_exhausted"
        for _ in range(settings.llm_max_attempts):
            if not self._within_budget():
                return fallback(status)
            call.attempts += 1
            try:
                text = await asyncio.wait_for(
                    self.provider.generate_response(prompt, PromptRegistry.MATCHER_ARBITER_PROMPT),
                    timeout=settings.llm_timeout_seconds,
                )
                proposal = MatcherProposal.model_validate_json(text)
            except asyncio.TimeoutError:
                status = "timeout"
            except ValidationError:
                status = "malformed_output"
            except Exception as exc:  # any provider failure must leave the rule-based path working
                logger.warning("Model call failed", error=type(exc).__name__)
                status = "provider_error"
            else:
                if proposal.verdict not in {rule_match_type, "DIRECT_SUBSTITUTE", "CONTRADICTORY_LISTING"}:
                    return fallback("unsupported_proposal")  # a stronger claim than the evidence supports
                call.status = "used"
                return proposal, call
        return fallback(status)
