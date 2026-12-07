"""Focus list (config/watchlist.yaml): which listings belong to which item."""
from __future__ import annotations

import json
import sqlite3


def cond_group(condition: str | None) -> str:
    """'used' for used and refurbished, else 'new'."""
    return "used" if condition in ("used", "refurbished") else "new"


def condition_ok(item: dict, condition: str | None) -> bool:
    want = (item.get("condition") or "any").lower()
    return want == "any" or want == cond_group(condition)


def _eq(have, want) -> bool:
    if isinstance(want, list):
        return any(_eq(have, w) for w in want)
    if isinstance(want, str) and isinstance(have, str):
        return have.lower() == want.lower()
    return have == want


def matches(item: dict, category: str | None, model_id: str | None, specs: dict) -> bool:
    """Do a classified listing's category, model and specs satisfy the item's
    ``match`` rules? (Condition is checked apart: ``condition_ok``.)"""
    if item.get("category") and category != item["category"]:
        return False
    m = item.get("match") or {}
    if m.get("models") and model_id not in m["models"]:
        return False
    for k, v in (m.get("specs") or {}).items():
        if not _eq(specs.get(k), v):
            return False
    for k, v in (m.get("min") or {}).items():
        if specs.get(k) is None or specs[k] < v:
            return False
    for k, v in (m.get("max") or {}).items():
        if specs.get(k) is None or specs[k] > v:
            return False
    return bool(m)


class SpecIndex:
    """Catalog specs by model id, loaded once per run."""

    def __init__(self, conn: sqlite3.Connection):
        self.models = {r["model_id"]: json.loads(r["specs"] or "{}")
                       for r in conn.execute("SELECT model_id, specs FROM catalog")}

    def specs(self, model_id: str | None, listing_specs: str | dict | None) -> dict:
        ls = json.loads(listing_specs) if isinstance(listing_specs, str) else (listing_specs or {})
        return {**self.models.get(model_id or "", {}), **ls}


def matching_listings(conn: sqlite3.Connection, item: dict, idx: SpecIndex | None = None) -> set[tuple[str, str]]:
    """(source_id, listing_id) of every classified listing the item covers
    (any condition)."""
    idx = idx or SpecIndex(conn)
    rows = conn.execute("""SELECT source_id, listing_id, category, model_id, specs, condition
                           FROM listings WHERE status = 'classified' AND category = ?""",
                        (item.get("category"),))
    return {(r["source_id"], r["listing_id"]) for r in rows
            if matches(item, r["category"], r["model_id"], idx.specs(r["model_id"], r["specs"]))}
