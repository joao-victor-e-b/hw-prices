"""SQLite store, committed to the repo, in two parts.

``data/hw.db``, the current state:
- ``catalog``: one row per normalised model with its specs (JSON);
- ``listings``: one row per listing ever seen (source + listing id): the
  title as seen, its classification (status, model or reason), condition,
  seller, city/state, first and last seen;
- ``latest_obs``: each listing's latest observation (what a new one is
  compared with);
- ``run_log``: one row per source per job run (ok | blocked | error, counts,
  and the cron slot the run served: src/slots.py);
- ``report_log``: one row per weekly report sent (or found missing);
- ``alerts_sent``: the deal pings sent (dedup state).

``data/obs/YYYY-MM.db``, the price history, one file per UTC month:
- ``observations``: price and stock of a listing at a time (UTC). Stored on
  change, plus one keepalive a day (rules.yaml cadence.keepalive_hours).

Why split (measured 2026-12-07, docs/STORAGE.md): every run commits the DB
to git. With the history inside one file whose primary-key index every
daily keepalive touches, each commit's git delta grew with the history and
the file would pass GitHub's 100 MB limit in about seven weeks. A month file
is an append-only table with no index, so a run only appends pages, and it
never changes again once its month is over.

``connect`` attaches the newest few month files and puts a TEMP VIEW named
``observations`` over them (UNION ALL), so readers query ``observations``
as one table; ``insert_observation`` writes to the month of its timestamp.

From S25: change-only snapshots, columns added in place for old DBs
(``_ADDED_COLUMNS``) and ``merge_db_rows``, which gitsync uses when two
writers' snapshots conflict.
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

CREATE TABLE IF NOT EXISTS latest_obs (
  source_id          TEXT NOT NULL,
  listing_id         TEXT NOT NULL,
  ts                 TIMESTAMP NOT NULL,
  price_cash         NUMERIC,
  price_card         NUMERIC,
  installments_n     INTEGER,
  installment_value  NUMERIC,
  shipping           NUMERIC,
  in_stock           INTEGER,
  PRIMARY KEY (source_id, listing_id)
);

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

CREATE TABLE IF NOT EXISTS report_log (
  ts         TIMESTAMP NOT NULL,       -- when it was sent (or found missing)
  slot       TEXT,                     -- the Monday 12:00 UTC slot it served
  status     TEXT NOT NULL,            -- sent (WhatsApp) | fallback (ntfy) | failed | missing
  messages   INTEGER,
  whatsapp   INTEGER,                  -- messages WhatsApp took
  ntfy       INTEGER,                  -- messages sent to ntfy instead
  late_min   INTEGER,                  -- minutes after the slot
  detail     TEXT,
  PRIMARY KEY (ts, status)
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

_ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "run_log": {"slot": "TEXT"},       # 2026-12-15: the cron slot a run served
}

_OBS_FIELDS = ("price_cash", "price_card", "installments_n", "installment_value",
               "shipping", "in_stock")


def now_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).isoformat(timespec="seconds")


def parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


# ------------------------------------------------------------------ month files

OBS_DIR = "obs"            # next to hw.db
RECENT_MONTHS = 3          # attached by connect(): covers the 30-day windows
_MAX_ATTACHED = 9          # SQLite's default limit is 10

_OBS_COLS = ("ts", "source_id", "listing_id") + _OBS_FIELDS
_OBS_TABLE = """CREATE TABLE IF NOT EXISTS {schema}.observations (
  ts                 TIMESTAMP NOT NULL,
  source_id          TEXT NOT NULL,
  listing_id         TEXT NOT NULL,
  price_cash         NUMERIC,          -- Pix / à vista / the only price shown
  price_card         NUMERIC,
  installments_n     INTEGER,
  installment_value  NUMERIC,
  shipping           NUMERIC,          -- NULL = not shown, 0 = free
  in_stock           INTEGER
)"""   # no primary key, no index: appends only touch the file's last pages


class Conn(sqlite3.Connection):
    """A connection that knows its month files (``obs_dir``) and which ones
    are attached (month -> schema name)."""
    obs_dir: Path
    months: dict[str, str]


def obs_dir(db_path: Path) -> Path:
    return Path(db_path).parent / OBS_DIR


def month_files(db_path: Path) -> list[Path]:
    """The month files of the DB at ``db_path``, oldest first."""
    d = obs_dir(db_path)
    return sorted(d.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9].db")) if d.is_dir() else []


def connect(db_path: Path, recent_months: int = RECENT_MONTHS) -> Conn:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, factory=Conn)
    conn.row_factory = sqlite3.Row
    conn.obs_dir = obs_dir(db_path)
    conn.months = {}
    for f in month_files(db_path)[-recent_months:] if recent_months else []:
        _attach(conn, f.stem)
    _refresh_view(conn)
    return conn


def _schema(month: str) -> str:
    return "o" + month.replace("-", "_")


def _attach(conn: Conn, month: str) -> str:
    schema = _schema(month)
    conn.obs_dir.mkdir(parents=True, exist_ok=True)
    conn.execute(f"ATTACH DATABASE ? AS {schema}", (str(conn.obs_dir / f"{month}.db"),))
    conn.execute(_OBS_TABLE.format(schema=schema))
    conn.months[month] = schema
    return schema


def _refresh_view(conn: Conn) -> None:
    conn.execute("DROP VIEW IF EXISTS temp.observations")
    if conn.months:
        body = " UNION ALL ".join(f"SELECT * FROM {conn.months[m]}.observations"
                                  for m in sorted(conn.months))
    else:
        body = "SELECT " + ", ".join("NULL" for _ in _OBS_COLS) + " WHERE 0"
    conn.execute(f"CREATE TEMP VIEW observations ({', '.join(_OBS_COLS)}) AS {body}")


def month_schema(conn: Conn, month: str) -> str:
    """The schema of ``month``'s file, attached (and created) on demand.
    ATTACH can't run inside a transaction, so pending writes are committed
    first; the oldest attached month makes room past SQLite's limit."""
    if month in conn.months:
        return conn.months[month]
    if conn.in_transaction:
        conn.commit()
    while len(conn.months) >= _MAX_ATTACHED:
        oldest = min(conn.months)
        conn.execute(f"DETACH DATABASE {conn.months.pop(oldest)}")
    schema = _attach(conn, month)
    _refresh_view(conn)
    return schema


