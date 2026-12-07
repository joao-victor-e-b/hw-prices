import json

from src.classify import classify
from src.sources import enjoei, kabum, load_source


def test_kabum_page_parses_prices_and_stock(fixture_text):
    products, pages = kabum.parse_page(fixture_text("kabum_gpu.html"))
    assert len(products) == 30 and pages >= 5
    listings = [kabum.to_listing(p, "kabum", "gpu") for p in products]
    assert all(x and x.price_cash and x.price_cash > 0 for x in listings)
    one = listings[0]
    assert one.url.startswith("https://www.kabum.com.br/produto/")
    assert one.category_hint == "gpu" and one.condition == "new"
    assert one.price_card >= one.price_cash      # Pix price is the lower one
    assert one.installments_n == 10


def test_kabum_active_offer_overrides_list_prices():
    p = {"code": 1, "name": "Placa de Vídeo RTX 5070 12GB", "friendlyName": "x", "price": 3529.4,
         "priceWithDiscount": 2999.99, "maxInstallment": "10x de R$ 282,35", "available": True,
         "flags": {}, "sellerName": "KaBuM!", "category": "Hardware/Placa de vídeo (VGA)/NVIDIA",
         "offer": {"price": 2823.52, "priceWithDiscount": 2399.99}}
    x = kabum.to_listing(p, "kabum")
    assert (x.price_cash, x.price_card, x.installment_value) == (2399.99, 2823.52, 282.35)
    assert x.category_hint == "gpu"


def test_kabum_fixture_classifies(fixture_text):
    products, _ = kabum.parse_page(fixture_text("kabum_gpu.html"))
    res = [classify(kabum.to_listing(p, "kabum", "gpu")) for p in products]
    statuses = [c.status for c in res]
    assert statuses.count("classified") >= 25
    models = {c.model_id for c in res}
    assert {"gpu-rtx-5060-ti-8gb", "gpu-rtx-5060-ti-16gb"} <= models


def test_kabum_mobo_fixture_reads_memory_slots(fixture_text):
    products, _ = kabum.parse_page(fixture_text("kabum_mobo.html"))
    res = [classify(kabum.to_listing(p, "kabum", "mobo")) for p in products]
    am5 = [c for c in res if c.model_specs.get("socket") == "AM5"]
    assert am5 and any(c.listing_specs.get("dimm_slots") for c in am5)


def test_enjoei_parse(fixture_text):
    items, cursor = enjoei.parse(json.loads(fixture_text("enjoei_search.json")), "enjoei")
    assert len(items) == 5 and cursor == "5:1"
    gpu = next(i for i in items if "3090" in i.title)
    assert gpu.condition == "used" and gpu.price_cash == 7757.0
    assert gpu.url == "https://www.enjoei.com.br/p/placa-de-video-palit-geforce-rtx-3090-24gb-gamingpro-152723044"
    assert classify(gpu).model_id == "gpu-rtx-3090-24gb"
    assert next(i for i in items if i.listing_id == "73688763").seller == "almir"


def test_registry_modules_load():
    assert isinstance(load_source({"id": "kabum", "module": "kabum"}), kabum.KabumSource)
    assert load_source({"id": "x", "module": None}) is None
