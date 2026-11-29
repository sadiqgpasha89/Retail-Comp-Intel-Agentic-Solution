"""Calls the real Gemini API. It costs money, so it runs only when asked:

RUN_GEMINI_LIVE=1 GEMINI_API_KEY=... GEMINI_MODEL=... python -m pytest tests/integration/test_gemini_live.py
"""

import os

import pytest

from retail_intel.agents.matcher_agent import MatcherAgent
from retail_intel.agents.tools.tool_registry import ToolRegistry
from retail_intel.core.config import settings
from retail_intel.core.providers import get_llm_provider
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizationPipeline

pytestmark = [
    pytest.mark.live_model,
    pytest.mark.asyncio,
    pytest.mark.skipif(os.environ.get("RUN_GEMINI_LIVE") != "1", reason="set RUN_GEMINI_LIVE=1 to call Gemini"),
]


async def test_gemini_returns_a_proposal_in_the_required_shape(sample_competitor_items, sample_internal_items):
    assert settings.gemini_api_key and settings.gemini_model, "set GEMINI_API_KEY and GEMINI_MODEL"
    normalizer = NormalizationPipeline()
    competitor = next(c for c in sample_competitor_items if c["competitor_sku"] == "ZEN-TV-65-OLED")
    internal = next(i for i in sample_internal_items if i["sku"] == "INT-EL-002")
    agent = MatcherAgent(ToolRegistry(), llm_provider=get_llm_provider())
    result = await agent.arbitrate_match(
        normalizer.normalize_competitor_payload(competitor), normalizer.normalize_internal_product(internal), 0.8
    )
    # "unsupported_proposal" also proves a well-formed answer: the policy refused its verdict
    assert result.llm.status in ("used", "unsupported_proposal"), result.llm
    assert result.confidence <= 0.8
