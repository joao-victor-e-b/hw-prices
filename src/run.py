"""Orchestrator / CLI.

    python -m src.run --init-db
    python -m src.run --scan broad        # whole categories, every enabled source here
    python -m src.run --scan focus-used   # watchlist queries on used-goods sources
    python -m src.run --scan focus-new    # watchlist queries on retailers
    python -m src.run --report            # weekly WhatsApp report
    python -m src.run --test-alert        # one message on each channel
    python -m src.run --probe             # one request per registry source (also disabled ones)
    python -m src.run --reclassify        # re-run the classifier over stored titles
    python -m src.run --stats             # classification summary + unclassified samples

Options: --sources a,b  --categories gpu,cpu  --dry-run (no pings, no alert
records, no git)  --git-sync (pull before, commit + push after)  --slot
2026-12-15T17:23Z (the cron slot a scan or report serves: skipped if it already
ran; src/slots.py)  --jitter S (random sleep up to S seconds before a scan)
--max-minutes M  --role cloud|pc.

Only sources whose ``runs_on`` matches the role run (--sources overrides).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from . import config, deals as deals_mod, gitsync, notify, report, slots, store
from .classify import classify
from .http import Blocked
from .models import RawListing
from .sources import load_source
from .sources.base import Source

JOBS = slots.SCAN_JOBS
_FROM_SPEC_TEXT = ("dimm_slots",)
LATE_MIN = 30            # a report this many minutes after its slot says it is late
MISSING_AFTER_MIN = 60   # no report this long after the Monday slot: scans ping about it
_BRT = timezone(timedelta(hours=-3))


def _sources(role: str, only: list[str] | None) -> list[Source]:
    out = []
    for cfg in config.registry():
        if only and cfg["id"] not in only:
            continue
        if not only and (cfg.get("runs_on") or "cloud") != role:
            continue
        src = load_source(cfg)
        if src is None:
            print(f"[{cfg['id']}] no module, skipped")
            continue
        out.append(src)
    return out


def _work(job: str, src: Source, items: list[dict], cats: list[str] | None, deadline: float):
    """Yield (label, callable returning listings) for one source and job."""
    if job == "broad":
        for cat in src.categories():
            if cats and cat not in cats:
                continue
            yield cat, (lambda c=cat: src.scan_category(c))
        return
    group = "used" if job == "focus-used" else "new"
    if group not in src.conditions or not src.has_search:
        return
    pages = int((config.rules().get("cadence") or {}).get("focus_pages", 1))
    for item in items:
        if (item.get("condition") or "any") not in (group, "any"):
            continue
        if cats and item.get("category") not in cats:
            continue
        for q in item.get("queries") or []:
            yield f"{item['id']}:{q}", (lambda q=q: src.search(q, pages))


def process(conn, raws: list[RawListing], ts: str, seen_keys: set, keepalive: float,
            counts: Counter, seen: list) -> None:
    for raw in raws:
        key = (raw.source_id, raw.listing_id)
        if key in seen_keys:
            continue
        c = classify(raw)
        if c.category is None:
            counts["irrelevant"] += 1      # search noise: no hardware category in the title
            continue
        seen_keys.add(key)
        counts["found"] += 1
        counts[c.status] += 1
        if store.upsert_catalog(conn, c, ts):
            counts["new_models"] += 1
        store.upsert_listing(conn, raw, c, ts)
        if store.insert_observation(conn, raw, ts, keepalive):
            counts["stored"] += 1
        seen.append((raw, c))


def scan(job: str, role: str, only: list[str] | None = None, cats: list[str] | None = None,
         dry_run: bool = False, max_minutes: float = 60, conn=None, sources=None,
         slot: str | None = None) -> dict:
    ts = store.now_iso()
    deadline = time.monotonic() + max_minutes * 60
    own = conn is None
    conn = conn or store.connect(config.DB_PATH)
    store.init_db(conn)
    items = config.watchlist()
    keepalive = float((config.rules().get("cadence") or {}).get("keepalive_hours", 24))
    seen: list = []
    summary = {}
    for src in (sources if sources is not None else _sources(role, only)):
        t0 = time.monotonic()
        counts: Counter = Counter()
        status, problems, parts = "ok", [], []
        seen_keys: set = set()
        for label, fn in _work(job, src, items, cats, deadline):
            if time.monotonic() > deadline:
                problems.append(f"time budget reached before {label}")
                break
            try:
                raws = fn()
            except Blocked as e:
                status = "blocked"
                problems.append(f"{label}: {e}")
                break          # a wall: stop hitting the site
            except Exception as e:   # noqa: BLE001 - logged per source, never fatal
                status = "error" if status == "ok" else status
                problems.append(f"{label}: {type(e).__name__}: {str(e)[:150]}")
                continue
            before = counts["found"]
            process(conn, raws, ts, seen_keys, keepalive, counts, seen)
            parts.append(f"{label}={counts['found'] - before}")
            conn.commit()
        secs = round(time.monotonic() - t0, 1)
        detail = "; ".join(problems + ([" ".join(parts)] if parts else []))[:2000]
        store.insert_run_log(conn, ts=ts, job=job, source_id=src.id, host=role, status=status,
                             found=counts["found"], stored=counts["stored"],
                             classified=counts["classified"], ambiguous=counts["ambiguous"],
                             unclassified=counts["unclassified"], flagged=counts["flagged"],
                             out_of_scope=counts["out_of_scope"], requests=src.requests,
                             seconds=secs, detail=detail, slot=slot)
        conn.commit()
        summary[src.id] = {"status": status, **counts, "requests": src.requests, "seconds": secs}
        print(f"[{src.id}] {job}: {status} found={counts['found']} classified={counts['classified']} "
              f"ambiguous={counts['ambiguous']} unclassified={counts['unclassified']} "
              f"flagged={counts['flagged']} out_of_scope={counts['out_of_scope']} "
              f"stored={counts['stored']} irrelevant={counts['irrelevant']} "
              f"requests={src.requests} {secs}s" + (f" | {'; '.join(problems)[:500]}" if problems else ""))

    found, suspects = deals_mod.evaluate(conn, seen, items, ts)
    sent = 0
    for d in found:
        title, body = notify.format_deal(d)
        print(f"[deal] {title}\n{body}")
        if dry_run:
            continue
        if notify.send_deal(d):
            store.record_alert(conn, ts, d.item["id"], d.raw.source_id, d.raw.listing_id, d.rule, d.price)
            sent += 1
    for item, raw, st in suspects:
        print(f"[suspect] {item['name']}: R$ {raw.price_cash} vs median {st.median} {raw.url}")
    conn.commit()
    if not dry_run:
        summary["_report_watch"] = report_watchdog(conn, store.parse_ts(ts))
    if own:
        conn.close()
    summary["_deals"] = {"found": len(found), "sent": sent, "suspects": len(suspects)}
    return summary


def _brt(t: datetime) -> str:
    return t.astimezone(_BRT).strftime("%d/%m %H:%M")


def _actions_url(workflow: str) -> str | None:
    server, repo = os.environ.get("GITHUB_SERVER_URL"), os.environ.get("GITHUB_REPOSITORY")
    return f"{server}/{repo}/actions/workflows/{workflow}" if server and repo else None


def late_note(slot: str | None, now: datetime) -> str | None:
    """The report's first line when it goes out well after its slot."""
    if not slot:
        return None
    due = slots.parse(slot)
    late = (now - due).total_seconds() / 60
    if late < LATE_MIN:
        return None
    return (f"⚠️ Relatório atrasado: era para {_brt(due)} (BRT), saiu {_brt(now)} "
            f"({late / 60:.0f} h depois).")