def count_observations(db_path: Path) -> int:
    n = 0
    for f in month_files(db_path):
        c = sqlite3.connect(f)
        try:
            n += c.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
        finally:
            c.close()
    return n


def init_db(conn: Conn) -> None:
    conn.executescript(_SCHEMA)
    for table, cols in _ADDED_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.commit()
    if conn.execute("SELECT 1 FROM main.sqlite_master WHERE type = 'table' "
                    "AND name = 'observations'").fetchone():
        _split_observations(conn)


def _split_observations(conn: Conn) -> None:
    """One-off move from the single-file layout (stage A's first runs): the
    rows of ``main.observations`` go to their month files, each listing's
    newest row to ``latest_obs``; then the table is dropped and the file
    vacuumed."""
    cols = ", ".join(_OBS_COLS)
    months = [r[0] for r in conn.execute(
        "SELECT DISTINCT substr(ts, 1, 7) FROM main.observations ORDER BY 1")]
    for m in months:
        schema = month_schema(conn, m)
        conn.execute(f"""INSERT INTO {schema}.observations ({cols})
                         SELECT {cols} FROM main.observations WHERE substr(ts, 1, 7) = ?
                         ORDER BY ts, source_id, listing_id""", (m,))
    conn.execute(f"""INSERT OR REPLACE INTO latest_obs (source_id, listing_id, ts, {', '.join(_OBS_FIELDS)})
                     SELECT o.source_id, o.listing_id, o.ts, {', '.join('o.' + f for f in _OBS_FIELDS)}
                     FROM main.observations o JOIN (
                       SELECT source_id, listing_id, MAX(ts) AS m FROM main.observations
                       GROUP BY source_id, listing_id) l
                     ON o.source_id = l.source_id AND o.listing_id = l.listing_id AND o.ts = l.m""")
    conn.execute("DROP TABLE main.observations")
    conn.commit()
    conn.execute("VACUUM main")
    print(f"[store] moved observations to {len(months)} month file(s): {', '.join(months)}")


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
    return conn.execute("SELECT * FROM latest_obs WHERE source_id = ? AND listing_id = ?",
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
    vals = (ts, raw.source_id, raw.listing_id, *(row[f] for f in _OBS_FIELDS))
    schema = month_schema(conn, ts[:7])
    conn.execute(f"INSERT INTO {schema}.observations ({', '.join(_OBS_COLS)}) "
                 f"VALUES ({', '.join('?' * len(_OBS_COLS))})", vals)
    conn.execute(f"INSERT OR REPLACE INTO latest_obs (ts, source_id, listing_id, {', '.join(_OBS_FIELDS)}) "
                 f"VALUES ({', '.join('?' * len(_OBS_COLS))})", vals)
    return True


def insert_run_log(conn: sqlite3.Connection, **row) -> None:
    cols = ("ts", "job", "source_id", "host", "status", "found", "stored", "classified",
            "ambiguous", "unclassified", "flagged", "out_of_scope", "requests", "seconds", "detail",
            "slot")
    conn.execute(f"INSERT OR REPLACE INTO run_log ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                 tuple(row.get(c) for c in cols))


def insert_report_log(conn: sqlite3.Connection, **row) -> None:
    cols = ("ts", "slot", "status", "messages", "whatsapp", "ntfy", "late_min", "detail")
    conn.execute(f"INSERT OR REPLACE INTO report_log ({', '.join(cols)}) "
                 f"VALUES ({', '.join('?' * len(cols))})", tuple(row.get(c) for c in cols))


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

_APPEND_ONLY = {"run_log": ("ts", "job", "source_id"),
                "report_log": ("ts", "status"),
                "alerts_sent": ("watch_id", "source_id", "listing_id", "ts")}


def _tables(path: Path) -> set[str]:
    c = sqlite3.connect(path)
    try:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        c.close()


def _common_cols(conn: sqlite3.Connection, table: str) -> str:
    """The columns ``main.table`` and ``src.table`` share, comma-joined."""
    src = {r[1] for r in conn.execute(f"PRAGMA src.table_info({table})")}
    return ", ".join(r[1] for r in conn.execute(f"PRAGMA main.table_info({table})") if r[1] in src)


def merge_obs_rows(src_path: Path, dst_path: Path) -> dict[str, int]:
    """Union of two versions of a month file: ``src``'s rows that ``dst``
    lacks are appended to ``dst`` (in time order)."""
    dst = sqlite3.connect(dst_path)
    try:
        dst.execute(_OBS_TABLE.format(schema="main"))
        dst.execute("ATTACH DATABASE ? AS src", (str(src_path),))
        cols = ", ".join(_OBS_COLS)
        before = dst.total_changes
        dst.execute(f"""INSERT INTO main.observations ({cols})
                        SELECT {cols} FROM src.observations EXCEPT
                        SELECT {cols} FROM main.observations ORDER BY 1, 2, 3""")
        n = dst.total_changes - before
        dst.commit()
        dst.execute("DETACH DATABASE src")
        return {"observations": n}
    finally:
        dst.close()


def merge_db_rows(src_path: Path, dst_path: Path) -> dict[str, int]:
    """Merge ``src``'s rows into ``dst`` (gitsync's conflict path, one file at
    a time). A month file: rows unioned. hw.db: run_log and alerts_sent
    unioned on their primary key; ``latest_obs`` keeps the newer row; listings
    and catalog rows take the newer ``last_seen`` and the older
    ``first_seen``. Returns rows added/updated per table."""
    src_tables = _tables(src_path)
    if "observations" in src_tables and "listings" not in src_tables:
        return merge_obs_rows(src_path, dst_path)
    dst = connect(dst_path, recent_months=0)
    try:
        init_db(dst)
        dst.execute("ATTACH DATABASE ? AS src", (str(src_path),))
        counts: dict[str, int] = {}
        before = dst.total_changes
        cols = ", ".join(("source_id", "listing_id", "ts") + _OBS_FIELDS)
        if "latest_obs" in src_tables:
            dst.execute(f"""INSERT INTO main.latest_obs ({cols}) SELECT {cols} FROM src.latest_obs WHERE 1
                            ON CONFLICT(source_id, listing_id) DO UPDATE SET
                            {', '.join(f'{c} = excluded.{c}' for c in ('ts',) + _OBS_FIELDS)}
                            WHERE excluded.ts > latest_obs.ts""")
        counts["latest_obs"] = dst.total_changes - before
        for table in _APPEND_ONLY:
            if table not in src_tables:
                continue
            cols = _common_cols(dst, table)   # by name: a file from older code lacks new columns
            before = dst.total_changes
            dst.execute(f"INSERT OR IGNORE INTO main.{table} ({cols}) SELECT {cols} FROM src.{table}")
            counts[table] = dst.total_changes - before
        for table, key in (("listings", ("source_id", "listing_id")), ("catalog", ("model_id",))):
            if table not in src_tables:
                continue
            cols = [r[1] for r in dst.execute(f"PRAGMA main.table_info({table})")]
            on = " AND ".join(f"m.{k} = s.{k}" for k in key)
            before = dst.total_changes
            dst.execute(f"""UPDATE main.{table} AS m SET first_seen = s.first_seen
                            FROM src.{table} AS s WHERE {on} AND s.first_seen < m.first_seen""")
            sets = ", ".join(f"{c} = s.{c}" for c in cols if c not in key and c != "first_seen")
            dst.execute(f"""UPDATE main.{table} AS m SET {sets}
                            FROM src.{table} AS s WHERE {on} AND s.last_seen > m.last_seen""")
            dst.execute(f"INSERT OR IGNORE INTO main.{table} ({_common_cols(dst, table)}) "
                        f"SELECT {_common_cols(dst, table)} FROM src.{table}")
            counts[table] = dst.total_changes - before
        dst.commit()
        dst.execute("DETACH DATABASE src")
        return counts
    finally:
        dst.close()
