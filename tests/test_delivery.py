"""Report delivery: CallMeBot's replies, the ntfy fallback, report_log, late and missing reports."""
from datetime import datetime, timezone

from src import config, notify, run, store

UTC = timezone.utc
PHONE = "+5511987654321"
# What CallMeBot answered on 2026-12-15 (HTTP 208 while paused, 200 once resumed); the phone is a fake.
PAUSED = ("Message to: " + PHONE + "<br>Text to send: {text}<br><br><b>Message not sent!</b> "
          "Your Account is <b>Paused</b>. To activate it again, send the word 'resume' to your bot "
          "(+34 623 78 95 80)")
QUEUED = ("Message to: " + PHONE + "<br>Text to send: {text}<br><br><b>Message queued.</b> "
          "You will receive it in a few seconds.")


class Resp:
    def __init__(self, code, text):
        self.status_code, self.text = code, text


def fake_callmebot(monkeypatch, code, template, calls=None):
    monkeypatch.setenv("CALLMEBOT_PHONE", PHONE)
    monkeypatch.setenv("CALLMEBOT_APIKEY", "123456")

    def get(url, timeout):
        text = notify.urllib.parse.parse_qs(notify.urllib.parse.urlsplit(url).query)["text"][0]
        if calls is not None:
            calls.append(text)
        return Resp(code, template.format(text=notify.html.escape(text)))
    monkeypatch.setattr(notify.requests, "get", get)


def fake_ntfy(monkeypatch, sent):
    monkeypatch.setenv("NTFY_TOPIC", "t")

    def post(url, json, timeout):
        sent.append(json)
        return Resp(200, "{}")
    monkeypatch.setattr(notify.requests, "post", post)


def test_paused_account_is_not_delivered_and_the_phone_is_not_logged(monkeypatch, capsys):
    fake_callmebot(monkeypatch, 208, PAUSED)
    res = notify.send_whatsapp("teste")
    assert not res and res.permanent and "pausada" in res.reason and "resume" in res.reason
    err = capsys.readouterr().err
    assert "NOT delivered" in err and "208" in err
    assert "987654321" not in err and "5511" not in err


def test_queued_is_delivered_even_when_the_text_says_error_or_paused(monkeypatch):
    fake_callmebot(monkeypatch, 200, QUEUED)
    assert notify.send_whatsapp("teste")
    assert notify.send_whatsapp("⚠️ error: nobreak paused <b>blocked</b> & invalid APIKey")


def test_other_replies(monkeypatch):
    fake_callmebot(monkeypatch, 200, "Text to send: {text}<br>APIKey is invalid.")
    r = notify.send_whatsapp("oi")
    assert not r and r.permanent and "APIKey" in r.reason
    fake_callmebot(monkeypatch, 503, "Service Unavailable")
    r = notify.send_whatsapp("oi")
    assert not r and not r.permanent and "503" in r.reason
    monkeypatch.setenv("CALLMEBOT_APIKEY", "")
    r = notify.send_whatsapp("oi")
    assert not r and r.permanent


def test_report_falls_back_to_ntfy_titled_with_why(monkeypatch):
    calls, sent = [], []
    fake_callmebot(monkeypatch, 208, PAUSED, calls)
    fake_ntfy(monkeypatch, sent)
    res = notify.send_report(["a" * 800, "b" * 800, "c" * 800], 900, sleep=lambda s: None)
    assert res["messages"] == 3 and res["whatsapp"] == 0 and res["ntfy_fallback"] == 3
    assert res["delivered"] and "pausada" in res["whatsapp_error"]
    assert len(calls) == 1                       # paused: the rest go straight to ntfy
    assert all("WhatsApp falhou: conta CallMeBot pausada" in m["title"] for m in sent)
    assert sent[0]["title"].startswith("Relatório hardware (1/3)")


def test_report_all_on_whatsapp(monkeypatch):
    sent = []
    fake_callmebot(monkeypatch, 200, QUEUED)
    fake_ntfy(monkeypatch, sent)
    res = notify.send_report(["a" * 800, "b" * 800], 900, sleep=lambda s: None)
    assert (res["whatsapp"], res["ntfy_fallback"], res["whatsapp_error"]) == (2, 0, None) and not sent


def _report_log():
    conn = store.connect(config.DB_PATH)
    rows = [dict(r) for r in conn.execute("SELECT * FROM report_log ORDER BY ts")]
    conn.close()
    return rows


