"""The one boundary between catalog data and the agents.

Every agent entry point passes each record through :func:`prepare`. It scans the original text, then returns
a copy with normalised, truncated text and without unapproved URLs. The original record is not changed, so
the audit evidence stays exact. A copy with ``content_flags`` is quarantined: no model sees it and the
analysis route sends the result to human review.
"""

from typing import Any, List, Set

from retail_intel.core.config import settings
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizedProductRecord
from retail_intel.domain.availability import Availability
from retail_intel.domain.listing_price import PriceQuote
from retail_intel.domain.safety import MAX_FIELD_CHARS, clean_text, is_approved_url, scan_untrusted_text

MAX_ITEMS = 100   # entries in one mapping or list
MAX_DEPTH = 5
URL_KEYS = {"pdp_url", "image_url", "url", "domain_url"}


def _clean(value: Any, flags: Set[str], key: str = "", depth: int = 0) -> Any:
    if isinstance(value, str):
        flags.update(scan_untrusted_text(value).reasons)
        if len(value) > MAX_FIELD_CHARS:
            flags.add("OVERSIZED_CONTENT")
        if key.lower() in URL_KEYS or key.lower().endswith("_url"):
            if value and not is_approved_url(value, settings.approved_url_domains):
                flags.add("UNAPPROVED_URL")
                return ""
        return clean_text(value)
    if isinstance(value, (dict, list, tuple)):
        if depth >= MAX_DEPTH or len(value) > MAX_ITEMS:
            flags.add("OVERSIZED_CONTENT")
        if depth >= MAX_DEPTH:
            return {} if isinstance(value, dict) else []
        if isinstance(value, dict):
            return {
                _clean(str(k), flags): _clean(v, flags, str(k), depth + 1)
                for k, v in list(value.items())[:MAX_ITEMS]
            }
        return [_clean(v, flags, key, depth + 1) for v in list(value)[:MAX_ITEMS]]
    return value


def prepare(record: NormalizedProductRecord) -> NormalizedProductRecord:
    """Returns the copy of a record that agents may read. A second call keeps the flags of the first."""
    flags: Set[str] = set(record.content_flags)
    fields = record.model_dump(exclude={"content_flags"})
    cleaned = {name: _clean(value, flags, name) for name, value in fields.items()}
    # The nested models hold listing text too (offer descriptions), so they are cleaned and rebuilt.
    for name, model in (("price", PriceQuote), ("availability", Availability)):
        if cleaned.get(name) is not None:
            cleaned[name] = model.model_validate(cleaned[name])
    return record.model_copy(update={**cleaned, "content_flags": sorted(flags)})


def content_flags(*records: NormalizedProductRecord) -> List[str]:
    return sorted({flag for record in records if record is not None for flag in prepare(record).content_flags})
