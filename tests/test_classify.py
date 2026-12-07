import pytest

from src.classify import classify, infer_condition, norm
from src.models import RawListing


def cls(title, hint=None, source_category=None, extra=""):
    return classify(RawListing("t", "1", "u", title, category_hint=hint,
                               source_category=source_category, extra_text=extra))


@pytest.mark.parametrize("title,model", [
    ("Placa de Vídeo ASUS DUAL RTX 5060 TI O16G NVIDIA GeForce, 16GB GDDR7", "gpu-rtx-5060-ti-16gb"),
    ("Placa de Vídeo MSI RTX 5060 Ti 8G VENTUS 2X OC PLUS NVIDIA GeForce, 8GB GDDR7", "gpu-rtx-5060-ti-8gb"),
    ("Placa De Vídeo MSI Geforce Rtx5060 8gb Gdrr7 Ventus", "gpu-rtx-5060-8gb"),
    ("Placa de Vídeo Zotac RTX 5070TI SOLID SFF OC, 16GB, GDDR7", "gpu-rtx-5070-ti-16gb"),
    ("placa de vídeo palit geforce rtx 3090 24gb gamingpro", "gpu-rtx-3090-24gb"),
    ("EVGA RTX 3090 Ti FTW3 Ultra 24GB", "gpu-rtx-3090-ti-24gb"),
    ("RTX 4070 Ti Super Gaming OC 16GB", "gpu-rtx-4070-ti-super-16gb"),
    ("Placa de vídeo Sapphire Nitro+ RX 7900 XTX 24GB", "gpu-rx-7900-xtx-24gb"),
    ("Radeon RX 7900 XT 20GB Pulse", "gpu-rx-7900-xt-20gb"),
    ("PNY NVIDIA RTX A6000 48GB GDDR6", "gpu-rtx-a6000-48gb"),
    ("Placa De Vídeo Quadro RTX Pro 4000 Blackwell 24gb 192bits", "gpu-rtx-pro-4000-24gb"),
    ("Placa De Vídeo - Rx580 (8g) GDDR5", "gpu-rx-580-8gb"),
    ("Placa De Video Vinik Gt 610 2gb GDDR3", "gpu-gt-610-2gb"),
])
def test_gpu_models(title, model):
    c = cls(title, "gpu")
    assert (c.status, c.model_id) == ("classified", model)


def test_gpu_prefix_optional_only_when_the_listing_is_a_gpu():
    assert cls("placa de video 3090 24gb usada").model_id == "gpu-rtx-3090-24gb"
    # a bare "3090" in a PC title is not taken for a GPU
    assert cls("PC gamer i7 3090 16GB SSD 512GB").listing_specs.get("gpu_chip") is None


def test_gpu_variant_without_memory_is_ambiguous():
    c = cls("Placa de video RTX 5060 Ti Ventus 2X", "gpu")
    assert c.status == "ambiguous" and c.reason == "vram_missing:rtx-5060-ti"


def test_gpu_suffixes_are_never_dropped():
    assert cls("RTX 4070 Super 12GB", "gpu").model_id == "gpu-rtx-4070-super-12gb"
    assert cls("RX 7600 XT 16GB", "gpu").model_id == "gpu-rx-7600-xt-16gb"
    assert cls("RTX 4090 D 24GB", "gpu").status == "unclassified"     # not a 4090


def test_gpu_bus_width_follows_memory():
    c = cls("RTX 3060 8GB Ventus", "gpu")
    assert c.model_specs["bus_bits"] == 128
    assert cls("RTX 3060 12GB Ventus", "gpu").model_specs["bus_bits"] == 192


@pytest.mark.parametrize("title,reason", [
    ("Backplate para RTX 3090 Founders", "accessory"),
    ("Water Block EK para RTX 4090", "accessory"),
    ("Suporte de Placa de Vídeo Rise Mode ARGB", "accessory"),
    ("RTX 3090 com defeito para peças", "defect"),
    ("Caixa vazia RTX 4090", "box_only"),
])
def test_mentions_are_flagged(title, reason):
    c = cls(title, "gpu")
    assert c.status == "flagged" and c.reason.startswith(reason)


def test_flagged_keeps_the_model_it_mentions():
    c = cls("RTX 3090 24GB com defeito", "gpu")
    assert c.listing_specs.get("mentions") == "gpu-rtx-3090-24gb"


def test_site_accessory_category_is_flagged():
    c = cls("Cabo Extensor PCI Express Rise Mode Riser", "gpu", "Hardware/Placa de vídeo (VGA)/Acessórios")
    assert c.status == "flagged"


