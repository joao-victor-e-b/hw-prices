from datetime import datetime, timedelta, timezone

from src import config, notify, report, run, store
from src.models import RawListing
from src.sources.base import Source
from src.http import Blocked

from test_store_deals import put, raw

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def test_money_and_pack():
    assert notify.money(4399.9) == "R$ 4.399,90"
    assert notify.money(5000) == "R$ 5.000"
    msgs = notify.pack(["a" * 400, "b" * 400, "c" * 400], 900)
    assert len(msgs) == 2 and msgs[0].count("\n\n") == 1


def test_report_blocks(tmp_path):
    conn = store.connect(tmp_path / "r.db")
    store.init_db(conn)
    for d, price in ((10, 5200), (9, 5100), (2, 4800), (1, 4700)):
        put(conn, raw(f"u{d}", price), store.now_iso(NOW - timedelta(days=d)))
    put(conn, RawListing("kabum", "n1", "https://k/n1", "Placa de Vídeo RTX 3090 24GB",
                         price_cash=9000.0, seller="KaBuM!"), store.now_iso(NOW - timedelta(days=1)))
    store.insert_run_log(conn, ts=store.now_iso(NOW - timedelta(days=1)), job="broad",
                         source_id="kabum", host="cloud", status="ok", found=10)
    items = [{"id": "g", "category": "gpu", "name": "RTX 3090 24GB",
              "match": {"models": ["gpu-rtx-3090-24gb"]}, "condition": "any"}]
    blocks = report.build(conn, items, store.now_iso(NOW))
    text = "\n".join(blocks)
    assert "*RTX 3090 24GB*" in text
    assert "Novo: menor R$ 9.000 (KaBuM!)" in text
    assert "Usado: menor R$ 4.700" in text and "mediana R$ 4.750" in text and "(−8%)" in text
    assert "kabum: 1 ok" in text


class FakeSource(Source):
    conditions = ("new",)

    def __init__(self, listings=None, blocked=False):
        super().__init__({"id": "fake", "categories": {"gpu": ["x"]}})
        self._l, self._b = listings or [], blocked

    def scan_category(self, category):
        if self._b:
            raise Blocked("HTTP 403")
        return self._l


def test_scan_stores_classifies_and_logs(tmp_path):
    conn = store.connect(tmp_path / "s.db")
    lst = [RawListing("fake", "1", "u", "Placa de vídeo RTX 5090 32GB", price_cash=19000.0, category_hint="gpu"),
           RawListing("fake", "2", "u", "Backplate RTX 5090", price_cash=300.0, category_hint="gpu"),
           RawListing("fake", "1", "u", "Placa de vídeo RTX 5090 32GB", price_cash=19000.0, category_hint="gpu")]
    res = run.scan("broad", "cloud", dry_run=True, conn=conn, sources=[FakeSource(lst)])
    assert res["fake"]["status"] == "ok"
    assert (res["fake"]["found"], res["fake"]["classified"], res["fake"]["flagged"]) == (2, 1, 1)
    row = conn.execute("SELECT * FROM run_log").fetchone()
    assert row["status"] == "ok" and row["found"] == 2
    assert conn.execute("SELECT name FROM catalog").fetchone()[0] == "GeForce RTX 5090 32GB"


def test_scan_logs_a_blocked_source(tmp_path):
    conn = store.connect(tmp_path / "s.db")
    res = run.scan("broad", "cloud", dry_run=True, conn=conn, sources=[FakeSource(blocked=True)])
    assert res["fake"]["status"] == "blocked"
    assert "HTTP 403" in conn.execute("SELECT detail FROM run_log").fetchone()[0]


def test_config_files_parse():
    items = config.watchlist()
    assert len(items) >= 25 and len({i["id"] for i in items}) == len(items)
    assert all(i["category"] in ("gpu", "cpu", "mobo", "ram", "storage", "psu", "ups", "pc") for i in items)
    assert {s["id"] for s in config.registry(include_disabled=True)} >= {"kabum", "enjoei", "olx", "mercadolivre"}
    assert config.rules()["deals"]["below_median"] == 0.15
