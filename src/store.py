"""SQLite store (data/hw.db, committed to the repo).

Tables:
- ``catalog``: one row per normalised model with its specs (JSON);
- ``listings``: one row per listing ever seen (source + listing id): the
  title as seen, its classification (status, model or reason), condition,
  seller, city/state, first and last seen;
- ``observations``: price and stock of a listing at a time (UTC). Stored on
  change, plus one keepalive a day (rules.yaml cadence.keepalive_hours), so
  an unchanged listing costs one row a day;
- ``run_log``: one row per source per job run (ok | blocked | error, counts);
- ``alerts_sent``: the deal pings sent (dedup state).

From S25: change-only snapshots, columns added in place for old DBs
(``_ADDED_COLUMNS``) and ``merge_db_rows``, which gitsync uses when two
writers' DB snapshots conflict.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import Classification, RawListing

_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog (
  model_id    TEXT PRIMARY KEY,
  category    TEXT NOT NULL,
  name        TEXT NOT NULL,
  specs       TEXT NOT NULL,          -- JSON
  first_seen  TIMESTAMP NOT NULL,
  last_seen   TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS listings (
  source_id        TEXT NOT NULL,
  listing_id       TEXT NOT NULL,
  url              TEXT,
  title            TEXT NOT NULL,      -- as seen (latest)
  category         TEXT,
  status           TEXT NOT NULL,      -- classified|ambiguous|unclassified|flagged|out_of_scope
  model_id         TEXT,
  reason           TEXT,               -- why not classified / why flagged
  specs            TEXT,               -- JSON: what this listing states (machines: cpu, gpu, ram...)
  condition        TEXT,               -- new | used | refurbished
  seller           TEXT,
  city             TEXT,
  state            TEXT,
  source_category  TEXT,
  first_seen       TIMESTAMP NOT NULL,
  last_seen        TIMESTAMP NOT NULL,
  PRIMARY KEY (source_id, listing_id)
);
CREATE INDEX IF NOT EXISTS idx_listings_model ON listings(model_id);
CREATE INDEX IF NOT EXISTS idx_listings_cat ON listings(category, status);

CREATE TABLE IF NOT EXISTS observations (
  ts                 TIMESTAMP NOT NULL,
  source_id          TEXT NOT NULL,
  listing_id         TEXT NOT NULL,
  price_cash         NUMERIC,          -- Pix / à vista / the only price shown
  price_card         NUMERIC,
  installments_n     INTEGER,
  installment_value  NUMERIC,
  shipping           NUMERIC,          -- NULL = not shown, 0 = free
  in_stock           INTEGER,
  PRIMARY KEY (source_id, listing_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_obs_ts ON observations(ts);

CREATE TABLE IF NOT EXISTS run_log (
  ts            TIMESTAMP NOT NULL,
  job           TEXT NOT NULL,         -- broad | focus-used | focus-new | probe
  source_id     TEXT NOT NULL,
  host          TEXT,                  -- cloud | pc
  status        TEXT NOT NULL,         -- ok | blocked | error
  found         INTEGER,               -- listings returned (hardware only)
  stored        INTEGER,               -- observation rows written
  classified    INTEGER,
  ambiguous     INTEGER,
  unclassified  INTEGER,
  flagged       INTEGER,
  out_of_scope  INTEGER,
  requests      INTEGER,
  seconds       NUMERIC,
  detail        TEXT,
  PRIMARY KEY (ts, job, source_id)
);

CREATE TABLE IF NOT EXISTS alerts_sent (
  ts          TIMESTAMP NOT NULL,
  watch_id    TEXT NOT NULL,
  source_id   TEXT NOT NULL,
  listing_id  TEXT NOT NULL,
  rule        TEXT NOT NULL,           -- alert_below | median
  price       NUMERIC NOT NULL,
  PRIMARY KEY (watch_id, source_id, listing_id, ts)
);
"""

_ADDED_COLUMNS: dict[str, dict[str, str]] = {}

_OBS_FIELDS = ("price_cash", "price_card", "installments_n", "installment_value",
               "shipping", "in_stock")


def now_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).isoformat(timespec="seconds")


def parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def connect(db_path: Path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    for table, cols in _ADDED_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.commit()


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) < 0.005
    return a == b


# ------------------------------------------------------------------ writes

def upsert_catalog(conn: sqlite3.Connection, c: Classification, ts: str) -> bool:
    """Insert or refresh the model behind ``c``; True when it is new."""
    if not c.model_id or c.status not in ("classified", "out_of_scope"):
        return False
    new = conn.execute("SELECT 1 FROM catalog WHERE model_id = ?", (c.model_id,)).fetchone() is None
    conn.execute(
        """INSERT INTO catalog (model_id, category, name, specs, first_seen, last_seen)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(model_id) DO UPDATE SET name = excluded.name, specs = excluded.specs,
             category = excluded.category, last_seen = excluded.last_seen""",
        (c.model_id, c.category, c.model_name or c.model_id,
         json.dumps(c.model_specs, sort_keys=True), ts, ts))
    return new