def report_status(res: dict) -> str:
    if res["messages"] and res["whatsapp"] == res["messages"]:
        return "sent"
    return "fallback" if res["delivered"] else "failed"


def run_report(dry_run: bool, slot: str | None = None, git_sync: bool = False,
               now: datetime | None = None) -> int:
    """Build and send the weekly report. With a slot: skipped (exit 0) when
    that slot's report already went out. Each real send is logged in
    report_log (and committed with ``git_sync``). Exit 1 unless WhatsApp took
    every message: a red run (GitHub emails) on top of the ntfy fallback."""
    now = now or datetime.now(timezone.utc)
    conn = store.connect(config.DB_PATH)
    store.init_db(conn)
    if slot and not dry_run and slots.slot_done(conn, "report", slot):
        conn.close()
        print(f"[report] slot {slot} already sent: skipped")
        return 0
    blocks = report.build(conn, config.watchlist(), store.now_iso(now))
    note = late_note(slot, now)
    if note:
        blocks.insert(0, note)
    max_chars = int((config.rules().get("report") or {}).get("max_chars", 900))
    for i, m in enumerate(notify.pack(blocks, max_chars), 1):
        print(f"----- mensagem {i}\n{m}")
    if dry_run:
        conn.close()
        return 0
    res = notify.send_report(blocks, max_chars)
    status = report_status(res)
    late = round((now - slots.parse(slot)).total_seconds() / 60) if slot else None
    store.insert_report_log(conn, ts=store.now_iso(now), slot=slot, status=status,
                            messages=res["messages"], whatsapp=res["whatsapp"],
                            ntfy=res["ntfy_fallback"], late_min=late,
                            detail=res.get("whatsapp_error"))
    conn.commit()
    conn.close()
    print(f"[report] {status}: {res}")
    if git_sync:
        gitsync.sync_db()
    if status != "sent":
        print(f"::warning::report not delivered on WhatsApp ({status}): "
              f"{res.get('whatsapp_error') or 'no message got through'}")
    return 0 if status == "sent" else 1


