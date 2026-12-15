"""Whole units vs parts/kits/lots, SSD product lines, and price tiers in the deal and report rules
(the cases seen in the first week, 2026-12-08..15)."""
from datetime import timedelta

import pytest

from src import deals, report, store, watch
from src.classify import classify, norm, storage_line
from src.models import RawListing
from test_store_deals import RULES, T0, db, put


def cls(title, hint=None, source="enjoei"):
    return classify(RawListing(source, "1", "u", title, category_hint=hint))


@pytest.mark.parametrize("title,hint,status,reason", [
    # a UPS circuit board is not a UPS (enjoei, R$ 84, was the lowest "1500VA senoidal" used)
    ("placa nobreak ts shara ups senoidal 1500va", None, "flagged", "accessory"),
    ("placa nobreak ups sen 1500 sem testar", None, "flagged", "defect"),
    ("Placa Principal Positivo Smile Light 563 St-0ad-2621-tew-11", "mobo", "flagged", "accessory"),
    ("sockt para reparo da placa mãe lga1700", "mobo", "flagged", "defect"),
    # CPU + board (+ memory) kits are not the part they start with
    ("kit xeon e5 2680 v4 placa atermiter x99 48gb ddr4 128gb ssd", "cpu", "flagged", "bundle:parts"),
    ("(lacrado) kit amd ryzen 5 9600x + msi pro a620am-b evo ddr5", "cpu", "flagged", "bundle:parts"),
    ("Kit Pl Mãe H110 + Processador i5 6500", "mobo", "flagged", "bundle:parts"),
    ("placa mãe x99m-g v1.0 com processador xeon e5-2620 v3", "mobo", "flagged", "bundle:parts"),
    ("Kit Memória 4gb Ddr3 1600mhz + SSD 120GB", "ram", "flagged", "bundle:parts"),
    ("ryzen 7 5700x3d + rtx 3060 12gb", "gpu", "flagged", "bundle:parts"),
    # lots
    ("Kit Com 5 Processadores Intel i5-3470 3.20ghz 6mb Cache FcLGA 1155", "cpu", "flagged", "lot"),
    ("ssd kingston nv3 500gb pcie 4.0 nvme m.2 (3 unid)", "storage", "flagged", "lot"),
    ("Fonte Atx 200w (oem) 10 Unidades Cx Fechada", "psu", "flagged", "lot"),
    # incomplete units
    ("Mini PC Asus Pn41-s1, Intel Celeron N4505, Sem Memória Ram, Sem SSD", "pc", "flagged", "incomplete"),
    ("Mini PC Macrovip Nanobox K1 Intel Core i7 14650hx Barebone", "pc", "flagged", "incomplete"),
    ("nobreak apc back-ups 600va bivolt preto sem bateria", "ups", "flagged", "incomplete"),
    # gate-opener UPSes are another product
    ("Nobreak Intelbras GNB para Portão, 1000VA, 120V", "ups", "out_of_scope", "gate_opener_ups"),
])
def test_parts_kits_lots_and_incomplete_units(title, hint, status, reason):
    c = cls(title, hint)
    assert c.status == status and (c.reason or "").startswith(reason), (c.status, c.reason)


@pytest.mark.parametrize("title,hint,model", [
    # parts named only as what a board/memory supports stay whole parts
    ("Placa Mãe ASUS TUF B650-PLUS WIFI AM5 DDR5 suporta Ryzen 7000", "mobo", None),
    ("Memória Kingston Fury 16GB DDR4 3200 compatível com placa mãe AM4 Ryzen 5 5600", "ram", None),
    ("Placa De Vídeo PCyes Geforce Gt 730, 4gb, Ddr5, 128bits", "gpu", "gpu-gt-730-4gb"),
    ("Processador AMD Ryzen 5 5600 com cooler Wraith Stealth AM4", "cpu", "cpu-ryzen-5600"),
    ("PC Gamer Completo Ryzen 5 5600G 16GB SSD 480GB + Monitor 24 Kit Gamer", "pc", None),
    ("Kit Memória Kingston Fury 2x16GB DDR5 6000", "ram", None),
])
def test_whole_parts_stay_classified(title, hint, model):
    c = cls(title, hint)
    assert c.status == "classified", (c.status, c.reason)
    assert model is None or c.model_id == model