def test_run_report_logs_the_send_and_flags_a_late_one(monkeypatch, capsys):
    sent = []
    fake_callmebot(monkeypatch, 208, PAUSED)
    fake_ntfy(monkeypatch, sent)
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    now = datetime(2026, 12, 15, 9, 17, tzinfo=UTC)
    assert run.run_report(False, "2026-12-14T12:00Z", now=now) == 1      # not on WhatsApp: red run
    out = capsys.readouterr().out
    assert "Relatório atrasado: era para 14/12 09:00 (BRT), saiu 15/12 06:17 (21 h depois)" in out
    log = _report_log()
    assert len(log) == 1 and log[0]["status"] == "fallback" and log[0]["late_min"] == 1277
    assert log[0]["slot"] == "2026-12-14T12:00Z" and "pausada" in log[0]["detail"]
    # GitHub's late cron for the same slot: skipped, nothing sent again
    n = len(sent)
    assert run.run_report(False, "2026-12-14T12:00Z", now=now) == 0
    assert len(sent) == n and len(_report_log()) == 1


def test_run_report_on_time_on_whatsapp(monkeypatch, capsys):
    fake_callmebot(monkeypatch, 200, QUEUED)
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    now = datetime(2026, 12, 21, 12, 3, tzinfo=UTC)
    assert run.run_report(False, "2026-12-21T12:00Z", now=now) == 0
    assert "atrasado" not in capsys.readouterr().out
    assert _report_log()[0]["status"] == "sent" and _report_log()[0]["late_min"] == 3
    assert run.run_report(True, "2026-12-21T12:00Z", now=now) == 0     # dry: printed, not logged
    assert len(_report_log()) == 1


def test_watchdog_pings_once_when_no_report_went_out(monkeypatch):
    sent = []
    fake_ntfy(monkeypatch, sent)
    conn = store.connect(config.DB_PATH)
    store.init_db(conn)
    assert run.report_watchdog(conn, datetime(2026, 12, 21, 12, 30, tzinfo=UTC)) == "not due"
    assert run.report_watchdog(conn, datetime(2026, 12, 21, 15, 17, tzinfo=UTC)) == "pinged"
    assert len(sent) == 1 and "não rodou" in sent[0]["message"] and "21/12 09:00" in sent[0]["message"]
    assert run.report_watchdog(conn, datetime(2026, 12, 21, 18, 17, tzinfo=UTC)) == "ok"
    assert len(sent) == 1
    store.insert_report_log(conn, ts="2026-12-28T12:02:00Z", slot="2026-12-28T12:00Z", status="sent")
    assert run.report_watchdog(conn, datetime(2026, 12, 28, 15, 17, tzinfo=UTC)) == "ok"
    # no channel took the ping: nothing logged, the next scan tries again
    monkeypatch.setenv("NTFY_TOPIC", "")
    assert run.report_watchdog(conn, datetime(2027, 1, 4, 15, 17, tzinfo=UTC)) == "ping failed"
    assert conn.execute("SELECT COUNT(*) FROM report_log WHERE slot = '2027-01-04T12:00Z'").fetchone()[0] == 0
    conn.close()


def test_merge_keeps_report_log_and_slots_from_an_older_file(tmp_path):
    import sqlite3
    old = tmp_path / "old.db"            # a hw.db written by the code before 2026-12-15
    c = sqlite3.connect(old)
    c.executescript("""
        CREATE TABLE run_log (ts TIMESTAMP NOT NULL, job TEXT NOT NULL, source_id TEXT NOT NULL,
          host TEXT, status TEXT NOT NULL, found INTEGER, stored INTEGER, classified INTEGER,
          ambiguous INTEGER, unclassified INTEGER, flagged INTEGER, out_of_scope INTEGER,
          requests INTEGER, seconds REAL, detail TEXT, PRIMARY KEY (ts, job, source_id));
        CREATE TABLE alerts_sent (ts TIMESTAMP NOT NULL, watch_id TEXT NOT NULL, source_id TEXT NOT NULL,
          listing_id TEXT NOT NULL, rule TEXT NOT NULL, price REAL NOT NULL,
          PRIMARY KEY (watch_id, source_id, listing_id, ts));
        INSERT INTO run_log (ts, job, source_id, status) VALUES ('2026-12-15T01:00:00Z', 'broad', 'kabum', 'ok');
    """)
    c.commit()
    c.close()
    new = tmp_path / "new.db"
    conn = store.connect(new)
    store.init_db(conn)
    store.insert_run_log(conn, ts="2026-12-15T02:00:00Z", job="broad", source_id="kabum",
                         status="ok", slot="2026-12-14T17:23Z")
    store.insert_report_log(conn, ts="2026-12-15T09:17:00Z", slot="2026-12-14T12:00Z", status="fallback")
    conn.commit()
    conn.close()
    counts = store.merge_db_rows(old, new)
    assert counts["run_log"] == 1
    conn = store.connect(new)
    assert conn.execute("SELECT COUNT(*) FROM run_log").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM report_log").fetchone()[0] == 1
    conn.close()
    counts = store.merge_db_rows(new, old)   # and the other way round
    conn = store.connect(old)
    store.init_db(conn)
    assert conn.execute("SELECT slot FROM run_log WHERE ts = '2026-12-15T02:00:00Z'").fetchone()[0] == "2026-12-14T17:23Z"
    assert conn.execute("SELECT status FROM report_log").fetchone()[0] == "fallback"
    conn.close()
