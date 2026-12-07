# hw-prices — Brazilian hardware market watch

Watches the Brazilian market for computing hardware (GPUs, CPUs, motherboards,
RAM, storage, PSUs, UPSes and complete machines, new and used). It scans whole
categories on several sites, classifies every listing into a catalog of models
with their key specs, and keeps the price history in SQLite inside this repo.
A weekly report goes out on WhatsApp, good deals are pinged on ntfy, and a
dashboard follows (stage B).

It only observes: it never buys, logs in or adds anything to a cart. It solves
no captcha and works round no bot wall. A site that blocks stays disabled, with
a note saying how it failed.

Built from the template of [s25-prices](https://github.com/joao-victor-e-b/s25-prices):
one module per source plus `registry.yaml`, change-only SQLite snapshots,
`gitsync.py` (commit, `pull --rebase`, row-merge of conflicting DB snapshots),
CallMeBot + ntfy with WhatsApp-sized batches, and offline tests on saved pages.

## Status (stage A, 2026-12)

| source | tier | runs on | state |
|---|---|---|---|
| **Kabum** | 1 | cloud | ✅ 8 category feeds (~11,000 listings), `__NEXT_DATA__` JSON, 100 per page |
| **Enjoei** (used) | 2, promoted | cloud | ✅ public GraphQL search; cursor paging (3 pages per query in broad scans) |
| Mercado Livre | 1 | – | ⛔ HTML → account-verification wall (home and Actions); public API 403 without an OAuth token |
| OLX | 1 | – | ⛔ 403 captcha (home and Actions) |
| Pichau, Terabyte | 1 | – | ⛔ 403 Cloudflare challenge (home and Actions) |
| Amazon.com.br | 1 | pc? | search loads from home, 503 from Actions; module in stage B |

`python -m src.run --probe` (or the scan workflow's `probe` job) requests each
registry source once, including the disabled ones, and reports what it got.

## How it works

```
sources (src/sources/*.py) ─► RawListing ─► classify.py ─► store.py (data/)
                                                   │              │
                                                   ▼              ▼
                                      deals.py (ntfy pings)   report.py (weekly WhatsApp)
```

### Catalog and classifier (`src/classify.py`, `catalog/*.yaml`)

The classifier is a pure function of the title, plus the site's category path
and spec text. Its statuses:

- **classified**: a catalog model with specs:
  - GPUs: one model per memory size, so "RTX 5060 Ti 8GB" and "16GB" are
    different models; with bus width (`catalog/gpu.yaml`, ~150 chips);
  - CPUs: cores, threads and socket (`catalog/cpu.yaml`; the socket comes
    from rules);
  - RAM: type, kit, module size, speed, ECC/RDIMM ("DDR5 2x32GB 6000");
  - storage: NVMe generation, SATA SSD or HDD, and capacity;
  - PSUs: watts, 80 Plus rating, ATX 3.x;
  - UPSes: VA and waveform (pure or approximated sine);
  - motherboards: socket, chipset, form factor, plus memory slots when stated;
  - complete machines: class (prebuilt, workstation, mini PC, Mac, AI
    desktop), plus the CPU, GPU, RAM and storage parsed from the title.
- **ambiguous**: the model is known but a spec that tells variants apart is
  missing, e.g. a 5060 Ti with no GB stated.
- **unclassified**: no model was found; the reason is kept so the rules can
  be tuned.
- **flagged**: the listing only *mentions* a model (backplates, water blocks,
  cables, empty boxes, "defeito", "para peças", bundles). The model it
  mentions is kept.
- **out_of_scope**: notebook RAM, PSUs under 650 W, notebooks, external
  drives, NAS units.

After changing the rules, run `python -m src.run --reclassify` to redo every
stored listing, and `python -m src.run --stats` for counts and unclassified
samples. On the first real scans (Dec 2026), 97.7 % of Kabum's in-scope
listings are classified, and 77.8 % of Enjoei's (free-text titles).

### Store (`data/`)

| file / table | what |
|---|---|
| `hw.db` → `catalog` | one row per model; specs as JSON |
| `hw.db` → `listings` | one row per listing ever seen: the title as seen, status, model or reason, condition, seller, city/UF, first and last seen |
| `hw.db` → `latest_obs` | each listing's latest observation (what the next one is compared with) |
| `hw.db` → `run_log` | per source per run: ok / blocked / error, counts, requests, seconds |
| `hw.db` → `alerts_sent` | deal pings sent (dedup) |
| `obs/YYYY-MM.db` → `observations` | cash/Pix price, card price and installments, shipping, stock (UTC); written on change plus one keepalive a day; one file per month |

The price history is split into month files because every run commits the
DB: in one file, each commit's git delta grew with the history and the file
would have passed GitHub's 100 MB limit in about seven weeks. A month file is
an append-only table with no index, so a run only appends to it, and it
never changes once its month is over. Measurements and projection:
[`docs/STORAGE.md`](docs/STORAGE.md). Code reads `observations` as one table
(a TEMP view over the newest three month files).

### Focus list (`config/watchlist.yaml`)

The models and configurations to follow closely, editable without code changes.
Each entry has `id`, `category`, `name`, `match` (models, or spec rules such
as `specs` / `min` / `max`), `condition` (new | used | any),
`alert_below` and `queries` (the search terms the focus scans use).

### Deal rule (`config/rules.yaml`, every threshold in one place)

- A listing at or under the item's `alert_below` (when set) is pinged.
- Once a focus item and condition has 14 days of history and 10 listings, a
  listing is pinged when it is ≥ 15 % under the 30-day median (each listing
  counted once, at its lowest price) *and* under every price seen in those
  30 days.
- A price under 40 % of the median is marked suspect: it appears in the
  weekly report and is never pinged.
- Each listing is pinged once; it is pinged again only after a further 5 % drop.

Prices compared are the cash/Pix price; shipping is shown, never added.

### Cadence (`.github/workflows/scan.yml`)

| job | cron (UTC) | what |
|---|---|---|
| `focus-used` | every 3 h at :17 | watchlist queries on used-goods sources |
| `focus-new` | 01:47, 07:47, 13:47, 19:47 | watchlist queries on retailers |
| `broad` | 05:23, 17:23 | every category of every enabled cloud source |
| report | Mondays 12:00 (09:00 BRT) | `report.yml` |

Scheduled runs sleep a random 0–10 min first. Manual runs (Actions → scan →
Run workflow) can do `broad`, `focus-used`, `focus-new`, `dry-broad`, `probe`
or `test-alert`. Report → Run workflow prints the report (dry by default).

## Local use

```bash
pip install -r requirements.txt
cp .env.example .env             # fill in; .env is gitignored
pytest
HW_DB_PATH=/tmp/scratch.db python -m src.run --scan broad --sources kabum --categories gpu --dry-run
HW_DB_PATH=/tmp/scratch.db python -m src.run --stats
python -m src.run --report --dry-run
```

Point `HW_DB_PATH` at a scratch file for experiments (its month files go in
an `obs/` folder next to it): `data/` belongs to the scheduled jobs.

## Secrets

Secrets live only in the gitignored `.env` locally and in the GitHub Actions
repository secrets in the cloud. Never commit them: the repo is public.

| var | meaning |
|---|---|
| `CALLMEBOT_PHONE`, `CALLMEBOT_APIKEY` | WhatsApp via CallMeBot (same as S25) |
| `NTFY_TOPIC` | this project's long random ntfy.sh topic (subscribe in the ntfy app) |

## Layout

```
config/registry.yaml   sources (where they run, categories, notes on failures)
config/watchlist.yaml  focus list
config/rules.yaml      deal thresholds, keepalive, report size
catalog/gpu.yaml       GPU chips: memory sizes, bus width
catalog/cpu.yaml       CPU cores/threads
src/sources/           one module per source (kabum, enjoei)
src/classify.py        title -> model
src/store.py           SQLite schema, month files, change-only snapshots, DB merge
src/deals.py           deal rule;  src/notify.py  WhatsApp + ntfy
src/report.py          weekly report;  src/gitsync.py  DB commit/push (from S25)
src/run.py             CLI / orchestrator
tests/                 offline tests on saved pages (tests/fixtures)
```
