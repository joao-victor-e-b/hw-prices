"""Run slots: which cron time a run serves, and whether that slot already ran.

GitHub creates scheduled runs late (hours) or drops them, so jayserver starts
each scan and the weekly report at its slot (workflow_dispatch with ``slot``,
ops/jayserver/), and GitHub's own crons stay on as a fallback. A slot is the
cron time a run serves, ``YYYY-MM-DDTHH:MMZ`` (UTC):

- a dispatched run names it (snapped to the job's latest cron time at or before
  it, so a trigger that fires a minute late still names its slot);
- a scheduled run takes its cron's latest time at or before now, so a run that
  GitHub creates three hours late serves the slot the server already ran.

A scan slot is done when run_log holds a row for (job, slot); the report's
when report_log holds a delivered row for it. It is checked twice: before the
run joins the queue (``python -m src.slots``, against the DB at HEAD, outside
the hw-db concurrency group, so a run that would only skip never waits in the
queue or cancels a pending run there), and again inside the queue after the
pull (``src.run --slot``). A run without a slot (started by hand) always runs.

Stdlib only: the pre-check runs on the runner's own python3 before any install.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Keep in step with .github/workflows/{scan,report}.yml and ops/jayserver/crontab.txt
# (tests/test_slots.py checks all three).
CRONS = {
    "focus-used": "17 */3 * * *",       # every 3 h
    "focus-new": "47 1,7,13,19 * * *",  # every 6 h
    "broad": "23 5,17 * * *",           # twice a day
    "report": "0 12 * * 1",             # Mondays 09:00 BRT
}
SCAN_JOBS = ("broad", "focus-used", "focus-new")
MANUAL_JOBS = ("dry-broad", "probe", "test-alert")
DELIVERED = ("sent", "fallback")        # report_log statuses that count as a report sent
_SLOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z$")
_FMT = "%Y-%m-%dT%H:%MZ"


def fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_FMT)


def parse(slot: str) -> datetime:
    if not _SLOT_RE.match(slot or ""):
        raise ValueError(f"slot must look like 2026-12-15T17:23Z, not {slot!r}")
    return datetime.strptime(slot, _FMT).replace(tzinfo=timezone.utc)


def _field(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/")
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-"))
        else:
            a = b = int(part)
        out.update(range(a, b + 1, step))
    return out


def last_fire(expr: str, now: datetime) -> datetime:
    """The latest time at or before ``now`` (UTC) that the 5-field cron
    expression fires (numbers, lists, ranges, */n; day-of-week 0 = Sunday)."""
    mi, hr, dom, mon, dow = expr.split()
    m_, h_, d_ = _field(mi, 0, 59), _field(hr, 0, 23), _field(dom, 1, 31)
    mo_, w_ = _field(mon, 1, 12), _field(dow, 0, 6)
    t = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    for _ in range(8 * 24 * 60):
        if (t.minute in m_ and t.hour in h_ and t.day in d_ and t.month in mo_
                and (t.weekday() + 1) % 7 in w_):
            return t
        t -= timedelta(minutes=1)
    raise ValueError(f"cron {expr!r} does not fire within 8 days")


def last_slot(job: str, now: datetime) -> str:
    return fmt(last_fire(CRONS[job], now))


def resolve(job: str, event: str, slot_in: str = "", now: datetime | None = None) -> str | None:
    """The slot a run serves: None for a run started by hand (it always runs)
    and for jobs without a schedule."""
    if job not in CRONS:
        return None
    if event == "schedule":
        return last_slot(job, now or datetime.now(timezone.utc))
    if slot_in:
        return last_slot(job, parse(slot_in))
    return None


def _has(conn: sqlite3.Connection, table: str, column: str | None = None) -> bool:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    return bool(cols) and (column is None or column in cols)


def slot_done(conn: sqlite3.Connection, job: str, slot: str) -> bool:
    if job == "report":
        if not _has(conn, "report_log"):
            return False
        q = (f"SELECT 1 FROM report_log WHERE slot = ? AND status IN "
             f"({', '.join('?' * len(DELIVERED))}) LIMIT 1")
        return conn.execute(q, (slot, *DELIVERED)).fetchone() is not None
    if not _has(conn, "run_log", "slot"):
        return False
    return conn.execute("SELECT 1 FROM run_log WHERE job = ? AND slot = ? LIMIT 1",
                        (job, slot)).fetchone() is not None


def slot_done_at(db_path: Path, job: str, slot: str) -> bool:
    """``slot_done`` on a DB file opened read-only (no file: not done)."""
    if not Path(db_path).exists():
        return False
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        return slot_done(conn, job, slot)
    finally:
        conn.close()


def job_for_schedule(expr: str) -> str | None:
    return next((j for j, e in CRONS.items() if e == expr.strip()), None)


def pick(event: str, schedule: str, job_in: str, slot_in: str, dry: bool,
         db_path: Path, now: datetime | None = None) -> dict:
    """What the pre-check job outputs: {job, slot, run}."""
    if event == "schedule":
        job = job_for_schedule(schedule)
        if job is None:
            raise ValueError(f"no job for schedule {schedule!r}")
    else:
        job = job_in
    if job not in CRONS and job not in MANUAL_JOBS:
        raise ValueError(f"unknown job {job!r}")
    if slot_in and not _SLOT_RE.match(slot_in):
        raise ValueError(f"slot must look like 2026-12-15T17:23Z, not {slot_in!r}")
    slot = None if dry else resolve(job, event, slot_in, now)
    run = not (slot and slot_done_at(db_path, job, slot))
    return {"job": job, "slot": slot or "", "run": "true" if run else "false"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m src.slots",
                                 description="Pre-check: print job=, slot=, run= for $GITHUB_OUTPUT")
    ap.add_argument("--event", required=True)
    ap.add_argument("--schedule", default="")
    ap.add_argument("--job", default="")
    ap.add_argument("--slot", default="")
    ap.add_argument("--dry", default="false")
    ap.add_argument("--db", default=str(Path(__file__).resolve().parent.parent / "data" / "hw.db"))
    a = ap.parse_args(argv)
    try:
        out = pick(a.event, a.schedule, a.job.strip(), a.slot.strip(), a.dry.strip() == "true",
                   Path(a.db))
    except ValueError as e:
        print(f"[slot] {e}", file=sys.stderr)
        return 2
    for k, v in out.items():
        print(f"{k}={v}")
    why = ("no slot (started by hand): runs" if not out["slot"] else
           "already ran: skipped" if out["run"] == "false" else "not run yet: runs")
    print(f"[slot] {out['job']} {out['slot'] or '-'}: {why}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
