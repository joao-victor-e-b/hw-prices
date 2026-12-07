"""Enjoei (enjoei.com.br), a used-goods marketplace.

Its search page is rendered in the browser from the site's public GraphQL
search endpoint (``enjusearch.enjoei.com.br/graphql``, named in the page's
own HTML); we send the same kind of query, no login. Search is loose (a
"rtx 3090" query also returns nobreaks and clothes), so the orchestrator
keeps only results whose title names a hardware category.

Enjoei shows no city on search results, and no card plan: the price is the
listed price. Paging works with the edge cursor ("50:N"; tested 2026-12-07,
four pages, no repeats); results drift off-topic after page 1, so the
registry caps broad scans at a few pages.
"""
from __future__ import annotations

from ..classify import infer_condition
from ..models import RawListing
from .base import Source

ENDPOINT = "https://enjusearch.enjoei.com.br/graphql"
BASE = "https://www.enjoei.com.br"

QUERY = """query searchProducts($term: String!, $first: Int, $after: String) {
  search(products: {term: $term}) {
    products(first: $first, after: $after) {
      total
      edges { cursor node { id used path title { name } price { original current }
        store { path displayable { name } } } }
    }
  }
}"""


def parse(payload: dict, source_id: str) -> tuple[list[RawListing], str | None]:
    """(listings, cursor of the last edge) from one GraphQL response."""
    if payload.get("errors"):
        raise ValueError(f"GraphQL errors: {payload['errors'][:2]}")
    products = (((payload.get("data") or {}).get("search") or {}).get("products") or {})
    edges = products.get("edges") or []
    out = []
    for e in edges:
        n = e.get("node") or {}
        title = ((n.get("title") or {}).get("name") or "").strip()
        price = (n.get("price") or {}).get("current")
        if not n.get("id") or not title or not price:
            continue
        store = n.get("store") or {}
        seller = ((store.get("displayable") or {}).get("name") or "").strip()
        if not seller and store.get("path") not in (None, "", "@"):
            seller = store["path"]
        out.append(RawListing(
            source_id=source_id,
            listing_id=str(n["id"]),
            url=f"{BASE}/p/{n.get('path') or n['id']}",
            title=title,
            condition=infer_condition(title, "used" if n.get("used", True) else "new"),
            price_cash=float(price),
            seller=seller or None,
            in_stock=True,
        ))
    cursor = edges[-1].get("cursor") if edges else None
    return out, cursor


class EnjoeiSource(Source):
    conditions = ("used",)

    def _query(self, term: str, after: str | None) -> dict:
        r = self.post(ENDPOINT, json={"query": QUERY, "variables": {
            "term": term, "first": int(self.cfg.get("page_size", 50)), "after": after}},
            headers={"Origin": BASE, "Referer": BASE + "/"})
        return r.json()

    def search(self, query: str, max_pages: int = 1) -> list[RawListing]:
        out, seen, after = [], set(), None
        for _ in range(max(1, min(max_pages, self.max_pages))):
            items, cursor = parse(self._query(query, after), self.id)
            new = [i for i in items if i.listing_id not in seen]
            if not new:
                break
            seen.update(i.listing_id for i in new)
            out.extend(new)
            if not cursor or cursor == after:
                break
            after = cursor
        return out

    def scan_category(self, category: str) -> list[RawListing]:
        out: list[RawListing] = []
        for q in self.categories().get(category) or []:
            out.extend(self.search(q, self.max_pages))
        return out


SOURCE = EnjoeiSource