def report_watchdog(conn, now: datetime) -> str:
    """From any real scan: when the latest Monday report slot is over an hour
    old and no report went out for it, ping once (ntfy, then WhatsApp) and
    log it as missing, so a report that never ran is seen too."""
    slot = slots.last_slot("report", now)
    if now - slots.parse(slot) < timedelta(minutes=MISSING_AFTER_MIN):
        return "not due"
    seen = conn.execute("SELECT status FROM report_log WHERE slot = ?", (slot,)).fetchall()
    if any(r["status"] in slots.DELIVERED + ("missing",) for r in seen):
        return "ok"
    failed = any(r["status"] == "failed" for r in seen)
    msg = (f"⚠️ hw-prices: o relatório semanal de {_brt(slots.parse(slot))} (BRT) "
           + ("falhou nos dois canais." if failed else "não rodou.")
           + " Veja as execuções de report.yml no GitHub Actions.")
    ok = notify.send_ntfy(msg, title="Relatório semanal não chegou", click=_actions_url("report.yml"),
                          tags=["warning"], priority=4)
    ok = bool(notify.send_whatsapp(msg)) or ok
    if ok:
        store.insert_report_log(conn, ts=store.now_iso(now), slot=slot, status="missing",
                                detail="failed" if failed else "no run")
        conn.commit()
    print(f"[report-watch] report for {slot} missing; ping {'sent' if ok else 'NOT sent'}")
    return "pinged" if ok else "ping failed"


def probe(only: list[str] | None) -> int:
    for cfg in config.registry(include_disabled=True):
        if only and cfg["id"] not in only:
            continue
        if not cfg.get("probe_url"):
            continue
        src = Source(cfg)
        try:
            res = src.probe()
            print(f"[probe] {cfg['id']}: ok {res}")
        except Blocked as e:
            print(f"[probe] {cfg['id']}: BLOCKED {e}")
        except Exception as e:   # noqa: BLE001
            print(f"[probe] {cfg['id']}: ERROR {type(e).__name__}: {str(e)[:200]}")
    return 0


def reclassify() -> dict:
    conn = store.connect(config.DB_PATH)
    store.init_db(conn)
    counts: Counter = Counter()
    rows = conn.execute("SELECT * FROM listings").fetchall()
    for r in rows:
        raw = RawListing(r["source_id"], r["listing_id"], r["url"], r["title"],
                         condition=r["condition"] or "new", seller=r["seller"], city=r["city"],
                         state=r["state"], category_hint=r["category"],
                         source_category=r["source_category"])
        c = classify(raw)
        old = json.loads(r["specs"] or "{}")
        for k in _FROM_SPEC_TEXT:          # parsed from spec text we don't store: keep it
            if c.listing_specs.get(k) is None and old.get(k) is not None and c.status == "classified":
                c.listing_specs[k] = old[k]
        store.upsert_catalog(conn, c, r["last_seen"])
        conn.execute("""UPDATE listings SET category = ?, status = ?, model_id = ?, reason = ?, specs = ?
                        WHERE source_id = ? AND listing_id = ?""",
                     (c.category, c.status, c.model_id, c.reason,
                      json.dumps(c.listing_specs, sort_keys=True) if c.listing_specs else None,
                      r["source_id"], r["listing_id"]))
        counts[c.status] += 1
        if (c.status, c.model_id) != (r["status"], r["model_id"]):
            counts["changed"] += 1
    conn.commit()
    conn.close()
    print(f"[reclassify] {len(rows)} listings: {dict(counts)}")
    return dict(counts)


