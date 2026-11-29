"""The one pricing path of the live system: catalog record -> comparable price in the catalog currency.

Every price that the API returns or that a comparison, recommendation or policy check uses comes from
:func:`quote_listing`, which applies :func:`retail_intel.domain.pricing.compute_effective_price`.
A price that cannot be compared honestly (no FX rate, tax-inclusive without a rate, unknown requested
shipping) has no amount; `gap` says why.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Set

from pydantic import BaseModel, Field, ValidationError

from retail_intel.domain.availability import Availability, AvailabilityState, classify_availability
from retail_intel.domain.pricing import (
    Condition,
    DiscountKind,
    EffectivePrice,
    FxError,
    FxRates,
    Offer,
    OfferType,
    PriceBasis,
    TaxTreatment,
    compute_effective_price,
    convert,
    money,
)

CATALOG_CURRENCY = "USD"  # the internal catalog is priced in this currency; comparisons happen in it
MAX_OFFERS = 20
PURCHASABLE = frozenset({AvailabilityState.IN_STOCK, AvailabilityState.LOW_STOCK})


class QuoteRequest(BaseModel):
    """What the caller asks to be priced. The default is one listing, offers open to every shopper, no shipping."""

    quantity: int = Field(default=1, ge=1, le=1000)
    assume_conditions: Set[Condition] = Field(default_factory=set)
    include_shipping: bool = False


class FxUsed(BaseModel):
    from_currency: str
    to_currency: str
    rate: Decimal  # units of to_currency for 1 unit of from_currency
    as_of: datetime
    source: str


class PriceQuote(BaseModel):
    comparable: bool
    currency: str = CATALOG_CURRENCY  # currency of the amounts below
    source_currency: str = CATALOG_CURRENCY  # currency of the listing and of `breakdown`
    effective_price: Optional[Decimal] = None  # per listing, after offers
    per_item_price: Optional[Decimal] = None  # per single item of the pack
    pack_size: int = 1
    quantity: int = 1
    breakdown: Optional[EffectivePrice] = None
    offer_types: Dict[str, OfferType] = Field(default_factory=dict)
    fx: Optional[FxUsed] = None
    flags: List[str] = Field(default_factory=list)
    gap: Optional[str] = None  # why there is no comparable price

    def for_pack(self, pack_size: int) -> Optional[Decimal]:
        """The price of `pack_size` items at this listing's per-item price, so that unlike packs compare."""
        if self.effective_price is None:
            return None
        return money(self.effective_price * max(1, pack_size) / self.pack_size)