def upsert_listing(conn: sqlite3.Connection, raw: RawListing, c: Classification, ts: str) -> None:
    conn.execute(
        """INSERT INTO listings (source_id, listing_id, url, title, category, status, model_id,
             reason, specs, condition, seller, city, state, source_category, first_seen, last_seen)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(source_id, listing_id) DO UPDATE SET
             url = excluded.url, title = excluded.title, category = excluded.category,
             status = excluded.status, model_id = excluded.model_id, reason = excluded.reason,
             specs = excluded.specs, condition = excluded.condition, seller = excluded.seller,
             city = COALESCE(excluded.city, listings.city),
             state = COALESCE(excluded.state, listings.state),
             source_category = excluded.source_category, last_seen = excluded.last_seen""",
        (raw.source_id, raw.listing_id, raw.url, raw.title, c.category, c.status, c.model_id,
         c.reason, json.dumps(c.listing_specs, sort_keys=True) if c.listing_specs else None,
         raw.condition, raw.seller, raw.city, raw.state, raw.source_category, ts, ts))


def last_observation(conn: sqlite3.Connection, source_id: str, listing_id: str):
    return conn.execute(
        "SELECT * FROM observations WHERE source_id = ? AND listing_id = ? ORDER BY ts DESC LIMIT 1",
        (source_id, listing_id)).fetchone()


def insert_observation(conn: sqlite3.Connection, raw: RawListing, ts: str,
                       keepalive_hours: float = 24) -> bool:
    """Store the listing's price/stock unless the latest row says the same and
    is younger than ``keepalive_hours``. True when a row was written."""
    row = {"price_cash": raw.price_cash, "price_card": raw.price_card,
           "installments_n": raw.installments_n, "installment_value": raw.installment_value,
           "shipping": raw.shipping, "in_stock": int(bool(raw.in_stock))}
    prev = last_observation(conn, raw.source_id, raw.listing_id)
    if prev is not None:
        if prev["ts"] >= ts:
            return False      # already stored in this run (seen twice)
        same = all(_same(prev[f], row[f]) for f in _OBS_FIELDS)
        fresh = parse_ts(ts) - parse_ts(prev["ts"]) < timedelta(hours=keepalive_hours)
        if same and fresh:
            return False
    conn.execute(
        f"INSERT OR IGNORE INTO observations (ts, source_id, listing_id, {', '.join(_OBS_FIELDS)}) "
        f"VALUES (?, ?, ?, {', '.join('?' * len(_OBS_FIELDS))})",
        (ts, raw.source_id, raw.listing_id, *(row[f] for f in _OBS_FIELDS)))
    return True


def insert_run_log(conn: sqlite3.Connection, **row) -> None:
    cols = ("ts", "job", "source_id", "host", "status", "found", "stored", "classified",
            "ambiguous", "unclassified", "flagged", "out_of_scope", "requests", "seconds", "detail")
    conn.execute(f"INSERT OR REPLACE INTO run_log ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                 tuple(row.get(c) for c in cols))


def record_alert(conn: sqlite3.Connection, ts: str, watch_id: str, source_id: str,
                 listing_id: str, rule: str, price: float) -> None:
    conn.execute("INSERT OR IGNORE INTO alerts_sent VALUES (?, ?, ?, ?, ?, ?)",
                 (ts, watch_id, source_id, listing_id, rule, price))


def last_alert_price(conn: sqlite3.Connection, watch_id: str, source_id: str,
                     listing_id: str) -> float | None:
    r = conn.execute("""SELECT price FROM alerts_sent WHERE watch_id = ? AND source_id = ?
                        AND listing_id = ? ORDER BY ts DESC LIMIT 1""",
                     (watch_id, source_id, listing_id)).fetchone()
    return float(r["price"]) if r else None


# ------------------------------------------------------------------ merge

_APPEND_ONLY = {"observations": ("source_id", "listing_id", "ts"),
                "run_log": ("ts", "job", "source_id"),
                "alerts_sent": ("watch_id", "source_id", "listing_id", "ts")}


def merge_db_rows(src_path: Path, dst_path: Path) -> dict[str, int]:
    """Merge ``src``'s rows into ``dst`` (gitsync's DB-conflict path):
    append-only tables are unioned on their primary key; listings and catalog
    rows take the newer ``last_seen`` and the older ``first_seen``. Returns
    rows added/updated per table."""
    dst = sqlite3.connect(dst_path)
    try:
        init_db_conn = dst
        init_db_conn.row_factory = sqlite3.Row
        init_db(init_db_conn)
        dst.execute("ATTACH DATABASE ? AS src", (str(src_path),))
        counts: dict[str, int] = {}
        for table in _APPEND_ONLY:
            before = dst.total_changes
            dst.execute(f"INSERT OR IGNORE INTO main.{table} SELECT * FROM src.{table}")
            counts[table] = dst.total_changes - before
        for table, key in (("listings", ("source_id", "listing_id")), ("catalog", ("model_id",))):
            cols = [r[1] for r in dst.execute(f"PRAGMA main.table_info({table})")]
            on = " AND ".join(f"m.{k} = s.{k}" for k in key)
            before = dst.total_changes
            dst.execute(f"""UPDATE main.{table} AS m SET first_seen = s.first_seen
                            FROM src.{table} AS s WHERE {on} AND s.first_seen < m.first_seen""")
            sets = ", ".join(f"{c} = s.{c}" for c in cols if c not in key and c != "first_seen")
            dst.execute(f"""UPDATE main.{table} AS m SET {sets}
                            FROM src.{table} AS s WHERE {on} AND s.last_seen > m.last_seen""")
            dst.execute(f"INSERT OR IGNORE INTO main.{table} SELECT * FROM src.{table}")
            counts[table] = dst.total_changes - before
        dst.commit()
        dst.execute("DETACH DATABASE src")
        return counts
    finally:
        dst.close()
