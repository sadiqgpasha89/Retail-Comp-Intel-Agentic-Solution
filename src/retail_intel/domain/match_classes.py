"""Explicit match classes, hard-conflict guards and auditable match decisions (plan section 2.3)."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional

from pydantic import BaseModel, Field

from retail_intel.domain.units import UnitError, same_quantity, to_base


class MatchClass(str, Enum):
    EXACT_MATCH = "EXACT_MATCH"
    EQUIVALENT_VARIANT = "EQUIVALENT_VARIANT"  # same product, material variant difference recorded
    DIRECT_SUBSTITUTE = "DIRECT_SUBSTITUTE"
    PRIVATE_LABEL_EQUIVALENT = "PRIVATE_LABEL_EQUIVALENT"  # evidence-backed only
    COMPLEMENTARY_PRODUCT = "COMPLEMENTARY_PRODUCT"
    RELATED_PRODUCT = "RELATED_PRODUCT"
    NO_MATCH = "NO_MATCH"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class MatchTier(str, Enum):
    DETERMINISTIC = "DETERMINISTIC"
    CLASSICAL_ML = "CLASSICAL_ML"
    AGENTIC = "AGENTIC"
    HUMAN = "HUMAN"


# Maps the verdict strings emitted by the pre-existing pipeline to the plan's match classes.
# None = not a match class (an availability or safety finding handled elsewhere).
LEGACY_VERDICT_TO_CLASS: Dict[str, Optional[MatchClass]] = {
    "EXACT_MATCH": MatchClass.EXACT_MATCH,
    "EQUIVALENT_PRIVATE_LABEL": MatchClass.PRIVATE_LABEL_EQUIVALENT,
    "DIRECT_SUBSTITUTE": MatchClass.DIRECT_SUBSTITUTE,
    "CONTRADICTORY_LISTING": MatchClass.NEEDS_REVIEW,
    "NO_INTERNAL_EQUIVALENT": MatchClass.NO_MATCH,
    "NEEDS_REVIEW": MatchClass.NEEDS_REVIEW,
    "HONEYPOT_TRAP": MatchClass.NO_MATCH,
    "UNFULFILLED_PHANTOM": None,
}

# Classes that may drive price comparison automatically. Anything else needs a human or is not comparable.
PRICE_COMPARABLE = {
    MatchClass.EXACT_MATCH,
    MatchClass.EQUIVALENT_VARIANT,
    MatchClass.PRIVATE_LABEL_EQUIVALENT,
    MatchClass.DIRECT_SUBSTITUTE,
}


class ProductFacts(BaseModel):
    """The comparable facts of one listing. Missing facts are None, never defaulted."""

    brand: Optional[str] = None
    model: Optional[str] = None
    gtin: Optional[str] = None
    gtin_valid: bool = False
    pack_size: Optional[int] = None
    size_value: Optional[Decimal] = None
    size_unit: Optional[str] = None
    capacity: Optional[str] = None
    generation: Optional[str] = None  # model year / generation label
    is_bundle: Optional[bool] = None


class HardConflict(BaseModel):
    field: str
    ours: str
    theirs: str
    reason: str


def _norm(s: Optional[str]) -> Optional[str]:
    return re.sub(r"[^a-z0-9]", "", s.lower()) if s else None


def detect_hard_conflicts(ours: ProductFacts, theirs: ProductFacts) -> List[HardConflict]:
    """Facts that must block a silent auto-match (plan: pack size, model, capacity, generation, bundle)."""
    out: List[HardConflict] = []

    def add(field: str, a: object, b: object, why: str) -> None:
        out.append(HardConflict(field=field, ours=str(a), theirs=str(b), reason=why))

    if ours.gtin and theirs.gtin and ours.gtin_valid and theirs.gtin_valid and ours.gtin != theirs.gtin:
        add("gtin", ours.gtin, theirs.gtin, "Different valid product identifiers")

    if _norm(ours.brand) and _norm(theirs.brand) and _norm(ours.brand) != _norm(theirs.brand):
        add("brand", ours.brand, theirs.brand, "Different brands (private-label equivalence needs separate evidence)")
    if _norm(ours.model) and _norm(theirs.model) and _norm(ours.model) != _norm(theirs.model):
        add("model", ours.model, theirs.model, "Different model identifiers")
    if ours.pack_size is not None and theirs.pack_size is not None and ours.pack_size != theirs.pack_size:
        add("pack_size", ours.pack_size, theirs.pack_size, "Different pack quantities")
    if ours.size_value is not None and theirs.size_value is not None and ours.size_unit and theirs.size_unit:
        same = same_quantity((ours.size_value, ours.size_unit), (theirs.size_value, theirs.size_unit))
        if same is False:
            add(
                "size",
                f"{ours.size_value} {ours.size_unit}",
                f"{theirs.size_value} {theirs.size_unit}",
                "Different size / weight / volume",
            )
    if _norm(ours.capacity) and _norm(theirs.capacity) and _norm(ours.capacity) != _norm(theirs.capacity):
        add("capacity", ours.capacity, theirs.capacity, "Different capacity")
    if _norm(ours.generation) and _norm(theirs.generation) and _norm(ours.generation) != _norm(theirs.generation):
        add("generation", ours.generation, theirs.generation, "Different generation / model year")
    if ours.is_bundle is not None and theirs.is_bundle is not None and ours.is_bundle != theirs.is_bundle:
        add("bundle", ours.is_bundle, theirs.is_bundle, "One listing is a bundle, the other is not")
    return out


_PACK_PATTERNS = [
    re.compile(r"\b(\d{1,3})\s*-?\s*(?:pack|pk|ct|count)\b", re.I),
    re.compile(r"\bpack\s+of\s+(\d{1,3})\b", re.I),
    re.compile(r"\b(\d{1,3})\s*x\s*\d", re.I),
]
_GENERATION = re.compile(r"\b(?:gen(?:eration)?|series|mk)\s*\.?\s*(\d{1,3})\b", re.I)
_CAPACITY = re.compile(r"\b(\d+(?:\.\d+)?)\s*(gb|tb|mah|ah)\b", re.I)
_YEAR = re.compile(r"\b(20[0-4]\d)\b")
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*(fl\s*oz|oz|lbs?|kg|g|ml|l|litre|liter)\b", re.I)


def extract_title_facts(title: str) -> ProductFacts:
    """Best-effort extraction of pack size, size and generation from a title. Titles are untrusted marketing text,
    so these facts are *claims*; callers must prefer structured specs and physical evidence."""
    facts = ProductFacts()
    for pat in _PACK_PATTERNS:
        m = pat.search(title)
        if m:
            facts.pack_size = int(m.group(1))
            break
    m = _SIZE.search(title)
    if m:
        facts.size_value, facts.size_unit = Decimal(m.group(1)), m.group(2).lower()
    m = _YEAR.search(title) or _GENERATION.search(title)
    if m:
        facts.generation = str(int(m.group(1)))
    if found := _CAPACITY.findall(title):
        facts.capacity = " ".join(sorted(f"{value}{unit.lower()}" for value, unit in found))
    if re.search(r"\bbundle\b|\bwith free\b|\b\+\s*\w+ (?:case|kit)\b", title, re.I):
        facts.is_bundle = True
    return facts


# Specification keys that state a capacity, model or generation. Only keys that both listings state are compared.
_CAPACITY_KEYS = (
    "capacity",
    "capacity_l",
    "storage",
    "storage_gb",
    "battery_ah",
    "screen_size_in",
    "weight_capacity_lbs",
    "volume_fl_oz",
    "loads",
)
_MODEL_KEYS = ("model", "model_number", "mpn")
_GENERATION_KEYS = ("generation", "model_year", "chassis_year", "spec_sheet_model")
_COUNT_UNITS = {"count", "ct", "each", "item", "pair"}


def _specs(listing: Mapping[str, Any]) -> Dict[str, Any]:
    return {**(listing.get("attributes") or {}), **(listing.get("specifications") or {})}


def _first(specs: Mapping[str, Any], keys: tuple) -> Optional[str]:
    return next((str(specs[k]) for k in keys if specs.get(k) not in (None, "")), None)


def _stated_facts(listing: Mapping[str, Any]) -> ProductFacts:
    """Facts from the structured fields of a catalog record."""
    specs = _specs(listing)
    gtin = re.sub(r"\D", "", str(listing.get("gtin") or ""))
    facts = ProductFacts(brand=listing.get("brand") or None, model=_first(specs, _MODEL_KEYS))
    if len(gtin) in (8, 12, 13, 14):
        total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(gtin[:-1])))
        facts.gtin, facts.gtin_valid = gtin.zfill(14), (10 - total % 10) % 10 == int(gtin[-1])
    unit, quantity = str(listing.get("unit_measure") or "count").lower(), listing.get("pack_size")
    if quantity is not None:
        if unit in _COUNT_UNITS:
            facts.pack_size = int(quantity)
        else:  # for measured goods, "pack_size" holds the net quantity of one package
            facts.pack_size = 1
            try:
                to_base(quantity, unit)
                facts.size_value, facts.size_unit = Decimal(str(quantity)), unit
            except UnitError:
                pass
    year = _YEAR.search((_first(specs, _GENERATION_KEYS) or "").replace("-", " "))
    facts.generation = year.group(1) if year else _first(specs, ("generation",))
    if "is_bundle" in listing:
        facts.is_bundle = bool(listing["is_bundle"])
    return facts


def listing_conflicts(ours: Mapping[str, Any], theirs: Mapping[str, Any]) -> List[HardConflict]:
    """Hard conflicts between two catalog records. Each claim of the competitor counts: a title that
    disagrees with our record blocks the match even when its structured fields agree."""
    mine, mine_title = _stated_facts(ours), extract_title_facts(str(ours.get("title") or ""))
    for field in ("pack_size", "size_value", "size_unit", "generation", "is_bundle"):
        if getattr(mine, field) is None or (field == "pack_size" and mine_title.pack_size):
            setattr(mine, field, getattr(mine_title, field) or getattr(mine, field))
    their_stated = _stated_facts(theirs)
    their_title = extract_title_facts(str(theirs.get("title") or ""))
    # A listing that does not say "bundle" offers the single product.
    mine.is_bundle = bool(mine.is_bundle)
    their_bundle = bool(their_stated.is_bundle or their_title.is_bundle)
    their_stated.is_bundle = their_title.is_bundle = their_bundle

    my_specs, their_specs = _specs(ours), _specs(theirs)
    shared = [k for k in _CAPACITY_KEYS if k in my_specs and k in their_specs]
    if shared:
        mine.capacity = " ".join(f"{k}={my_specs[k]}" for k in shared)
        their_stated.capacity = " ".join(f"{k}={their_specs[k]}" for k in shared)

    found: Dict[str, HardConflict] = {}
    comparisons = [(mine, their_stated), (mine.model_copy(update={"capacity": mine_title.capacity}), their_title)]
    for left, right in comparisons:
        for conflict in detect_hard_conflicts(left, right):
            found.setdefault(conflict.field, conflict)
    if their_stated.generation and their_title.generation and their_stated.generation != their_title.generation:
        found.setdefault(
            "generation",
            HardConflict(
                field="generation",
                ours=str(mine.generation),
                theirs=f"{their_title.generation}/{their_stated.generation}",
                reason="The competitor listing contradicts itself on the generation",
            ),
        )
    return list(found.values())


class Resolution(BaseModel):
    match_class: Optional[MatchClass]  # None = deterministic tier cannot decide, pass to next tier
    reason: str
    conflicts: List[HardConflict] = Field(default_factory=list)


def resolve_by_identifier(ours: ProductFacts, theirs: ProductFacts) -> Resolution:
    """Deterministic tier. Exact identifiers match only when no hard conflict contradicts them (false-GTIN guard)."""
    conflicts = detect_hard_conflicts(ours, theirs)
    if ours.gtin and theirs.gtin and ours.gtin_valid and theirs.gtin_valid and ours.gtin == theirs.gtin:
        if conflicts:
            return Resolution(
                match_class=MatchClass.NEEDS_REVIEW,
                conflicts=conflicts,
                reason="Identifiers match but listing facts conflict (possible false GTIN or variant)",
            )
        return Resolution(match_class=MatchClass.EXACT_MATCH, reason="Valid GTIN equality with no conflicting facts")
    if (ours.gtin and not ours.gtin_valid) or (theirs.gtin and not theirs.gtin_valid):
        return Resolution(
            match_class=None, conflicts=conflicts, reason="GTIN present but failed checksum; ignored as an identifier"
        )
    if _norm(ours.model) and _norm(ours.model) == _norm(theirs.model) and _norm(ours.brand) == _norm(theirs.brand):
        if conflicts:
            return Resolution(
                match_class=MatchClass.NEEDS_REVIEW,
                conflicts=conflicts,
                reason="Brand and model match but variant facts conflict",
            )
        return Resolution(match_class=MatchClass.EXACT_MATCH, reason="Trusted brand + model key equality")
    return Resolution(match_class=None, conflicts=conflicts, reason="No deterministic identifier decision")


def guard_auto_match(proposed: MatchClass, conflicts: List[HardConflict]) -> MatchClass:
    """Never silently auto-match a materially different pack, model, capacity, generation or bundle."""
    if conflicts and proposed in {MatchClass.EXACT_MATCH, MatchClass.EQUIVALENT_VARIANT, MatchClass.DIRECT_SUBSTITUTE}:
        return MatchClass.NEEDS_REVIEW
    if proposed == MatchClass.PRIVATE_LABEL_EQUIVALENT:
        # A different brand and identifier are expected for private label; any other difference needs a human.
        if any(c.field not in ("brand", "gtin") for c in conflicts):
            return MatchClass.NEEDS_REVIEW
    return proposed


class MatchEvidence(BaseModel):
    kind: str  # e.g. "gtin", "spec", "image", "knowledge_graph", "model_score"
    detail: str
    reference: Optional[str] = None  # evidence URI / observation id


class ReviewOverride(BaseModel):
    reviewer: str
    previous_class: MatchClass
    new_class: MatchClass
    reason: str
    internal_sku: Optional[str] = None  # set when the reviewer chose another product
    at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class MatchDecision(BaseModel):
    decision_id: str
    competitor_listing_id: str
    internal_sku: Optional[str] = None
    match_class: MatchClass
    proposed_class: Optional[MatchClass] = None  # what the tier proposed before routing and guards
    tier: MatchTier
    confidence: float = Field(ge=0.0, le=1.0)
    feature_scores: Dict[str, float] = Field(default_factory=dict)
    evidence: List[MatchEvidence] = Field(default_factory=list)
    conflicts: List[HardConflict] = Field(default_factory=list)
    model_version: str = "unversioned"
    decided_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    overrides: List[ReviewOverride] = Field(default_factory=list)

    @property
    def effective_class(self) -> MatchClass:
        return self.overrides[-1].new_class if self.overrides else self.match_class

    @property
    def price_comparable(self) -> bool:
        return self.effective_class in PRICE_COMPARABLE

    @property
    def effective_sku(self) -> Optional[str]:
        return next((o.internal_sku for o in reversed(self.overrides) if o.internal_sku), self.internal_sku)

    def apply_override(
        self, reviewer: str, new_class: MatchClass, reason: str, internal_sku: Optional[str] = None
    ) -> None:
        if not reviewer or not reason:
            raise ValueError("Overrides require a reviewer and a reason")
        self.overrides.append(
            ReviewOverride(
                reviewer=reviewer,
                previous_class=self.effective_class,
                new_class=new_class,
                reason=reason,
                internal_sku=internal_sku,
            )
        )
