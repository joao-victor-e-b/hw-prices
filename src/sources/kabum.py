"""Kabum (kabum.com.br), new retail plus its marketplace sellers.

Category and search pages are Next.js pages: the listing data sits in the
``__NEXT_DATA__`` script as a JSON string (``props.pageProps.data``) whose
``catalogServer`` holds the page's products and the page count. Plain HTTP,
100 products per page (``?page_number=N&page_size=100``).

Prices per product:
- ``priceWithDiscount`` is the Pix / à vista price, ``price`` the card price
  (``maxInstallment`` "10x de R$ 282,35" is the plan behind it);
- an active ``offer`` (a timed campaign) overrides both with its own
  ``priceWithDiscount`` / ``price``.
"""
from __future__ import annotations

import html as html_mod
import json
import re
from urllib.parse import quote

from ..classify import infer_condition, norm
from ..models import RawListing
from .base import Source

BASE = "https://www.kabum.com.br"
_NEXT = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
_INST = re.compile(r"(\d+)\s*x\s*de\s*R\$\s*([\d.]+,\d{2})", re.I)

# The site's category path (normalised) -> our category.
_PATHS = [("hardware placa de video", "gpu"), ("hardware processadores", "cpu"),
          ("hardware placas-mae", "mobo"), ("hardware memoria ram", "ram"),
          ("hardware ssd", "storage"), ("hardware disco rigido", "storage"),
          ("hardware fontes", "psu"), ("nobreak", "ups"), ("computadores pc", "pc")]


def _brl(s: str) -> float:
    return float(s.replace(".", "").replace(",", "."))


def category_from_path(path: str | None) -> str | None:
    p = norm(path)
    for prefix, cat in _PATHS:
        if p.startswith(prefix) or (prefix == "nobreak" and prefix in p):
            return cat
    return None


def parse_page(text: str) -> tuple[list[dict], int]:
    """(products, total pages) from a category or search page."""
    m = _NEXT.search(text)
    if not m:
        raise ValueError("no __NEXT_DATA__ on the page")
    data = json.loads(m.group(1))["props"]["pageProps"].get("data")
    if isinstance(data, str):
        data = json.loads(data)
    cs = (data or {}).get("catalogServer") or {}
    meta = cs.get("meta") or {}
    return list(cs.get("data") or []), int(meta.get("totalPagesCount") or 0)


def _plain(html_text: str | None, limit: int = 4000) -> str:
    t = re.sub(r"<[^>]+>", " ", html_mod.unescape(html_text or ""))
    return re.sub(r"\s+", " ", t)[:limit]


def to_listing(p: dict, source_id: str, hint: str | None = None) -> RawListing | None:
    code = p.get("code")
    title = p.get("name") or ""
    if not code or not title:
        return None
    offer = p.get("offer") or {}
    cash = offer.get("priceWithDiscount") or p.get("priceWithDiscount") or None
    card = offer.get("price") or p.get("price") or None
    if not cash and not card:
        return None
    n = val = None
    im = _INST.search(p.get("maxInstallment") or "")
    if im:
        n, val = int(im.group(1)), _brl(im.group(2))
    flags = p.get("flags") or {}
    seller = p.get("sellerName") or "KaBuM!"
    lid = str(code)
    if flags.get("isMarketplace") and p.get("offerIdMarketplace"):
        lid = f"{code}:{p['offerIdMarketplace']}"
    default_cond = "refurbished" if flags.get("isOpenbox") else "new"
    path = p.get("category") or ""
    return RawListing(
        source_id=source_id,
        listing_id=lid,
        url=f"{BASE}/produto/{code}/{p.get('friendlyName') or ''}".rstrip("/"),
        title=title.strip(),
        condition=infer_condition(title, default_cond),
        price_cash=float(cash or card),
        price_card=float(card) if card else None,
        installments_n=n,
        installment_value=val,
        shipping=0.0 if flags.get("isFreeShipping") else None,
        seller=seller,
        in_stock=bool(p.get("available")),
        category_hint=category_from_path(path) or hint,
        source_category=path,
        extra_text=_plain(p.get("description")),
    )


class KabumSource(Source):
    conditions = ("new", "refurbished")

    def _pages(self, path: str, hint: str | None, max_pages: int) -> list[RawListing]:
        out: list[RawListing] = []
        page, total = 1, 1
        sep = "&" if "?" in path else "?"
        while page <= min(total, max_pages):
            r = self.get(f"{BASE}/{path}{sep}page_number={page}&page_size=100")
            r.encoding = "utf-8"
            products, total = parse_page(r.text)
            if not products:
                break
            for p in products:
                lst = to_listing(p, self.id, hint)
                if lst:
                    out.append(lst)
            page += 1
        return out

    def scan_category(self, category: str) -> list[RawListing]:
        out: list[RawListing] = []
        for path in self.categories().get(category) or []:
            out.extend(self._pages(path, category, self.max_pages))
        return out

    def search(self, query: str, max_pages: int = 1) -> list[RawListing]:
        q = quote(re.sub(r"\s+", "-", query.strip().lower()))
        return self._pages(f"busca/{q}", None, max_pages)


SOURCE = KabumSource
