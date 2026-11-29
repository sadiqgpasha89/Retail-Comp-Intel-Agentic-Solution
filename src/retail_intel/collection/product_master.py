"""Validated import of the internal product master, with a reconciliation report."""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from retail_intel.domain.observations import canonical_json
from retail_intel.domain.sources import IDENTIFIER_PATTERN, validate_gtin_checksum

MAX_PRODUCTS = 5000


class InternalProduct(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    sku: str = Field(pattern=IDENTIFIER_PATTERN)
    title: str = Field(min_length=1, max_length=500)
    brand: str = Field(min_length=1, max_length=200)
    current_price: float = Field(gt=0, le=1_000_000_000)
    currency: Literal["USD"] = "USD"
    cost_of_goods: Optional[float] = Field(default=None, ge=0, le=1_000_000_000)
    msrp: Optional[float] = Field(default=None, gt=0)
    map_price: Optional[float] = Field(default=None, gt=0)
    inventory_units: Optional[int] = Field(default=None, ge=0)
    gtin: str = ""
    category: str = Field(default="", max_length=300)
    gpc_category: str = Field(default="99999999", pattern=r"^\d{8}$")
    unit_measure: str = Field(default="count", max_length=20)
    pack_size: int = Field(default=1, ge=1, le=1_000_000)
    attributes: Dict[str, Any] = Field(default_factory=dict)
    stock_status: str = Field(default="IN_STOCK", max_length=40)
    description: str = Field(default="", max_length=4000)
    image_url: str = Field(default="", max_length=2048)

    @field_validator("gtin")
    @classmethod
    def _gtin(cls, value: str) -> str:
        if value and not validate_gtin_checksum(value):
            raise ValueError("the GTIN check digit is wrong")
        return value


class ProductImportRequest(BaseModel):
    products: List[InternalProduct] = Field(min_length=1, max_length=MAX_PRODUCTS)
    mode: Literal["upsert", "replace"] = "upsert"
    dry_run: bool = True

    @model_validator(mode="after")
    def _unique(self):
        for field in ("sku", "gtin"):
            values = [v for p in self.products if (v := getattr(p, field))]
            repeated = sorted({v for v in values if values.count(v) > 1})
            if repeated:
                raise ValueError(f"Duplicate {field} in the request: {repeated[:10]}")
        return self


class Reconciliation(BaseModel):
    mode: str
    dry_run: bool
    created: List[str] = Field(default_factory=list)
    updated: Dict[str, List[str]] = Field(default_factory=dict)  # sku -> changed fields
    unchanged: List[str] = Field(default_factory=list)
    removed: List[str] = Field(default_factory=list)
    total_after: int = 0


def import_products(state, request: ProductImportRequest, actor: str) -> Reconciliation:
    """All or nothing. A dry run (the default) reports the effect and changes nothing."""
    report = Reconciliation(mode=request.mode, dry_run=request.dry_run)
    with state.observations.transaction():
        state.refresh_catalog()
        current = {item["sku"]: item for item in state.internal_raw_list}
        result = {} if request.mode == "replace" else dict(current)
        for product in request.products:
            given = product.model_dump(exclude_unset=True)
            old = current.get(product.sku)
            # An upsert keeps the fields that the request does not name.
            new = {**(old or {}), **given} if request.mode == "upsert" else product.model_dump(exclude_none=True)
            result[product.sku] = new
            if old is None:
                report.created.append(product.sku)
            elif changed := sorted(k for k in {*old, *new} if old.get(k) != new.get(k)):
                report.updated[product.sku] = changed
            else:
                report.unchanged.append(product.sku)
        report.removed = sorted(set(current) - set(result))
        report.total_after = len(result)
        gtins = [v for item in result.values() if (v := item.get("gtin"))]
        clashes = sorted({g for g in gtins if gtins.count(g) > 1})
        new_clashes = [g for g in clashes if any(p.gtin == g for p in request.products)]
        if new_clashes:
            raise ValueError(f"GTIN already used by another product: {new_clashes[:10]}")
        if not request.dry_run:
            payload = canonical_json(request.model_dump())
            evidence_uri, _ = state.observations.put_evidence(payload)
            state.publish_catalog(list(result.values()), state.competitor_raw_list, state.catalog_has_graph)
            state.audit_log.record(
                actor,
                "product_master_import",
                "catalog",
                "internal",
                {
                    "mode": request.mode,
                    "evidence": evidence_uri,
                    "created": len(report.created),
                    "updated": len(report.updated),
                    "removed": len(report.removed),
                },
            )
    return report