@pytest.mark.parametrize("title,model,cores,socket", [
    ("Processador AMD Ryzen 9 9950X, 5.7GHz Max Turbo, AM5", "cpu-ryzen-9950x", 16, "AM5"),
    ("Processador AMD Ryzen 9 9950X3D", "cpu-ryzen-9950x3d", 16, "AM5"),
    ("Ryzen 9 9950X3D2 16 núcleos", "cpu-ryzen-9950x3d2", 16, "AM5"),
    ("Processador AMD Ryzen 7 5700X3D, AM4", "cpu-ryzen-5700x3d", 8, "AM4"),
    ("Processador Intel Core i7-14700K, LGA1700", "cpu-core-i7-14700k", 20, "LGA1700"),
    ("Processador Intel Core Ultra 9 285K", "cpu-core-ultra-9-285k", 24, "LGA1851"),
    ("Xeon E5-2680 v4 2.4GHz", "cpu-xeon-e5-2680-v4", 14, "LGA2011-3"),
    ("AMD Ryzen Threadripper PRO 7975WX", "cpu-tr-7975wx", 32, "sTR5"),
])
def test_cpu_models(title, model, cores, socket):
    c = cls(title, "cpu")
    assert c.model_id == model
    assert c.model_specs["cores"] == cores and c.model_specs["socket"] == socket


def test_cpu_without_spec_row_is_classified_with_missing_specs():
    c = cls("Processador Intel Core i5-3470s 1155", "cpu")
    assert c.status == "classified" and c.listing_specs.get("specs_missing")


@pytest.mark.parametrize("title,model", [
    ("Memória Kingston Fury Beast, 32GB (2x16GB), 6000MHz, DDR5", "ram-ddr5-2x16gb-6000"),
    ("Kit Memória Corsair Vengeance 64GB 2x32GB DDR5 6000MT/s", "ram-ddr5-2x32gb-6000"),
    ("Memória XPG Spectrix D35G, 8GB, RGB, DDR4, 3200 Mhz", "ram-ddr4-1x8gb-3200"),
    ("Memória 32GB DDR4 2666 ECC Registered RDIMM servidor", "ram-ddr4-1x32gb-2666-ecc-rdimm"),
    ("Memória Ram 16gb PC4-2400T", "ram-ddr4-1x16gb"),
])
def test_ram(title, model):
    assert cls(title, "ram").model_id == model


def test_notebook_ram_is_out_of_scope():
    assert cls("Memória Kingston 16GB DDR4 3200 SODIMM notebook", "ram").status == "out_of_scope"


@pytest.mark.parametrize("title,model", [
    ("SSD Kingston NV3, 1TB, M.2 2280, PCIe 4.0 x4, NVMe", "storage-nvme-gen4-1tb"),
    ("SSD Samsung 990 Pro 2TB NVMe Gen 4", "storage-nvme-gen4-2tb"),
    ("SSD Crucial BX500 480GB SATA 2.5", "storage-sata-ssd-480gb"),
    ('HD WD Red Plus, 8TB, 3.5", SATA - WD80EFPX', "storage-hdd-8tb"),
    ("HD Toshiba N300, 6TB, 7200 RPM, NAS, 3.5', SATA", "storage-hdd-6tb"),
])
def test_storage(title, model):
    assert cls(title, "storage").model_id == model


def test_nas_unit_and_external_drive_are_out_of_scope():
    assert cls("Storage Nas Asustor Lockerstor 4 Baias", "storage").status == "out_of_scope"
    assert cls("HD Externo Seagate 2TB USB 3.0", "storage").status == "out_of_scope"


@pytest.mark.parametrize("title,model,status", [
    ("Fonte Corsair RM1000x, 1000W, 80 Plus Gold, ATX 3.1, Full Modular", "psu-1000w-gold-atx3", "classified"),
    ("Fonte Gamer Atx 80 Plus Bronze Full 800wats Modular", "psu-800w-bronze", "classified"),
    ("Fonte C3Tech 500W 80 Plus White", "psu-500w-white", "out_of_scope"),
])
def test_psu(title, model, status):
    c = cls(title, "psu")
    assert (c.model_id, c.status) == (model, status)


@pytest.mark.parametrize("title,model", [
    ("Nobreak TS Shara UPS Senoidal Universal, 2200VA, 8 Tomadas", "ups-2200va-pure"),
    ("Nobreak SMS Net4+ 1500VA senoidal pura", "ups-1500va-pure"),
    ("Nobreak Intelbras 600VA Bivolt onda senoidal por aproximação", "ups-600va-approx"),
    ("Nobreak TS Shara UPS Compact XPro 1000 Universal", "ups-1000va-unknown"),
])
def test_ups(title, model):
    assert cls(title, "ups").model_id == model


