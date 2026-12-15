"""Run slots: on-time dispatch from jayserver + GitHub crons as fallback, one run per slot."""
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src import config, run, slots, store

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc


def at(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)


def test_last_fire_matches_the_crons():
    assert slots.last_slot("broad", at("2026-12-15 17:23")) == "2026-12-15T17:23Z"
    assert slots.last_slot("broad", at("2026-12-15 17:22")) == "2026-12-15T05:23Z"
    # GitHub created this broad run at 22:59: it serves the 17:23 slot
    assert slots.last_slot("broad", at("2026-12-14 22:59")) == "2026-12-14T17:23Z"
    assert slots.last_slot("broad", at("2026-12-15 02:47")) == "2026-12-14T17:23Z"
    assert slots.last_slot("focus-used", at("2026-12-15 00:16")) == "2026-12-14T21:17Z"
    assert slots.last_slot("focus-new", at("2026-12-15 13:46")) == "2026-12-15T07:47Z"
    # the Monday report GitHub created on Tuesday 09:17 served Monday's slot
    assert slots.last_slot("report", at("2026-12-15 09:17")) == "2026-12-14T12:00Z"
    assert slots.last_slot("report", at("2026-12-21 12:00")) == "2026-12-21T12:00Z"
    assert slots.last_slot("report", at("2026-12-21 11:59")) == "2026-12-14T12:00Z"


def test_resolve_snaps_a_dispatched_slot_and_ignores_manual_runs():
    # a trigger that fired a minute late still names its slot
    assert slots.resolve("broad", "workflow_dispatch", "2026-12-15T17:24Z") == "2026-12-15T17:23Z"
    assert slots.resolve("broad", "workflow_dispatch", "") is None          # by hand: always runs
    assert slots.resolve("probe", "workflow_dispatch", "2026-12-15T17:24Z") is None
    assert slots.resolve("broad", "schedule", "", at("2026-12-15 20:06")) == "2026-12-15T17:23Z"
    with pytest.raises(ValueError):
        slots.parse("2026-12-15 17:23")


def _db_with(tmp_path, job=None, slot=None, report=None):
    db = tmp_path / "hw.db"
    conn = store.connect(db)
    store.init_db(conn)
    if job:
        store.insert_run_log(conn, ts="2026-12-15T17:30:00Z", job=job, source_id="kabum",
                             host="cloud", status="ok", slot=slot)
    if report:
        store.insert_report_log(conn, ts="2026-12-14T12:03:00Z", slot=slot, status=report)
    conn.commit()
    conn.close()
    return db


def test_pick_skips_a_slot_that_already_ran(tmp_path):
    db = _db_with(tmp_path, job="broad", slot="2026-12-15T17:23Z")
    # the server's run did 17:23; GitHub's late scheduled run for it is skipped
    late = slots.pick("schedule", "23 5,17 * * *", "", "", False, db, now=at("2026-12-15 20:06"))
    assert late == {"job": "broad", "slot": "2026-12-15T17:23Z", "run": "false"}
    # the other jobs and the next slot still run
    assert slots.pick("schedule", "17 */3 * * *", "", "", False, db, now=at("2026-12-15 18:17"))["run"] == "true"
    assert slots.pick("workflow_dispatch", "", "broad", "2026-12-16T05:23Z", False, db)["run"] == "true"
    # a run started by hand always runs
    assert slots.pick("workflow_dispatch", "", "broad", "", False, db) == {"job": "broad", "slot": "", "run": "true"}
    assert slots.pick("workflow_dispatch", "", "probe", "", False, db)["run"] == "true"
    with pytest.raises(ValueError):
        slots.pick("workflow_dispatch", "", "broad; rm -rf", "", False, db)
    with pytest.raises(ValueError):
        slots.pick("workflow_dispatch", "", "broad", "$(id)", False, db)


def test_report_slot_counts_only_a_delivered_report(tmp_path):
    for status, runs in (("sent", "false"), ("fallback", "false"), ("failed", "true"), ("missing", "true")):
        d = tmp_path / status
        d.mkdir()
        db = _db_with(d, slot="2026-12-14T12:00Z", report=status)
        got = slots.pick("schedule", "0 12 * * 1", "", "", False, db, now=at("2026-12-15 09:17"))
        assert got["run"] == runs, status
    # a dry test run never dedupes
    assert slots.pick("workflow_dispatch", "", "report", "2026-12-14T12:00Z", True, db)["slot"] == ""


def test_pick_on_an_old_db_without_the_new_columns(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE run_log (ts, job, source_id)")
    c.commit()
    c.close()
    assert slots.pick("schedule", "0 12 * * 1", "", "", False, db, now=at("2026-12-21 12:01"))["run"] == "true"
    assert slots.pick("schedule", "23 5,17 * * *", "", "", False, db, now=at("2026-12-21 17:24"))["run"] == "true"
    assert slots.pick("schedule", "23 5,17 * * *", "", "", False, tmp_path / "none.db",
                      now=at("2026-12-21 17:24"))["run"] == "true"


def test_cli_prints_github_outputs(tmp_path, capsys):
    db = _db_with(tmp_path)
    assert slots.main(["--event", "workflow_dispatch", "--job", "focus-new",
                       "--slot", "2026-12-15T13:48Z", "--db", str(db)]) == 0
    assert capsys.readouterr().out.splitlines() == ["job=focus-new", "slot=2026-12-15T13:47Z", "run=true"]
    assert slots.main(["--event", "schedule", "--schedule", "* * * * *", "--db", str(db)]) == 2


def test_crons_agree_across_workflows_server_and_code():
    def crons(path):
        return set(re.findall(r"cron:\s*'([^']+)'", (ROOT / path).read_text(encoding="utf-8")))
    assert crons(".github/workflows/scan.yml") == {slots.CRONS[j] for j in slots.SCAN_JOBS}
    assert crons(".github/workflows/report.yml") == {slots.CRONS["report"]}
    server = {}
    for line in (ROOT / "ops/jayserver/crontab.txt").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            f = line.split()
            assert "%" not in line                      # cron would cut the line there
            server[f[-1]] = " ".join(f[:5])
    assert server == {"focus-used": slots.CRONS["focus-used"], "focus-new": slots.CRONS["focus-new"],
                      "broad": slots.CRONS["broad"], "report": slots.CRONS["report"]}


def test_scan_records_its_slot_and_main_skips_a_done_slot(tmp_path, monkeypatch, capsys):
    from test_report_run import FakeSource
    conn = store.connect(config.DB_PATH)
    run.scan("broad", "cloud", conn=conn, sources=[FakeSource([])], slot="2026-12-15T17:23Z")
    assert conn.execute("SELECT slot FROM run_log").fetchone()[0] == "2026-12-15T17:23Z"
    conn.close()
    called = []
    monkeypatch.setattr(run, "scan", lambda *a, **k: called.append(k) or {})
    monkeypatch.setattr(run.time, "sleep", lambda s: called.append(("sleep", s)))
    assert run.main(["--scan", "broad", "--slot", "2026-12-15T17:23Z", "--jitter", "600"]) == 0
    assert called == [] and "already ran: skipped" in capsys.readouterr().out
    assert run.main(["--scan", "broad", "--slot", "2026-12-16T05:23Z", "--jitter", "600"]) == 0
    assert called[0][0] == "sleep" and called[1]["slot"] == "2026-12-16T05:23Z"