def test_memory_kit_is_ram_not_a_desktop():
    for hint in (None, "pc"):        # enjoei gives no hint; reclassify passes the stored category
        c = cls("kit 2 memórias ram ddr3 16gb 1600mhz desktop", hint)
        assert (c.category, c.model_id) == ("ram", "ram-ddr3-2x8gb-1600")


def test_mini_pc_memory_and_unified_memory():
    item = {"id": "minipc-64g", "category": "pc",
            "match": {"specs": {"machine_class": ["mini_pc", "ai_desktop"], "unified_memory": True},
                      "min": {"ram_gb": 64}}}

    def covered(title):
        c = cls(title, "pc", "kabum")
        return watch.matches(item, c.category, c.model_id, {**c.model_specs, **c.listing_specs})
    # Kabum 943663 / 992538: a 3500U with 64GB DDR4 is not unified memory
    assert not covered("Mini Computador PC Nuc Ryzen 5 3500u 64gb Ram 2TB Nvme C/ Wifi")
    assert not covered("Computador Mini PC Ryzen 5 3500u 64gb Ddr4 2TB Nvme Com Monitor 21.5")
    assert covered("Mini PC Gmktec Evo-x2 Amd Ryzen Ai Max+ 395 128GB 2TB")
    assert covered("Mini PC Beelink GTR9 Pro 64GB memória unificada 1TB")
    assert not covered("Mini PC Beelink GTR9 Pro 32GB memória unificada 1TB")
    # one GB value alone may be the disk; "16gb/256gb": the first is the memory
    assert "ram_gb" not in cls("mini pc positivo smart client 4k 128gb preto", "pc").listing_specs
    assert cls("Mini PC Conf Mon i7 13700t 16gb/256gb Ddr5 Poly Hp", "pc").listing_specs["ram_gb"] == 16


@pytest.mark.parametrize("title,line", [
    ("SSD 2TB Kingston M.2 Nvme PCie 4, Leitura 6000MB/s - Gravação 5000MB/s, Nv3 - Snv3s/2000g", "kingston-nv3"),
    ("SSD Kingston Fury Renegade M.2 2TB Sfyr2s/2t0 Nvme PCie 4.0", "kingston-fury-renegade-g5"),
    ("SSD Kingston Fury Renegade Nvme PCie 4.0 2TB Sfyrd/2000g", "kingston-fury-renegade"),
    ("SSD Samsung 990 Evo Plus Nvme M.2 2TB Mz-v9s2t0b/am", "samsung-990-evo-plus"),
    ("SSD Samsung 990 Pro 2TB, M.2 Nvme PCie 4.0", "samsung-990-pro"),
    ("SSD WD _black Sn850x, 2TB, Pcie Gen4 M.2 2280", "wd-sn850x"),
    ("SSD Adata Xpg Gammix S70 Blade 2TB Agammixs70b-2t-cs", "adata-s70-blade"),
    ("SSD Adata Legend 860, 2TB, M.2 2280, PCIe 4.0 x4", "adata-legend-860"),
    ("SSD Corsair Mp600 Pro Lpx Nvme PCie 4.0 2TB", "corsair-mp600-pro-lpx"),
    ("SSD M.2 2TB Sandisk Extreme Nvme PCie Gen4.0 Sdssdx3n-2t00-g26", "sandisk-extreme"),
    ("SSD Keepdata M.2 Nvme 2TB Kdnv2t4.0-16gts PCie 4.0", "keepdata"),
    ("ssd nvme m.2 2280 256gb", None),
])
def test_storage_line(title, line):
    assert storage_line(norm(title)) == line
    c = cls(title, "storage", "kabum")
    if c.status == "classified":
        assert c.listing_specs.get("line") == line


def test_tier_of():
    tb = {"storage": ["line"], "mobo": ["chipset"]}
    assert watch.tier_of("mobo", "m", {"chipset": "A620"}, tb) == "a620"
    assert watch.tier_of("storage", "s", {}, tb) == "?"
    assert watch.tier_of("gpu", "g", {"chip": "x"}, tb) is None
    assert watch.tier_of("pc", "pc-x", {}, {"pc": ["model_id"]}) == "pc-x"