def test_mobo_socket_chipset_and_slots():
    c = cls("Placa-Mãe ASUS TUF Gaming B650M-E, WIFI, AMD AM5, mATX, DDR5", "mobo",
            extra="Especificações: 4 x DIMM, Max. 192GB, DDR5")
    assert c.model_id == "mobo-am5-b650-matx"
    assert c.listing_specs == {"dimm_slots": 4, "ram_type": "DDR5"}
    assert cls("Placa Mãe Macrovip H61 Socket LGA 1155 Matx Ddr3", "mobo").model_specs["socket"] == "LGA1155"
    assert cls("Placa-Mãe Gigabyte B650I AORUS ULTRA Mini-ITX AM5", "mobo").listing_specs["dimm_slots"] == 2


def test_machines():
    c = cls("PC Gamer KaBuM! Intel Core i3-2120, Radeon RX 580, 8GB DDR3, SSD 240GB", "pc")
    assert c.model_id == "pc-prebuilt-rx-580"
    assert c.listing_specs["ram_gb"] == 8 and c.listing_specs["storage_gb"] == 240
    c = cls("Computador Completo Tob, Intel Core I7, Com SSD 240GB, Memória 8GB, Windows 10", "pc")
    assert c.listing_specs["ram_gb"] == 8
    c = cls("Usado Dell Precision T7920 Workstation 2x Xeon Gold 6148 128GB RAM RTX A5000 24GB", "pc")
    assert c.model_id == "pc-workstation-rtx-a5000"
    assert c.listing_specs["cores"] == 20 and c.listing_specs["ram_gb"] == 128
    c = cls("Mini PC GMKtec EVO-X2 Ryzen AI Max+ 395 128GB 2TB", "pc")
    assert c.listing_specs["machine_class"] == "mini_pc" and c.listing_specs["ram_gb"] == 128
    assert c.listing_specs["cores"] == 16


def test_macs_and_ai_desktops():
    c = cls("Mac Mini M4 Pro, 24gb Ram 512gb SSD", "pc")
    assert c.model_id == "mac-mini-m4-pro-24gb-512gb"
    assert c.model_specs["mac_kind"] == "mini"
    assert cls("Apple Mac Studio M5 Max 18/32GPU 36Gb RAM 512SSD", "pc").model_id == "mac-studio-m5-max-36gb-512gb"
    assert cls("Mini PC Nvidia Dgx Spark Gb10 Blackwell 128GB 4TB", "pc").model_id == "pc-ai-desktop-gb10"
    assert cls("Notebook Dell i7 16GB", "pc").status == "out_of_scope"


def test_pc_with_monitor_combo_is_not_a_bundle():
    c = cls("Computador Gamer I7 16GB RAM SSD 480GB RX 580 Monitor 24 Combo", "pc")
    assert c.status == "classified"


def test_search_noise_has_no_category():
    assert cls("Camiseta preta tamanho M").category is None
    assert cls("nobreak ts shara ups mini, 600va (não recarrega)").category == "ups"


def test_condition_from_title():
    assert infer_condition("RTX 3090 usada perfeita", "new") == "used"
    assert infer_condition("Placa recondicionada", "new") == "refurbished"
    assert infer_condition("RTX 5090 lacrada", "new") == "new"


def test_norm():
    assert norm("Placa de Vídeo, 16 GB (GDDR6)") == "placa de video 16gb gddr6"


def test_search_hint_never_makes_a_notebook_a_gpu():
    # Kabum search results for "rtx 5090" (focus-new, 2026-12-07)
    nb = "Computadores/Notebooks/Notebook Gamer"
    for title, sc in (("Asus Rog Zephyrus G16 Ultra 9 386h RTX 5080 OLED 16 SSD 1TB Ram 32gb", nb),
                      ("Razer Blade 16 Core Ultra 9 386h RTX 5090 OLED 16 SSD 2TB Ram 64gb", nb),
                      ("Notebook Gamer Acer Nitro V16, Intel Core 7 240H, 16GB RAM, SSD 512GB, RTX 5060", None),
                      ("Notebook Lenovo IdeaPad Slim 3 AMD Ryzen 5 7535HS, 8GB", None)):
        c = cls(title, hint="gpu", source_category=sc)
        assert (c.status, c.reason) == ("out_of_scope", "notebook"), title


def test_site_category_accessories_and_kits():
    c = cls("Hagibis Hub Usbc M2 SSD Mac Mini M4m4 Pro Dock Mc60", hint="pc",
            source_category="Periféricos/Cabos e Adaptadores/Hubs")
    assert (c.status, c.reason) == ("flagged", "accessory:site_category")
    c = cls("Processador AMD Ryzen 9 7900X, 4.7GHz (5.6GHz Max Turbo), Cache 76MB", hint="cpu",
            source_category="Hardware/Kit Hardware/Kit Upgrade")
    assert (c.status, c.reason) == ("flagged", "bundle:site_category")
    c = cls("SSD Kingston A400 480GB SATA para notebook e desktop", hint="storage")
    assert c.status == "classified" and c.category == "storage"
