# Storage: why the price history is in month files

Every writing run commits the DB to this repo, so what matters is how much
each commit adds to the repo after git's compression (`git pack-objects
--window=250 --depth=50`, as `git gc --aggressive` packs it), and whether that
grows over time. Measured 2026-12-07; the scripts are described at the end.

## Single file (stage A's first layout)

`data/hw.db` with an `observations` table keyed (source, listing, ts), plus
an index on ts. Every daily keepalive adds one row per listing to every part
of that key's index, so each commit rewrites pages all through a file that
keeps growing.

| measured on | commit | adds to the pack |
|---|---|---|
| real, first broad run (13,197 listings, 9.1 MiB DB) | first snapshot | 1.94 MiB |
| Kabum data, day 2 | keepalive broad | 528 KiB |
| Kabum data, day 2 | ordinary broad | 93 KiB |
| Kabum data, day 2 | focus run | 6 KiB |
| Kabum data, **day 60** | keepalive broad | **1,390 KiB** (and rising) |

By day 60 the file is 125 MiB. GitHub refuses files over 100 MB, which this
one would reach in about seven weeks. The growth per commit also keeps
rising, so the yearly growth would pass 1 GB.

## Month files (current layout)

- `data/hw.db`: catalog, listings, `latest_obs` (each listing's newest
  observation), run_log, report_log, alerts_sent. Its size follows the number of
  listings, not the length of the history.
- `data/obs/YYYY-MM.db`: `observations` for one UTC month. An append-only
  table with no primary key and no index, so a run only appends pages.
  A month file never changes after its month ends.

| measured on | commit | adds to the pack |
|---|---|---|
| Kabum data, day 2 | keepalive broad | 539 KiB |
| Kabum data, day 60 | keepalive broad | 560 KiB (flat) |
| real Kabum + Enjoei data, day 2 | keepalive broad | 811 KiB (first rewrite of the new `latest_obs`) |
| real Kabum + Enjoei data, day 31 | keepalive broad | 506 KiB |
| real Kabum + Enjoei data, day 31 | ordinary broad | 97 KiB |
| real Kabum + Enjoei data, day 31 | focus run | 4.6 KiB |
| **real runs on Actions, 2026-12-07** | ordinary broad (189 changed rows stored) | **128 KiB** |
| real runs on Actions | focus-used (139 new Enjoei listings) | **29 KiB** |
| real runs on Actions | focus-new (233 new Kabum listings) | **67 KiB** |

At day 31, a keepalive rewrites 1,798 of hw.db's 2,092 pages (`last_seen` and
`latest_obs` of every listing), plus 261 new pages appended to the month
file. The hw.db part is the bulk of the commit, and it depends on the number
of listings, not on the length of the history.

### Projection (stage A sources: Kabum + Enjoei)

The cadence is 2 broad scans a day, one of which carries the keepalive, plus
8 `focus-used` and 4 `focus-new` runs:

| | per run | runs/day | KiB/day |
|---|---|---|---|
| keepalive broad | 506–811 | 1 | 506–811 |
| ordinary broad | 97–128 | 1 | 97–128 |
| focus-used | 5–29 | 8 | 40–232 |
| focus-new | 5–67 | 4 | 20–268 |
| **total** | | | **663–1,439 KiB/day ≈ 0.24–0.51 GB/year** |

In each range, the low end is the simulated steady state. The high end is the
first-day figure, which includes the first full rewrite of `latest_obs` and
focus runs still discovering listings that the broad feeds had missed. Both
ends stay under 1 GB a year. The single file would have passed that, and
also GitHub's 100 MB file limit by about day 48.

A full month file at today's volume is about 34 MB, under GitHub's 50 MB
warning. More sources (stages B–D) raise both figures roughly in line with
the number of listings. If a month file is projected to pass about 50 MB,
the next step is half-month files: only the file-name rule in
`store.month_schema` changes.

## Scripts

These scratch scripts were not committed:
- `growth.py` packs the objects reachable from each commit and prints the
  differences.
- `sim_runs.py` simulates keepalive, ordinary and focus runs, and N days of
  history, on a clone using `src/store.py` itself. It moves 3 % of the
  prices per run.