def stats(samples: int = 8) -> None:
    conn = store.connect(config.DB_PATH)
    store.init_db(conn)
    print("status by category:")
    for r in conn.execute("""SELECT category, status, COUNT(*) n FROM listings
                             GROUP BY category, status ORDER BY category, n DESC"""):
        print(f"  {str(r['category']):8} {r['status']:13} {r['n']}")
    print("top reasons (not classified):")
    for r in conn.execute("""SELECT reason, COUNT(*) n FROM listings WHERE status != 'classified'
                             GROUP BY reason ORDER BY n DESC LIMIT 15"""):
        print(f"  {r['n']:6}  {r['reason']}")
    print("samples:")
    for r in conn.execute("""SELECT status, reason, title FROM listings
                             WHERE status IN ('unclassified', 'ambiguous') ORDER BY RANDOM() LIMIT ?""",
                          (samples,)):
        print(f"  {r['status']:12} {str(r['reason'])[:28]:28} {r['title'][:100]}")
    n = conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0]
    o = store.count_observations(config.DB_PATH)
    files = store.month_files(config.DB_PATH)
    sizes = ", ".join(f"{f.stem} {f.stat().st_size / 1e6:.1f}" for f in files)
    print(f"catalog models: {n}; observations: {o}; hw.db {config.DB_PATH.stat().st_size / 1e6:.1f} MB; "
          f"month files (MB): {sizes or 'none'}")
    conn.close()


def test_alert() -> int:
    msg = "✅ hw-prices: teste de notificação (R$ 1.234,56)."
    wa = notify.send_whatsapp(msg)
    nt = notify.send_ntfy(msg, title="hw-prices teste")
    print(f"[test] whatsapp={bool(wa)}{'' if wa else f' ({wa.reason})'} ntfy={nt} "
          f"channels={notify.channels()}")
    return 0 if (wa or nt) else 1


def _slot_done(job: str, slot: str) -> bool:
    conn = store.connect(config.DB_PATH)
    try:
        store.init_db(conn)
        return slots.slot_done(conn, job, slot)
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m src.run")
    ap.add_argument("--init-db", action="store_true")
    ap.add_argument("--scan", choices=JOBS)
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--test-alert", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--reclassify", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--sources", default="")
    ap.add_argument("--categories", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--git-sync", action="store_true")
    ap.add_argument("--slot", default="")
    ap.add_argument("--jitter", type=float, default=0)
    ap.add_argument("--max-minutes", type=float, default=60)
    ap.add_argument("--role", default=None)
    a = ap.parse_args(argv)

    only = [s for s in a.sources.split(",") if s] or None
    cats = [c for c in a.categories.split(",") if c] or None
    role = config.role(a.role)
    slot = a.slot.strip() or None
    if slot:
        slots.parse(slot)          # fail fast on a malformed slot

    if a.init_db:
        conn = store.connect(config.DB_PATH)
        store.init_db(conn)
        conn.close()
        print(f"[init] {config.DB_PATH}")
    if a.test_alert:
        return test_alert()
    if a.probe:
        return probe(only)
    if a.stats:
        stats()
        return 0
    if a.report:
        if a.git_sync:
            gitsync.pull_latest()
        return run_report(a.dry_run, slot, git_sync=a.git_sync and not a.dry_run)
    if a.reclassify:
        reclassify()
    if a.scan:
        if a.git_sync and not a.dry_run:
            gitsync.pull_latest()
        if slot and not a.dry_run and _slot_done(a.scan, slot):
            print(f"[slot] {a.scan} {slot} already ran: skipped")
            return 0
        if a.jitter > 0:           # after the check: a run that only skips doesn't wait
            pause = random.uniform(0, a.jitter)
            print(f"[jitter] sleeping {pause:.0f}s")
            time.sleep(pause)
        res = scan(a.scan, role, only, cats, a.dry_run, a.max_minutes,
                   slot=None if a.dry_run else slot)
        if a.git_sync and not a.dry_run:
            gitsync.sync_db()
        bad = [k for k, v in res.items() if not k.startswith("_") and v["status"] != "ok"]
        if bad and len(bad) == len([k for k in res if not k.startswith("_")]):
            return 2        # every source failed: make the run red
    elif a.reclassify and a.git_sync and not a.dry_run:
        gitsync.sync_db()
    return 0


if __name__ == "__main__":
    sys.exit(main())
