from datetime import datetime, timedelta, timezone

from src import deals, store, watch
from src.classify import classify
from src.models import RawListing

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
ITEM = {"id": "gpu-3090-used", "category": "gpu", "name": "RTX 3090 (usada)",
        "match": {"models": ["gpu-rtx-3090-24gb"]}, "condition": "used", "alert_below": None}
RULES = {"min_history_days": 14, "min_listings": 10, "window_days": 30, "below_median": 0.15,
         "require_new_low": True, "suspect_below": 0.40, "renotify_drop": 0.05}


def raw(lid, price, cond="used", title="RTX 3090 24GB usada", in_stock=True):
    return RawListing("enjoei", lid, f"https://x/{lid}", title, condition=cond,
                      price_cash=price, in_stock=in_stock)


def put(conn, r, ts):
    c = classify(r)
    store.upsert_catalog(conn, c, ts)
    store.upsert_listing(conn, r, c, ts)
    store.insert_observation(conn, r, ts)
    return c


def db(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    store.init_db(conn)
    return conn


def history(conn, n=12, days=20, base=5000.0):
    for i in range(n):
        ts = store.now_iso(T0 + timedelta(days=i * days / n))
        put(conn, raw(f"h{i}", base + 50 * i), ts)


def test_change_only_with_daily_keepalive(tmp_path):
    conn = db(tmp_path)
    r = raw("a", 5000)
    t = lambda h: store.now_iso(T0 + timedelta(hours=h))   # noqa: E731
    assert store.insert_observation(conn, r, t(0))
    assert not store.insert_observation(conn, r, t(6))        # unchanged, fresh
    assert store.insert_observation(conn, raw("a", 4900), t(7))   # price change
    assert not store.insert_observation(conn, raw("a", 4900), t(20))
    assert store.insert_observation(conn, raw("a", 4900), t(31.5))   # keepalive
    assert not store.insert_observation(conn, raw("a", 4900), t(31.5))   # same run twice
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 3


def test_median_rule_needs_history_and_fires_once(tmp_path):
    conn = db(tmp_path)
    history(conn)                                             # 12 listings over 20 days
    now = store.now_iso(T0 + timedelta(days=21))
    cheap = raw("deal", 4000)                                 # median ~5275 -> 24 % under
    c = put(conn, cheap, now)
    found, sus = deals.evaluate(conn, [(cheap, c)], [ITEM], now, RULES)
    assert [d.rule for d in found] == ["median"] and not sus
    store.record_alert(conn, now, ITEM["id"], "enjoei", "deal", "median", 4000)
    # same listing, small further drop: no ping; a 5 % drop: ping
    later = store.now_iso(T0 + timedelta(days=22))
    r2 = raw("deal", 3900)
    found, _ = deals.evaluate(conn, [(r2, put(conn, r2, later))], [ITEM], later, RULES)
    assert found == []
    r3 = raw("deal", 3790)
    found, _ = deals.evaluate(conn, [(r3, put(conn, r3, later))], [ITEM], later, RULES)
    assert len(found) == 1


def test_no_median_rule_before_14_days(tmp_path):
    conn = db(tmp_path)
    history(conn, n=12, days=5)
    now = store.now_iso(T0 + timedelta(days=6))
    r = raw("deal", 4000)
    found, _ = deals.evaluate(conn, [(r, put(conn, r, now))], [ITEM], now, RULES)
    assert found == []


def test_alert_below_and_suspect(tmp_path):
    conn = db(tmp_path)
    history(conn)
    now = store.now_iso(T0 + timedelta(days=21))
    item = {**ITEM, "alert_below": 4500}
    ok, scam = raw("ok", 4400), raw("scam", 1500)
    seen = [(ok, put(conn, ok, now)), (scam, put(conn, scam, now))]
    found, sus = deals.evaluate(conn, seen, [item], now, RULES)
    assert [(d.raw.listing_id, d.rule) for d in found] == [("ok", "alert_below")]
    assert [s[1].listing_id for s in sus] == ["scam"]


def test_new_listing_is_not_compared_with_used_history(tmp_path):
    conn = db(tmp_path)
    history(conn)
    now = store.now_iso(T0 + timedelta(days=21))
    item = {**ITEM, "condition": "any"}
    r = raw("new1", 4000, cond="new", title="RTX 3090 24GB nova")
    found, _ = deals.evaluate(conn, [(r, put(conn, r, now))], [item], now, RULES)
    assert found == []          # no 'new' history yet


def test_watch_matching_by_specs():
    item = {"category": "ram", "match": {"specs": {"ram_type": "DDR5", "kit_n": 2, "module_gb": 32}}}
    assert watch.matches(item, "ram", "x", {"ram_type": "DDR5", "kit_n": 2, "module_gb": 32})
    assert not watch.matches(item, "ram", "x", {"ram_type": "DDR5", "kit_n": 2, "module_gb": 16})
    ws = {"category": "pc", "match": {"specs": {"machine_class": "workstation"}, "min": {"cores": 16, "ram_gb": 64}}}
    assert watch.matches(ws, "pc", "x", {"machine_class": "workstation", "cores": 20, "ram_gb": 128})
    assert not watch.matches(ws, "pc", "x", {"machine_class": "workstation", "cores": None, "ram_gb": 128})
    lst = {"category": "pc", "match": {"specs": {"gpu_chip": ["rtx-3090", "rtx-4090"]}}}
    assert watch.matches(lst, "pc", "x", {"gpu_chip": "rtx-4090"})
    assert watch.condition_ok({"condition": "used"}, "refurbished")
    assert not watch.condition_ok({"condition": "new"}, "used")


def test_merge_db_rows(tmp_path):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    for path, lid, ts in ((a, "x", "2026-11-01T00:00:00+00:00"), (b, "y", "2026-11-02T00:00:00+00:00")):
        conn = store.connect(path)
        store.init_db(conn)
        put(conn, raw(lid, 5000), ts)
        conn.commit()
        conn.close()
    # the same listing seen later in a, with a new title
    conn = store.connect(a)
    put(conn, raw("y", 4800, title="RTX 3090 24GB usada baixou"), "2026-11-03T00:00:00+00:00")
    conn.commit()
    conn.close()
    store.merge_db_rows(a, b)
    conn = store.connect(b)
    assert {r[0] for r in conn.execute("SELECT listing_id FROM listings")} == {"x", "y"}
    y = conn.execute("SELECT * FROM listings WHERE listing_id='y'").fetchone()
    assert y["title"].endswith("baixou") and y["first_seen"].startswith("2026-11-02")
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 3
