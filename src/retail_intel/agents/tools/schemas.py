"""Argument schemas and permissions of the agent tools. A tool call that is not listed here is refused."""

from typing import Dict, Type

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from typing_extensions import Annotated

from retail_intel.core.config import settings
from retail_intel.domain.safety import is_approved_url


def _approved(url: str) -> str:
    if url and not is_approved_url(url, settings.approved_url_domains):
        raise ValueError("The destination is not approved")
    return url


Url = Annotated[str, Field(max_length=2048), AfterValidator(_approved)]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
Text = Annotated[str, Field(max_length=4000)]
Label = Annotated[str, Field(max_length=40)]
Money = Annotated[float, Field(ge=0, le=1_000_000_000, allow_inf_nan=False)]
PackSize = Annotated[int, Field(ge=0, le=1_000_000)]


class ToolArguments(BaseModel):
    # strict: no type coercion ("5" is not 5). extra="forbid": no unknown arguments.
    model_config = ConfigDict(strict=True, extra="forbid")


class InspectPdp(ToolArguments):
    pdp_url: Url
    sku: Identifier


class QueryGraph(ToolArguments):
    oem_factory_id: Identifier


class OcrPanel(ToolArguments):
    image_url: Url
    title: Text


class CheckoutBasket(ToolArguments):
    pdp_url: Url
    base_price: Money
    on_page_coupon: Money = 0.0
    cart_discount: Money = 0.0


class VerifyFulfillment(ToolArguments):
    competitor_sku: Identifier
    latency_days: Annotated[int, Field(ge=0, le=3650)]
    stock_status: Label


class UnitPrice(ToolArguments):
    effective_price: Money
    pack_size: PackSize
    unit_measure: Label


# The allow-list: every tool has a schema. All tools only read or calculate; none writes data or prices.
TOOL_SCHEMAS: Dict[str, Type[ToolArguments]] = {
    "inspect_pdp_elements": InspectPdp,
    "query_retail_knowledge_graph": QueryGraph,
    "ocr_nutrition_or_specs_panel": OcrPanel,
    "simulate_checkout_basket": CheckoutBasket,
    "verify_fulfillment_inventory": VerifyFulfillment,
    "calculate_unit_price": UnitPrice,
}

# Least privilege: the tools that each agent may call.
AGENT_TOOLS = {
    "matcher": frozenset({"query_retail_knowledge_graph", "ocr_nutrition_or_specs_panel"}),
    "promo": frozenset({"simulate_checkout_basket"}),
    "strategy": frozenset({"verify_fulfillment_inventory"}),
}
