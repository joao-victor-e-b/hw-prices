"""The weekly report (Portuguese, WhatsApp-sized blocks).

Per focus item, over the last 7 days and against the 7 before: the lowest new
price and its store, the lowest used price and its city, the median used
price, how many listings new and used. Then the market's largest moves among
classified models, new models in the watched categories, suspect prices,
source health and the dashboard link.

"Price of a listing in a week" = its lowest in-stock cash price that week.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import timedelta
from statistics import median

from . import config, store
from .notify import money, safe_text
from .deals import price_stats, suspect_base
from .watch import SpecIndex, cond_group, condition_ok, matching_tiers

_CATS = {"gpu": "GPU", "cpu": "CPU", "mobo": "placa-mãe", "ram": "RAM", "storage": "armazenamento",
         "psu": "fonte", "ups": "nobreak", "pc": "computador"}


def _week_rows(conn: sqlite3.Connection, since: str, until: str) -> dict[tuple, sqlite3.Row]:
    rows = conn.execute(
        """SELECT o.source_id, o.listing_id, MIN(o.price_cash) AS price,
                  l.title, l.url, l.condition, l.seller, l.city, l.state, l.model_id, l.category
           FROM observations o JOIN listings l USING (source_id, listing_id)
           WHERE o.ts >= ? AND o.ts < ? AND o.in_stock = 1 AND o.price_cash IS NOT NULL
             AND l.status = 'classified'
           GROUP BY o.source_id, o.listing_id""", (since, until)).fetchall()
    return {(r["source_id"], r["listing_id"]): r for r in rows}


def _pct(new: float | None, old: float | None) -> str:
    if not new or not old:
        return ""
    p = (new / old - 1) * 100
    if abs(p) < 0.5:
        return " (=)"
    return f" ({'+' if p > 0 else '−'}{abs(p):.0f}%)"


def _group_stats(rows: list) -> dict:
    if not rows:
        return {"n": 0}
    best = min(rows, key=lambda r: r["price"])
    return {"n": len(rows), "low": float(best["price"]), "best": best,
            "median": float(median(float(r["price"]) for r in rows))}


def item_block(item: dict, this: dict, prev: dict, keys: set) -> str:
    lines = [f"*{item['name']}*"]
    want = (item.get("condition") or "any").lower()
    for group in ("new", "used"):
        if want not in ("any", group):
            continue
        cur = _group_stats([r for k, r in this.items() if k in keys and cond_group(r["condition"]) == group])
        old = _group_stats([r for k, r in prev.items() if k in keys and cond_group(r["condition"]) == group])
        label = "Novo" if group == "new" else "Usado"
        if not cur["n"]:
            lines.append(f"{label}: sem anúncios")
            continue
        b = cur["best"]
        if group == "new":
            lines.append(f"{label}: menor {money(cur['low'])} ({safe_text(b['seller'] or b['source_id'])})"
                         f"{_pct(cur['low'], old.get('low'))} · {cur['n']} anúncio(s)")
        else:
            place = "/".join(x for x in (b["city"], b["state"]) if x) or b["source_id"]
            lines.append(f"{label}: menor {money(cur['low'])} ({safe_text(place)}) · mediana "
                         f"{money(cur['median'])}{_pct(cur['median'], old.get('median'))} · {cur['n']} anúncio(s)")
    return "\n".join(lines)


def market_moves(this: dict, prev: dict, names: dict, top: int, min_n: int) -> str | None:
    def by_model(rows):
        d = defaultdict(list)
        for r in rows.values():
            if r["model_id"]:
                d[(r["model_id"], cond_group(r["condition"]))].append(float(r["price"]))
        return d
    a, b = by_model(this), by_model(prev)
    moves = []
    for k, prices in a.items():
        if len(prices) >= min_n and len(b.get(k, [])) >= min_n:
            m1, m0 = median(prices), median(b[k])
            moves.append(((m1 / m0 - 1) * 100, k, m1))
    if not moves:
        return None
    moves.sort()
    def fmt(p, k, m):
        cond = "novo" if k[1] == "new" else "usado"
        return f"{'−' if p < 0 else '+'}{abs(p):.0f}% {names.get(k[0], k[0])} ({cond}) → {money(m)}"
    drops = [fmt(*x) for x in moves[:top] if x[0] <= -1]
    rises = [fmt(*x) for x in reversed(moves[-top:]) if x[0] >= 1]
    if not drops and not rises:
        return "*Mercado*: medianas estáveis (±1%) na semana."
    out = ["*Mercado: maiores quedas*"] + (drops or ["—"]) + ["*Maiores altas*"] + (rises or ["—"])
    return "\n".join(out)


def source_health(conn: sqlite3.Connection, since: str) -> str:
    rows = conn.execute("""SELECT source_id, status, COUNT(*) AS n, SUM(found) AS found
                           FROM run_log WHERE ts >= ? AND job != 'probe'
                           GROUP BY source_id, status""", (since,)).fetchall()
    per = defaultdict(dict)
    for r in rows:
        per[r["source_id"]][r["status"]] = (r["n"], r["found"] or 0)
    lines = ["*Fontes (7 dias)*"]
    for sid, st in sorted(per.items()):
        ok = st.get("ok", (0, 0))
        bad = ", ".join(f"{s} {n}x" for s, (n, _) in st.items() if s != "ok")
        lines.append(f"{sid}: {ok[0]} ok" + (f", {bad}" if bad else "") + f" · {ok[1]} anúncios lidos")
    off = [s["id"] for s in config.registry(include_disabled=True) if not s.get("enabled", True)]
    if off:
        lines.append("desativadas (bloqueio/sem módulo): " + ", ".join(off))
    return "\n".join(lines)


def build(conn: sqlite3.Connection, items: list[dict], now: str, rules: dict | None = None) -> list[str]:
    r = rules or config.rules().get("report") or {}
    dr = config.rules().get("deals") or {}
    t_now = store.parse_ts(now)
    w1 = store.now_iso(t_now - timedelta(days=7))
    w0 = store.now_iso(t_now - timedelta(days=14))
    this, prev = _week_rows(conn, w1, now), _week_rows(conn, w0, w1)
    names = {row["model_id"]: row["name"] for row in conn.execute("SELECT model_id, name FROM catalog")}
    idx = SpecIndex(conn)

    seen = conn.execute("""SELECT status, COUNT(*) AS n FROM listings WHERE last_seen >= ?
                           GROUP BY status""", (w1,)).fetchall()
    total = sum(x["n"] for x in seen) or 0
    by = {x["status"]: x["n"] for x in seen}
    first = conn.execute("SELECT MIN(first_seen) AS t FROM listings").fetchone()["t"]
    head = [f"📊 *Hardware BR* — semana até {t_now.strftime('%d/%m/%Y')}",
            f"{total} anúncios vistos; {by.get('classified', 0)} classificados, "
            f"{by.get('ambiguous', 0)} ambíguos, {by.get('unclassified', 0)} sem modelo, "
            f"{by.get('flagged', 0)} acessórios, kits, lotes ou defeito."]
    if first and first > w0:
        head.append("(histórico começou em " + store.parse_ts(first).strftime("%d/%m") +
                    ": variações semanais aparecem a partir da 2ª semana)")
    blocks = ["\n".join(head)]

    suspects = []
    tier_by = dr.get("tier_by") or {}
    for item in items:
        tiers = matching_tiers(conn, item, idx, tier_by)
        keys = set(tiers)
        blocks.append(item_block(item, this, prev, keys))
        for group in ("new", "used"):
            rows = {k: x for k, x in this.items() if k in keys and cond_group(x["condition"]) == group
                    and condition_ok(item, x["condition"])}
            item_st = price_stats([float(x["price"]) for x in rows.values()])
            for k, x in rows.items():
                t = tiers[k]
                tier_st = None if t is None else price_stats(
                    [float(y["price"]) for j, y in rows.items() if tiers[j] == t], tier=t)
                base = suspect_base(item_st, tier_st, 3)
                if base and float(x["price"]) < float(dr.get("suspect_below", 0.40)) * base[0]:
                    suspects.append((item, x, base))

    mv = market_moves(this, prev, names, int(r.get("moves_top", 5)), int(r.get("min_listings_for_move", 3)))
    if mv:
        blocks.append(mv)

    watched = {i.get("category") for i in items}
    new_models = conn.execute("SELECT model_id, name, category FROM catalog WHERE first_seen >= ? "
                              "ORDER BY category, name", (w1,)).fetchall()
    new_models = [m for m in new_models if m["category"] in watched]
    if new_models and not (first and first > w1):
        lines = [f"*Novos no catálogo ({len(new_models)})*"]
        lines += [f"{_CATS.get(m['category'], m['category'])}: {m['name']}" for m in new_models[:15]]
        if len(new_models) > 15:
            lines.append(f"… e mais {len(new_models) - 15}")
        blocks.append("\n".join(lines))

    if suspects:
        lines = [f"*Preços suspeitos (< {float(dr.get('suspect_below', 0.4)) * 100:.0f}% do preço de referência; sem alerta)*"]
        for item, x, (ref, label) in suspects[:8]:
            lines.append(f"{item['name']}: {money(float(x['price']))} ({label} {money(ref)}) {x['url']}")
        blocks.append("\n".join(lines))

    blocks.append(source_health(conn, w1))
    url = r.get("dashboard_url")
    blocks.append(f"Painel: {url}" if url else "Painel: em breve (GitHub Pages)")
    return blocks
