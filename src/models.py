"""What a source returns (``RawListing``) and what the classifier makes of it
(``Classification``)."""
from __future__ import annotations

from dataclasses import dataclass, field

CATEGORIES = ("gpu", "cpu", "mobo", "ram", "storage", "psu", "ups", "pc")
CONDITIONS = ("new", "used", "refurbished")
STATUSES = ("classified", "ambiguous", "unclassified", "flagged", "out_of_scope")


@dataclass
class RawListing:
    source_id: str
    listing_id: str
    url: str
    title: str
    condition: str = "new"                 # new | used | refurbished
    price_cash: float | None = None        # Pix / à vista / the only price shown
    price_card: float | None = None        # card total, when shown apart
    installments_n: int | None = None
    installment_value: float | None = None
    shipping: float | None = None          # None = not shown; 0 = free
    seller: str | None = None
    city: str | None = None
    state: str | None = None
    in_stock: bool = True
    # --- classification hints (not persisted as such) ---
    category_hint: str | None = None       # the category the scan asked for
    source_category: str | None = None     # the site's own category path
    extra_text: str = field(default="", repr=False)  # spec table / description


@dataclass
class Classification:
    status: str                            # one of STATUSES
    category: str | None = None
    model_id: str | None = None
    model_name: str | None = None
    model_specs: dict = field(default_factory=dict)    # canonical, per model
    listing_specs: dict = field(default_factory=dict)  # parsed from this listing
    reason: str | None = None              # why not classified / why flagged

    @property
    def specs(self) -> dict:
        """Model specs overlaid with what this listing states."""
        return {**self.model_specs, **self.listing_specs}
