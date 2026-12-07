"""Base class for sources.

A source lists whole categories (``scan_category``) and, when the site has a
search, answers targeted queries for the focus list (``search``). Both return
``RawListing``s; classification happens in the orchestrator. A fetch that
meets a bot wall raises ``http.Blocked``; any other failure raises too, and
the run logs it in ``run_log`` without stopping the other sources.
"""
from __future__ import annotations

from .. import http
from ..models import RawListing


class Source:
    conditions: tuple[str, ...] = ("new",)   # what the site sells
    has_search: bool = True

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.id = cfg["id"]
        self.gap = float(cfg.get("gap_s", 5))
        self.max_pages = int(cfg.get("max_pages", 60))
        self.session = http.session()
        self.requests = 0

    def get(self, url: str, **kw):
        self.requests += 1
        return http.fetch(self.session, url, gap=self.gap, **kw)

    def post(self, url: str, **kw):
        self.requests += 1
        return http.fetch(self.session, url, method="POST", gap=self.gap, **kw)

    def categories(self) -> dict[str, list]:
        return self.cfg.get("categories") or {}

    def scan_category(self, category: str) -> list[RawListing]:
        raise NotImplementedError

    def search(self, query: str, max_pages: int = 1) -> list[RawListing]:
        raise NotImplementedError

    def probe(self) -> str:
        """One plain request to the registry's probe_url: a reachability test."""
        url = self.cfg.get("probe_url") or self.cfg.get("url")
        r = self.get(url)
        return f"HTTP {r.status_code}, {len(r.content)} bytes"
