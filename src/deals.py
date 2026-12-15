"""The good-deal rule (thresholds in config/rules.yaml ``deals``).

Per focus item and condition group (new / used, refurbished counted as used),
over the ``window_days`` before this run:
- the item's ``alert_below`` (when set): a listing at or under it;
- once the group has ``min_history_days`` of history and ``min_listings``
  distinct listings: a listing at least ``below_median`` under the window's
  median (each listing counted once, at its lowest price) and under every
  price seen in the window;
- a price under ``suspect_below`` x the median is suspect (scam, accessory,
  wrong model): reported weekly, never notified;
- price tiers (``tier_by``, e.g. an SSD's product line, a board's chipset):
  in those categories both checks compare a listing with its own tier, since
  one item spans R$ 1.000 QLC drives and R$ 3.000 flagships, or A620 and X870E
  boards. The median rule needs ``tier_min_listings`` in the tier; the suspect
  check uses the tier's median when it has 3+ listings, else the item's 25th
  percentile (a cheap tier is low, not suspect);
- one ping per listing; another only after a further ``renotify_drop``.
Prices compared are the cash/Pix price; out-of-stock listings never count.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from dataclasses import replace
from statistics import median, quantiles

from . import config, store
from .models import Classification, RawListing
from .watch import SpecIndex, cond_group, condition_ok, matches, matching_tiers, tier_of


@dataclass
class WindowStats:
    n_listings: int
    median: float | None
    low: float | None
    first_ts: str | None
    p25: float | None = None
    tier: str | None = None     # the price tier these stats cover (None: the whole item)

    def history_days(self, now: str) -> float:
        if not self.first_ts:
            return 0.0
        return (store.parse_ts(now) - store.parse_ts(self.first_ts)).total_seconds() / 86400


@dataclass
class Deal:
    item: dict
    raw: RawListing
    rule: str                  # alert_below | median
    price: float
    stats: WindowStats


def price_stats(prices: list[float], first_ts: str | None = None, tier: str | None = None) -> WindowStats:
    if not prices:
        return WindowStats(0, None, None, None, None, tier)
    p25 = quantiles(prices, n=4, method="inclusive")[0] if len(prices) > 1 else prices[0]
    return WindowStats(len(prices), float(median(prices)), min(prices), first_ts, float(p25), tier)


def suspect_base(item: WindowStats, tier: WindowStats | None, need: int) -> tuple[float, str] | None:
    """(price, label) the suspect check compares with: the tier's median when
    the tier has 3+ listings; otherwise the item's median (untiered category)
    or its 25th percentile (tiered). None: too few listings to judge."""
    if tier is not None and tier.n_listings >= 3 and tier.median:
        return tier.median, (f"mediana de {tier.tier}" if tier.tier != "?" else "mediana do grupo sem marca")
    if not item.median or item.n_listings < need:
        return None
    return (item.p25, "1º quartil do item") if tier is not None else (item.median, "mediana")


def window_lows(conn: sqlite3.Connection, group: str, since: str, until: str
                ) -> dict[tuple[str, str], tuple[float, str]]:
    """{(source, listing): (lowest cash price, first ts)} over the in-stock
    observations in [since, until) of every listing in condition group
    ``group``. One scan of the month files per group and run."""
    rows = conn.execute(
        """SELECT o.source_id, o.listing_id, MIN(o.price_cash) AS low, MIN(o.ts) AS first
           FROM observations o JOIN listings l USING (source_id, listing_id)
           WHERE o.ts >= ? AND o.ts < ? AND o.in_stock = 1 AND o.price_cash IS NOT NULL
             AND l.condition IN ({})
           GROUP BY o.source_id, o.listing_id""".format(
            "'used','refurbished'" if group == "used" else "'new'"),
        (since, until)).fetchall()
    return {(r["source_id"], r["listing_id"]): (float(r["low"]), r["first"]) for r in rows}


def window_stats(conn: sqlite3.Connection, keys: set[tuple[str, str]], group: str,
                 since: str, until: str, lows: dict | None = None, tier: str | None = None) -> WindowStats:
    """Stats over observations in [since, until) of the given listings in
    condition group ``group`` (in stock only). ``lows``: a precomputed
    ``window_lows`` for the same group and window."""
    if not keys:
        return price_stats([], tier=tier)
    if lows is None:
        lows = window_lows(conn, group, since, until)
    rows = [lows[k] for k in keys if k in lows]
    if not rows:
        return price_stats([], tier=tier)
    return price_stats([r[0] for r in rows], min(r[1] for r in rows), tier)


def evaluate(conn: sqlite3.Connection, seen: list[tuple[RawListing, Classification]],
             items: list[dict], now: str, rules: dict | None = None
             ) -> tuple[list[Deal], list[tuple[dict, RawListing, WindowStats]]]:
    """(deals to notify, suspects) among this run's listings."""
    r = rules or config.rules().get("deals") or {}
    window = timedelta(days=float(r.get("window_days", 30)))
    tier_by = r.get("tier_by") or {}
    need_suspect = max(3, int(r.get("min_listings", 10)) // 2)
    since = store.now_iso(store.parse_ts(now) - window)
    idx = SpecIndex(conn)
    keys_cache: dict[str, dict] = {}
    stats_cache: dict[tuple, WindowStats] = {}
    lows_cache: dict[str, dict] = {}
    deals: list[Deal] = []
    suspects = []
    done: set[tuple] = set()
    for raw, c in seen:
        if c.status != "classified" or not raw.in_stock or not raw.price_cash:
            continue
        specs = {**idx.models.get(c.model_id or "", {}), **c.model_specs, **c.listing_specs}
        for item in items:
            if not condition_ok(item, raw.condition) or not matches(item, c.category, c.model_id, specs):
                continue
            key = (item["id"], raw.source_id, raw.listing_id)
            if key in done:
                continue
            done.add(key)
            group = cond_group(raw.condition)
            if item["id"] not in keys_cache:
                keys_cache[item["id"]] = matching_tiers(conn, item, idx, tier_by)
            tiers = keys_cache[item["id"]]
            tier = tier_of(c.category, c.model_id, specs, tier_by)
            if group not in lows_cache:
                lows_cache[group] = window_lows(conn, group, since, now)

            def stats(t):                # t None: the whole item; else one of its tiers
                sk = (item["id"], group, t)
                if sk not in stats_cache:
                    ks = set(tiers) if t is None else {k for k, v in tiers.items() if v == t}
                    stats_cache[sk] = window_stats(conn, ks, group, since, now, lows_cache[group], t)
                return stats_cache[sk]
            item_st = stats(None)
            tier_st = stats(tier) if tier is not None else None
            st = tier_st if tier_st is not None else item_st
            price = float(raw.price_cash)
            base = suspect_base(item_st, tier_st, need_suspect)
            if base and price < float(r.get("suspect_below", 0.40)) * base[0]:
                suspects.append((item, raw, replace(st, median=base[0])))
                continue
            min_n = int(r.get("tier_min_listings", 5)) if tier_st is not None else int(r.get("min_listings", 10))
            rule = None
            below = item.get("alert_below")
            if below not in (None, "") and price <= float(below):
                rule = "alert_below"
            elif (st.median and st.n_listings >= min_n
                  and st.history_days(now) >= float(r.get("min_history_days", 14))
                  and price <= (1 - float(r.get("below_median", 0.15))) * st.median
                  and (not r.get("require_new_low", True) or price < (st.low or 0))):
                rule = "median"
            if not rule:
                continue
            last = store.last_alert_price(conn, item["id"], raw.source_id, raw.listing_id)
            if last is not None and price > last * (1 - float(r.get("renotify_drop", 0.05))):
                continue
            deals.append(Deal(item, raw, rule, price, st))
    return deals, suspects