NVME = {"id": "nvme-gen4-2tb", "category": "storage", "name": "NVMe Gen4 2TB",
        "match": {"specs": {"interface": "nvme", "pcie_gen": 4, "capacity_gb": 2000}},
        "condition": "any", "alert_below": None}
TIERED = {**RULES, "tier_by": {"storage": ["line"], "mobo": ["chipset"]}, "tier_min_listings": 5}
NV3 = "SSD 2TB Kingston M.2 Nvme PCie 4.0 Nv3 Snv3s/2000g"
PRO = "SSD Samsung 990 Pro 2TB M.2 Nvme PCie 4.0"


def ssd(lid, price, title):
    return RawListing("kabum", lid, f"https://x/{lid}", title, condition="new", price_cash=price,
                      category_hint="storage")


def nvme_history(conn):
    """20 days: 6 Kingston NV3 around R$ 2.450 and 12 Samsung 990 Pro around R$ 5.000."""
    for i in range(12):
        put(conn, ssd(f"pro{i}", 4800 + 40 * i, PRO), store.now_iso(T0 + timedelta(days=i * 20 / 12)))
    for i in range(6):
        put(conn, ssd(f"nv3{i}", 2400 + 20 * i, NV3), store.now_iso(T0 + timedelta(days=i * 4)))


def test_a_cheap_tier_is_judged_within_its_tier(tmp_path):
    conn = db(tmp_path)
    nvme_history(conn)
    now = store.now_iso(T0 + timedelta(days=21))
    cheap, scam = ssd("bf", 1062.78, NV3), ssd("scam", 300, NV3)
    seen = [(cheap, put(conn, cheap, now)), (scam, put(conn, scam, now))]
    # whole-item median (~R$ 4.800): the NV3 at R$ 1.062,78 was hidden as suspect
    found, sus = deals.evaluate(conn, seen, [NVME], now, RULES)
    assert found == [] and {s[1].listing_id for s in sus} == {"bf", "scam"}
    # NV3 tier (median ~R$ 2.440): R$ 1.062,78 is a deal, R$ 300 still suspect
    found, sus = deals.evaluate(conn, seen, [NVME], now, TIERED)
    assert [(d.raw.listing_id, d.rule, d.stats.tier) for d in found] == [("bf", "median", "kingston-nv3")]
    assert d_median(found) < 2500 and [s[1].listing_id for s in sus] == ["scam"]
    assert "de kingston-nv3" in deals_text(found[0])


def d_median(found):
    return found[0].stats.median


def deals_text(d):
    from src.notify import format_deal
    return format_deal(d)[1]


def test_a_thin_tier_gets_no_median_rule_and_a_p25_suspect_check(tmp_path):
    conn = db(tmp_path)
    nvme_history(conn)
    now = store.now_iso(T0 + timedelta(days=21))
    lone = "SSD Lexar NM790 2TB M.2 Nvme PCie 4.0"
    low, odd = ssd("lx1", 1500, lone), ssd("lx2", 700, lone)
    found, sus = deals.evaluate(conn, [(low, put(conn, low, now)), (odd, put(conn, odd, now))],
                                [NVME], now, TIERED)
    assert found == []                        # 1-2 listings in its tier: no median to compare with
    assert [s[1].listing_id for s in sus] == ["lx2"]     # under 40 % of the item's 1st quartile


def test_report_suspects_use_tiers(tmp_path, monkeypatch):
    conn = db(tmp_path)
    now_t = T0 + timedelta(days=30)
    day = lambda d: store.now_iso(now_t - timedelta(days=d))   # noqa: E731
    for i in range(5):
        put(conn, ssd(f"pro{i}", 5000 + 10 * i, PRO), day(2))
    for i in range(4):
        put(conn, ssd(f"nv3{i}", 2400 + 10 * i, NV3), day(2))
    put(conn, ssd("bf", 1100, NV3), day(1))
    put(conn, ssd("scam", 500, NV3), day(1))
    monkeypatch.setattr(report.config, "rules", lambda: {"deals": TIERED, "report": {}})
    text = "\n\n".join(report.build(conn, [NVME], store.now_iso(now_t)))
    sus = text.split("*Preços suspeitos")[1].split("\n\n")[0]
    assert "/scam" in sus and "/bf" not in sus and "mediana de kingston-nv3" in sus
