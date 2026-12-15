# hw-prices — plan (for approval)

Brazilian hardware market watch: category scans → catalog → SQLite history → weekly WhatsApp report, ntfy deals,
GitHub Pages dashboard. Observe only: no buying, logins, carts, captcha solving or bot-wall evasion.

## 1. What I take from S25 (and what I leave)

| Take (adapted) | Leave |
|---|---|
| `src/sources/` one module per source + `registry.yaml` (adds `runs_on: cloud\|pc`, `categories`, `enabled` + failure note) | coupons, coupon checks, cashback, CDI/PV |
| `base.Source` + `http_session`, and Amazon's `Pacer` generalised to one pacer per host (1 request at a time, 4–8 s ± jitter) | 12x card totals, buy-box/AOD/offer-line logic |
| `config.load_env`, `store` patterns (change-only snapshots, `_ADDED_COLUMNS` migrations, `merge_db_rows`) | the alert ladder and 🔍 hidden offers |
| `gitsync.py` almost as is (commit → `pull --rebase` → row-merge on binary DB conflict → push) | the 5h45 loop and cloud standby |
| `notify.py` core: `money()` (the CallMeBot `$`-digit fix), `_pack` 500-char batches, per-batch delivery | Playwright |
| heartbeat → weekly report; workflow skeletons; `conftest` isolation (no real secrets, tmp DB); fixture tests | |
| PC watcher + Task Scheduler scripts, **only if** a source works from home but not from Actions | |

Short scheduled jobs replace the loop. All jobs that write share one concurrency group, so pushes never race (gitsync still merges if the laptop pushes too).

## 2. Store, catalog, classifier

- **`catalog/*.yaml`** (one file per category): model id, display name, match patterns, specs (GPU memory and bus width; CPU cores, threads and socket; RAM capacity, type, speed, kit and ECC; storage capacity and interface; PSU watts and rating; UPS VA and waveform; Mac chip, memory and SSD). Loaded into a `catalog` table.
- **Classifier** (rule-based, pure function, heavily unit-tested): normalise the title, then:
  1. flag rules (backplate, water block, bracket, cabo, caixa vazia, defeito, para peças …) → `flagged`, with the reason;
  2. the longest specific match wins, so variants stay apart (5060 Ti 8 vs 16 GB; 9950X / X3D / X3D2). If a needed spec is missing (no GB) → `ambiguous`;
  3. complete machines: parse CPU, GPU, RAM and storage from the title and the spec table into machine columns, plus a machine class (prebuilt, workstation, mini PC, Mac, AI desktop);
  4. otherwise `unclassified`, with the reason (no match / ambiguous / no spec). The raw title is always kept.
  Reclassification can be re-run over the stored titles after the rules are tuned.
- **Tables:** `listings` (source, listing id, URL, title, model or reason, status, condition, seller, city/UF, first/last seen); `observations` (ts UTC, cash/Pix price, card price, installments, shipping, in stock — stored on change plus one keepalive a day); `run_log` (per source and run: ok / blocked / error, found / classified / flagged, host); `alerts_sent`; `daily_agg`; later `ref_prices` (import and rental, with the USD/BRL rate and the tax rule cited).
- **Size risk:** git keeps every committed copy of a binary DB. Plan: `data/hw.db` (catalog, listings, alerts, run_log, daily aggregates) plus monthly `data/obs/YYYY-MM.db` shards that freeze when the month ends. I'll measure `.git` growth in stage A. If it passes about 50 MB a week, I'll roll raw observations older than 30 days into `daily_agg` and commit less often.
- **`watchlist.yaml`:** your initial list as written in the brief, with `id`, `category`, `name`, `match` (catalog models or rules, e.g. "workstation ≥16 cores ≥64 GB"), `condition`, empty `alert_below`, `notes`.

## 3. Sources, in order (quick check from the home IP, 2026-12-07, one plain GET each)

| Source | Result | Plan |
|---|---|---|
| **Kabum** | 200; `__NEXT_DATA__` + JSON-LD | **Stage A**, the new retailer |
| Amazon.com.br search | 200 with prices | B (S25 found `/dp/` loads from CI; search from CI is untested) |
| Pichau, Terabyte | 403 Cloudflare challenge | B: test from Actions; if still challenged → disabled, with a note |
| Mercado Livre (HTML) | redirect to the account-verification wall | B/A: try its public API without auth; if that needs a token → disabled |
| OLX | 403 captcha | B: test from Actions; likely disabled |

**Used marketplace for stage A:** both Tier 1 used sites failed from home. Stage A will try them in this order and take the first that works without auth: ML public API → OLX from Actions → Enjoei → a public forum classifieds board (Tier 2, promoted). Then the rest of Tier 1 (B), Tier 2 (C), Tier 3 (D) as the brief lists them. Every source gets saved fixtures and offline tests. Each is tested from Actions and from home, and `runs_on` is set from the result.

## 4. Cadence (GitHub Actions cron, with 0–15 min random jitter at start)

Focus queries (targeted searches per watchlist item): used every 3 h, new every 6 h · broad category scans 2×/day · references daily · dashboard rebuild daily · weekly report Monday 12:00 UTC (09:00 BRT).

Update 2026-12-15: GitHub's cron proved best-effort (30 of ~108 scheduled scans in the first week, hours late), so jayserver now starts each slot with `workflow_dispatch` and the crons stay as a fallback; `src/slots.py` runs each slot once. See README → Cadence.

## 5. Deal rule (all thresholds in `rules.yaml`)

Price compared = the cash/Pix price (shipping shown beside it, not added). Per focus item and condition:
- `alert_below` set and price ≤ it → notify;
- history ≥ **14 days** and ≥ **10 distinct listings** in 30 days → notify when price ≤ **0.85 ×** the 30-day median (median over listings, each counted once at its lowest price) **and** < the 30-day minimum;
- price < **0.40 ×** median → **suspect**: listed in the report, never notified;
- one notification per listing; another only after a further **5 %** drop.

ntfy text: title, price, condition, seller or city, link.

## 6. Stages and estimates

| Stage | Contents | Hours | Tokens |
|---|---|---|---|
| **A** | repo, store, catalog + classifier (all categories), Kabum, one used source, deal rule + ntfy, weekly report, Actions | 6–9 | 3–5 M |
| **B** | rest of Tier 1 (likely several end up blocked and noted); dashboard on Pages | 4–6 | 2–3 M |
| **C** | Tier 2 (≈13 sites, makers' stores) | 6–10 | 3–5 M |
| **D** | Tier 3: price-history backfill, Pelando/Promobit, import refs (USD/BRL + cited tax rules), rental refs | 5–8 | 3–4 M |

Tokens are mostly cached context (input + output, summed). I report the actual numbers after each stage.

## 7. What I need from you

1. **Go** for stage A.
2. OK to read `CALLMEBOT_PHONE` / `CALLMEBOT_APIKEY` from `C:\Users\joaov\s25-prices\.env` and set them as this repo's Actions secrets (via `gh secret set`, never printed or committed).
3. Later (stage B): switch on GitHub Pages once (Settings → Pages → GitHub Actions).