def legacy_offers(raw: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The only reader of the old `on_page_coupon` and `cart_discount` amounts: it turns them into offers.
    A record with structured `offers` ignores them, so that no discount counts twice."""
    out: List[Dict[str, Any]] = []
    for field, offer_type, conditions, label in (
        ("on_page_coupon", OfferType.CLIPPED_COUPON, [Condition.CLIP_REQUIRED], "On-page coupon"),
        ("cart_discount", OfferType.CART_DISCOUNT, [], "Cart discount"),
    ):
        amount = _decimal(raw.get(field))
        if amount is not None and amount > 0:
            out.append(
                {
                    "offer_id": f"legacy-{field}",
                    "offer_type": offer_type,
                    "kind": DiscountKind.AMOUNT_OFF,
                    "value": amount,
                    "conditions": conditions,
                    "description": label,
                }
            )
    return out


def _decimal(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def _whole(value: Any) -> Optional[int]:
    """A non-negative whole number, also from text, as the ingestion payload reads it."""
    number = _decimal(value)
    return int(number) if number is not None and number == number.to_integral_value() else None


def _offers(raw: Mapping[str, Any], flags: List[str]) -> List[Offer]:
    given = raw.get("offers") or []
    if not isinstance(given, list):
        flags.append("OFFER_INVALID")
        return []
    if len(given) > MAX_OFFERS:
        flags.append("OFFERS_TRUNCATED")
    offers: Dict[str, Offer] = {}
    for item in given[:MAX_OFFERS] if given else legacy_offers(raw):
        try:
            offer = Offer.model_validate(item)
            if offer.value < 0 or offer.offer_id in offers:
                raise ValueError("negative or repeated offer")
        except (ValidationError, ValueError, TypeError, ArithmeticError):
            flags.append("OFFER_INVALID")  # not applied: the price is never lower than the evidence supports
            continue
        # A window without a time zone cannot be compared with the evaluation time.
        for name in ("valid_from", "valid_to"):
            moment = getattr(offer, name)
            if moment is not None and moment.tzinfo is None:
                setattr(offer, name, moment.replace(tzinfo=timezone.utc))
        offers[offer.offer_id] = offer
    return list(offers.values())


def quote_listing(
    raw: Mapping[str, Any],
    *,
    price_field: str = "scraped_base_price",
    fx: Optional[FxRates] = None,
    request: Optional[QuoteRequest] = None,
    at: Optional[datetime] = None,
) -> PriceQuote:
    """Prices one catalog record. `price_field` holds the selling price before offers."""
    request = request or QuoteRequest()
    flags: List[str] = []
    currency = str(raw.get("currency") or "").strip().upper()
    if not currency:
        currency = CATALOG_CURRENCY
        flags.append("CURRENCY_ASSUMED")  # the record names none; shown wherever the price is shown
    pack = max(1, _whole(raw.get("pack_size")) or 1)
    base = {"source_currency": currency, "pack_size": pack, "quantity": request.quantity}

    def gap(reason: str, flag: str, breakdown: Optional[EffectivePrice] = None) -> PriceQuote:
        return PriceQuote(comparable=False, gap=reason, flags=sorted({*flags, flag}), breakdown=breakdown, **base)

    price = _decimal(raw.get(price_field))
    if price is None or price <= 0:
        return gap("the record has no positive price", "PRICE_MISSING")
    try:
        treatment = TaxTreatment(str(raw.get("tax_treatment") or "UNKNOWN").upper())
    except ValueError:
        return gap("the tax treatment is not recognised", "TAX_TREATMENT_INVALID")
    tax_rate = _decimal(raw.get("tax_rate"))
    offers = _offers(raw, flags)
    try:
        breakdown = compute_effective_price(
            list_price=price,
            currency=currency,
            offers=offers,
            quantity=request.quantity,
            pack_size=pack,
            shipping_fee=_decimal(raw.get("shipping_fee")),
            free_shipping_threshold=_decimal(raw.get("free_shipping_threshold")),
            include_shipping=request.include_shipping,
            tax_treatment=treatment,
            tax_rate=tax_rate,
            basis=PriceBasis.ASSUMING_ELIGIBLE if request.assume_conditions else PriceBasis.GENERAL,
            assume_conditions=frozenset(request.assume_conditions),
            at=at or datetime.now(timezone.utc),
        )
    except (ValueError, ArithmeticError) as exc:
        return gap(f"the price cannot be calculated ({exc})", "PRICE_INVALID")
    flags += breakdown.flags
    base["offer_types"] = {o.offer_id: o.offer_type for o in offers}
    if "TAX_INCLUSIVE_RATE_UNKNOWN" in flags:
        return gap("the price includes tax at an unknown rate", "TAX_INCLUSIVE_RATE_UNKNOWN", breakdown)
    if "SHIPPING_FEE_UNKNOWN" in flags:
        return gap("shipping was requested and the fee is unknown", "SHIPPING_FEE_UNKNOWN", breakdown)

    total, used = breakdown.comparable_price, None
    if currency != CATALOG_CURRENCY:
        if fx is None:
            return gap(f"no FX rate table for {currency} -> {CATALOG_CURRENCY}", "FX_RATE_MISSING", breakdown)
        try:
            rate = convert(1, currency, CATALOG_CURRENCY, fx)
            total = convert(total, currency, CATALOG_CURRENCY, fx)
        except (FxError, ArithmeticError) as exc:
            return gap(str(exc), "FX_RATE_MISSING", breakdown)
        used = FxUsed(from_currency=currency, to_currency=CATALOG_CURRENCY, rate=rate, as_of=fx.as_of, source=fx.source)
        flags.append("FX_CONVERTED")
    return PriceQuote(
        comparable=True,
        effective_price=money(total / request.quantity),
        per_item_price=money(total / (request.quantity * pack)),
        breakdown=breakdown,
        fx=used,
        flags=sorted(set(flags)),
        **base,
    )


def listing_availability(raw: Mapping[str, Any]) -> Availability:
    """The availability of a catalog record. A missing or unrecognised status is UNKNOWN, never out of stock."""
    days = _whole(raw.get("fulfillment_latency_days"))
    return classify_availability(raw.get("stock_status"), days, days)


def is_unfulfillable_offer(availability: Availability, flagged: bool = False) -> bool:
    """True when the listing's price should not be matched: it is observed out of stock or back-ordered, or it
    shows stock with a very long delivery promise. UNKNOWN is never a finding, whatever else the record says."""
    state = availability.state
    if state == AvailabilityState.UNKNOWN:
        return False
    if state in (AvailabilityState.OUT_OF_STOCK, AvailabilityState.BACKORDER):
        return True
    worst = availability.delivery_days_max
    return flagged or (state in PURCHASABLE and worst is not None and worst >= 30)
