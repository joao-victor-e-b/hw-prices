"""Listing title -> catalog model.

A pure function of the title (plus the site's category and spec text), so any
stored listing can be reclassified after the rules change
(``python -m src.run --reclassify``). Steps:

1. normalise the title (lowercase, no accents, punctuation to spaces);
2. flag what only *mentions* a model or isn't one whole unit (backplates,
   water blocks, cables, empty boxes, circuit boards of a UPS, "defeito", "para
   peças", "sem testar", lots of several units, kits of CPU + board + memory,
   barebones, UPSes without battery): status ``flagged`` with the reason, and
   the model it mentions kept in ``listing_specs['mentions']``;
3. decide the category: the noun the title leads with, else the category the
   scan asked for, else keywords;
4. run that category's parser. GPUs and CPUs are named models with spec
   tables (catalog/*.yaml); RAM, storage, PSUs, UPSes and motherboards become
   spec-defined models ("DDR5 2x32GB 6000", "NVMe Gen4 2TB"); complete
   machines get their CPU, GPU, RAM and storage parsed out.

Statuses: classified | ambiguous (a model, but a spec that tells variants
apart is missing: "RTX 5060 Ti" without 8/16 GB) | unclassified (no model;
the reason says why) | flagged | out_of_scope (notebook RAM, PSUs under
650 W, notebooks, external drives).
"""
from __future__ import annotations

import html
import re
import unicodedata
from functools import lru_cache

import yaml

from . import config
from .models import Classification, RawListing

# ---------------------------------------------------------------- normalise


def norm(text: str | None) -> str:
    t = html.unescape(text or "")
    t = re.sub(r"<[^>]+>", " ", t)
    t = unicodedata.normalize("NFKD", t)
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = t.replace("®", " ").replace("™", " ").replace("–", "-").replace("—", "-")
    t = re.sub(r"[,;|()\[\]{}\"'/:*!?]+", " ", t)
    t = re.sub(r"(?<=\d)\s+(?=gb\b|tb\b)", "", t)      # "16 gb" -> "16gb"
    return re.sub(r"\s+", " ", t).strip()


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


# ---------------------------------------------------------------- flags

_DEFECT = re.compile(
    r"\bdefeito|defeituos|para (?:retirada de )?pecas|retirada de pecas|\bnao liga\b|"
    r"\bsucata\b|queimad|nao funciona|sem funcionar|nao da video|\bsem video\b|"
    r"para conserto|no estado\b|\bavariad|\bartefat|\bp pecas\b|\bsem testar\b|\bnao testad|"
    r"\b(?:para|p) reparo\b")
_BOX = re.compile(r"caixa vazia|\b(?:somente|so|apenas) (?:a )?(?:caixa|embalagem)\b|"
                  r"\bsem a placa\b|\bsomente a caixa\b")
_BUNDLE = re.compile(r"\bkit upgrade\b|\bcombo\b|\+ ?placa[\s-]*mae|placa[\s-]*mae ?\+|"
                     r"\bkit (?:processador|placa)")
_ACCESSORY_ANYWHERE = re.compile(
    r"\bbackplate\b|\bwater ?block\b|\bwaterblock\b|\bbloco (?:de )?(?:agua|water)\b|"
    r"\briser\b|\b(?:para|p|compativel com|compativel)\s+(?:placa de video|rtx|gtx|rx|"
    r"ryzen|processador)\b")
_ACCESSORY_LEAD = re.compile(
    r"^(?:kit\s+)?(?:suporte|cabo|adaptador|extensor|cooler|ventoinha|fan|backplate|"
    r"water ?block|waterblock|bloco|riser|bracket|capa|case|gabinete|dissipador|pasta|"
    r"thermal|controladora|hub|dock|docking|leitor|enclosure|gaveta|bateria|bandeja|antena|"
    r"placa de captura|placa de rede|placa de som|placa controladora|placa snmp|caixa|embalagem|"
    r"manual|chave|licenca|parafuso|pad|led|fita|tela|monitor|teclado|mouse|headset|fone|"
    r"cadeira|mesa|filtro de linha|estabilizador|protetor|regua|carregador|pendrive|"
    r"cartao|módulo|modulo isolador|transformador|inversor|kit de ferramentas|"
    r"processador de alimentos|placa solar|painel|"
    r"placa (?:de |do |da |para |p )?(?:no-?break|ups|fonte|potencia|inversor|logica|principal|"
    r"eletronica|circuito|controle))\b")
# Several units in one listing ("kit com 5 processadores", "lote", "3 unid").
# RAM is left out: "2 unidades de 8GB" is a memory kit.
_LOT = re.compile(r"\blote\b|\bkit\s*(?:com\s*|de\s*)?\d+\s*(?:processadores|placas|ssds|hds|hdds|fontes|"
                  r"no-?breaks|gpus|unidades)\b|(?<![\w.])(?:[2-9]|\d{2})\s*(?:unid|unids|unidades)\b")


_SITE_ACCESSORY = re.compile(r"\bacessorios?\b|\bperifericos?\b|\bcabos e adaptadores\b")
_SITE_BUNDLE = re.compile(r"\bkit hardware\b|\bkit upgrade\b")
_SITE_NOTEBOOK = re.compile(r"\b(?:notebooks?|ultrabooks?|laptops?|tablets?|smartphones?|celulares?)\b")


def _flag(t: str, source_category: str | None) -> str | None:
    sc = norm(source_category)
    if sc and _SITE_ACCESSORY.search(sc):
        return "accessory:site_category"
    if sc and _SITE_BUNDLE.search(sc):
        return "bundle:site_category"     # a CPU title sold as CPU + board
    if _DEFECT.search(t):
        return "defect"
    if _BOX.search(t):
        return "box_only"
    m = _ACCESSORY_LEAD.search(t)
    if m:
        return f"accessory:{m.group(0).strip()}"
    m = _ACCESSORY_ANYWHERE.search(t)
    if m:
        return f"accessory:{m.group(0).strip()}"
    if _BUNDLE.search(t):
        return "bundle"
    return None


# Parts of a computer named together with a kit word: "kit xeon e5 2680 v4 +
# placa x99 + 16gb ddr4" is a bundle, not the CPU it starts with.
_JOIN = re.compile(r"\bkit\b|\bcombo\b|\+|\bcom\b|\bmais\b")
_C_MOBO = re.compile(r"placa[\s-]*mae|\bpl\.? ?mae\b|\bmotherboard\b")
_C_RAM = re.compile(r"(?<![\w.])\d{1,3}gb\s*(?:de\s*)?(?:ram|memoria|mem|ddr[345])\b|"
                    r"\b(?:memoria|mem|ddr[345])\s*(?:ram\s*)?(?:de\s*)?\d{1,3}gb\b")
_C_DISK = re.compile(r"\b(?:ssd|nvme|hd|hdd)\s*(?:de\s*)?\d+(?:\.\d+)?(?:gb|tb)\b|"
                     r"(?<![\w.])\d+(?:\.\d+)?(?:gb|tb)\s*(?:de\s*)?(?:ssd|nvme|hd|hdd)\b")


def parts_named(t: str) -> set[str]:
    """Which kinds of computer parts a title names (cpu, mobo, ram, disk, gpu)."""
    out = set()
    cpu = find_cpu(t)
    if cpu and not cpu["id"].endswith("000"):     # "ryzen 7000" names a family a board supports
        out.add("cpu")
    if _C_MOBO.search(t) or _CHIP_RE.search(t):
        out.add("mobo")
    if _C_RAM.search(t):
        out.add("ram")
    if _C_DISK.search(t):
        out.add("disk")
    if find_gpus(t, prefix_optional=False):
        out.add("gpu")
    return out


_INCOMPLETE = {
    "pc": re.compile(r"\bbarebone\b|\bs(?:em)? (?:memoria|ram)\b|\bsem (?:ssd|armazenamento)\b"),
    "ups": re.compile(r"\bs(?:em)? baterias?\b"),
}


# "4gb ddr3" on a GPU is its VRAM; "ddr4 64gb" on a board, the most it takes.
_NOT_A_PART = {"gpu": {"ram"}, "mobo": {"ram"}}
_COMPAT = re.compile(r"\bpara (?:processador(?:es)?|amd|intel|ryzen|core|xeon)\b|\bcompativel\b|\bcompatibilidade\b|\bsuporta\b|\bsuporte (?:a|para)\b")


def flag_whole_unit(t: str, cat: str | None) -> str | None:
    """Flags that depend on the category: lots, part bundles, incomplete units."""
    if cat != "ram":
        m = _LOT.search(t)
        if m:
            return "lot"
    if cat not in ("pc", None) and _JOIN.search(t):
        own = _COMPAT.split(t)[0]           # what follows "compatível com" is a list, not the kit
        if len(parts_named(own) - _NOT_A_PART.get(cat, set())) >= 2:
            return "bundle:parts"
    rx = _INCOMPLETE.get(cat or "")
    m = rx.search(t) if rx else None
    if m:
        return f"incomplete:{m.group(0).strip()}"
    return None


# ---------------------------------------------------------------- category

_LEAD = [
    ("mobo", r"placa[\s-]*mae|motherboard|mainboard"),
    ("gpu", r"placa (?:de )?video|gpu\b|vga\b"),
    ("cpu", r"processador\b|cpu (?:amd|intel)\b"),
    ("ram", r"(?:kit )?memoria|(?:kit )?pente|kit\s+(?:com\s+)?\d+\s*x?\s*(?:memorias?|pentes?)\b"),
    ("storage", r"ssd\b|hd\b|hdd\b|disco|nvme\b|m\.2\b"),
    ("psu", r"fonte\b"),
    ("ups", r"no-?break\b|ups\b"),
    ("pc", r"pc\b|computador|desktop|workstation|estacao de trabalho|mini ?pc|mac ?mini|"
           r"mac ?studio|cpu gamer|servidor|nvidia dgx|dgx|kit gamer|apple mac|"
           r"notebook|laptop|ultrabook|macbook|chromebook"),   # parse_pc: out of scope
]
_LEAD_RE = [(c, re.compile(r"^(?:novo |nova |usado |usada |seminovo |seminova |"
                           r"oferta |promocao |lacrado |lacrada )?(?:" + p + ")"))
            for c, p in _LEAD]
_KEYWORDS = [
    ("pc", re.compile(r"\bpc gamer\b|\bcomputador\b|\bworkstation\b|\bmini ?pc\b|\bmac ?mini\b|"
                      r"\bmac ?studio\b|\bdgx spark\b|\bdesktop\b|\bcpu gamer\b|\bnuc\b|"
                      r"\bthinkstation\b|\bprecision t?\d{4}\b|\bhp z\d")),
    ("mobo", re.compile(r"placa[\s-]*mae|motherboard")),
    ("ups", re.compile(r"\bno-?break\b")),
    ("psu", re.compile(r"\bfonte\b.*\b\d{3,4}\s*w\b|\bpsu\b")),
    ("gpu", re.compile(r"placa (?:de )?video|\b(?:rtx|gtx|geforce|radeon rx|rx)\s*\d{3,4}\b|"
                       r"\barc [ab]\d{3}\b|\brtx a\d{4}\b|\bquadro\b|\btesla [pvt]\d")),
    ("cpu", re.compile(r"\bprocessador\b|\bryzen\b|\bcore i[3579]\b|\bcore ultra\b|\bxeon\b|"
                       r"\bthreadripper\b|\bepyc\b")),
    ("ram", re.compile(r"\bmemoria\b|\bddr[345]\b")),
    ("storage", re.compile(r"\bssd\b|\bnvme\b|\bhdd\b|\bdisco rigido\b")),
]


def category_of(t: str, hint: str | None = None) -> str | None:
    for cat, rx in _LEAD_RE:
        if rx.search(t):
            return cat
    if hint:
        return hint
    for cat, rx in _KEYWORDS:
        if rx.search(t):
            return cat
    return None


# ---------------------------------------------------------------- catalog


@lru_cache(maxsize=None)
def _catalog_yaml(name: str) -> dict:
    with open(config.CATALOG_DIR / name, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


_GPU_PREFIXES = ["radeon ai pro", "radeon pro", "radeon r5", "radeon r7", "radeon hd", "rtx pro",
                 "arc pro", "quadro rtx", "quadro",
                 "tesla", "instinct", "nvidia", "rtx", "gtx", "gt", "rx", "arc"]
_SUFFIXES = r"(?:ti|super|xtx|xt|gre|ada|sff|d|x3d)"


def _tok_re(tokens: list[str]) -> str:
    return r"[\s-]*".join(re.escape(x) for x in tokens)


@lru_cache(maxsize=None)
def gpu_table() -> list[dict]:
    out = []
    for e in _catalog_yaml("gpu.yaml").get("gpus") or []:
        key = e["key"]
        prefix = next((p for p in _GPU_PREFIXES if key.startswith(p + " ")), None)
        core = key[len(prefix) + 1:] if prefix else key
        tail = rf"(?![\s-]*{_SUFFIXES}\b)(?![\w+])"
        p_req = rf"(?<![\w.]){_tok_re(prefix.split()) + r'[\s-]*' if prefix else ''}{_tok_re(core.split())}{tail}"
        p_opt = (rf"(?<![\w.])(?:{_tok_re(prefix.split())}[\s-]*)?{_tok_re(core.split())}{tail}"
                 if prefix and not e.get("prefix_required") else p_req)
        for alias in e.get("aliases") or []:
            p_alias = rf"(?<![\w.]){_tok_re(alias.split())}{tail}"
            p_req, p_opt = f"{p_req}|{p_alias}", f"{p_opt}|{p_alias}"
        out.append({**e, "slug": slug(key), "rx_req": re.compile(p_req),
                     "rx_opt": re.compile(p_opt), "ntok": len(key.split())})
    out.sort(key=lambda e: -e["ntok"])
    return out


@lru_cache(maxsize=None)
def cpu_specs() -> dict:
    return {k: tuple(v) for k, v in (_catalog_yaml("cpu.yaml").get("cpus") or {}).items()}


# ---------------------------------------------------------------- GPU

_GB = re.compile(r"(?<![\w.])(\d{1,3})gb\b")


def _gpu_bus(e: dict, vram: int) -> int | None:
    bus = e.get("bus")
    return bus.get(vram) if isinstance(bus, dict) else bus


def find_gpus(t: str, prefix_optional: bool) -> list[tuple[dict, re.Match]]:
    hits, spans = [], []
    for e in gpu_table():
        rx = e["rx_opt"] if prefix_optional else e["rx_req"]
        for m in rx.finditer(t):
            if any(m.start() < b and a < m.end() for a, b in spans):
                continue
            hits.append((e, m))
            spans.append((m.start(), m.end()))
    hits.sort(key=lambda h: h[1].start())
    return hits


_GB_NEAR = re.compile(r"(?<![\w.])(\d{1,3})\s?gb?\b")


def _vram_near(t: str, end: int, window: int = 30) -> int | None:
    m = _GB_NEAR.search(t[end:end + window])
    return int(m.group(1)) if m else None


def gpu_model(e: dict, vram: int) -> tuple[str, str, dict]:
    specs = {"brand": e["brand"], "chip": e["name"], "chip_id": e["slug"],
             "vram_gb": vram, "bus_bits": _gpu_bus(e, vram),
             "line": e.get("line", "consumer")}
    return f"gpu-{e['slug']}-{vram}gb", f"{e['name']} {vram}GB", specs


def parse_gpu(t: str, extra: str = "", prefix_optional: bool = True) -> Classification:
    hits = find_gpus(t, prefix_optional)
    if not hits:
        return Classification("unclassified", "gpu", reason="no_gpu_model")
    chips = {e["slug"] for e, _ in hits}
    if len(chips) > 1:
        return Classification("ambiguous", "gpu", reason="several_models:" + ",".join(sorted(chips)))
    e, m = hits[0]
    options = list(e["vram"])
    near = _vram_near(t, m.end())
    if near in options:
        vram = near
    elif len(options) == 1:
        vram = options[0]
    else:
        stated = {int(x) for x in _GB.findall(t)} & set(options)
        if len(stated) == 1:
            vram = stated.pop()
        else:
            why = f"vram_unlisted:{near}gb" if near else "vram_missing"
            return Classification("ambiguous", "gpu", reason=f"{why}:{e['slug']}",
                                  listing_specs={"chip_id": e["slug"]})
    mid, name, specs = gpu_model(e, vram)
    return Classification("classified", "gpu", mid, name, specs)


# ---------------------------------------------------------------- CPU

_RYZEN_AI_MAX = re.compile(r"ryzen\s*ai\s*max\+?\s*(?:pro\s*)?(\d{3})\b")
_RYZEN_AI = re.compile(r"ryzen\s*ai\s*([579])\s*(?:pro\s*)?(hx\s*)?(\d{3})\b")
_TR = re.compile(r"threadripper\s*(pro\s*)?(\d{4})\s?(wx|x)?(?![a-z0-9])")
_EPYC = re.compile(r"\bepyc\s*(\d{4}[a-z]?)\b")
_RYZEN = re.compile(r"\bryzen\s*(?:([3579])\s*)?(?:pro\s*)?(\d{4})\s?"
                    r"(x3d2|x3d|xt|x|gt|ge|g|f|hx|hs|h|u)?(?![a-z0-9])")
_CORE = re.compile(r"(?<![a-z0-9])(?:core\s*)?i([3579])[\s-]*(\d{4,5})\s?"
                   r"(ks|kf|k|f|te|t|s|hx|hk|h|u|p)?(?![a-z0-9])")
_LEGACY_CPU = re.compile(r"\b(pentium|celeron|athlon|sempron|phenom|fx)\s*(?:gold\s*|ii\s*x\d\s*|dual core\s*)?"
                         r"([a-z]?\d{3,4}[a-z]{0,2})\b")
_ULTRA = re.compile(r"\b(?:core\s*)?ultra\s*([579])\s*(\d{3})\s?(kf|k|f|hx|h|u|v)?(?![a-z0-9])")
_XEON = re.compile(r"\bxeon\s*(?:(e[357])[\s-]*(\d{4})[a-z]?(?:[\s-]*v(\d))?|"
                   r"(w)[\s-]*(\d{4,5}[a-z]?)|(bronze|silver|gold|platinum)\s*(\d{4}[a-z]?))")


def _ryzen_tier(num: str) -> str:
    d = num[1]
    return {"9": "9", "7": "7", "8": "7", "5": "5", "6": "5"}.get(d, "3")


def find_cpu(t: str) -> dict | None:
    """The first CPU named in ``t``: {id, name, socket, brand}."""
    m = _RYZEN_AI_MAX.search(t)
    if m:
        n = m.group(1)
        return {"id": f"ryzen-ai-max-{n}", "name": f"Ryzen AI Max+ {n}", "socket": "FP11 (soldered)", "brand": "AMD"}
    m = _RYZEN_AI.search(t)
    if m:
        tier, hx, n = m.group(1), m.group(2), m.group(3)
        return {"id": f"ryzen-ai-{tier}-{'hx-' if hx else ''}{n}",
                "name": f"Ryzen AI {tier} {'HX ' if hx else ''}{n}", "socket": "BGA", "brand": "AMD"}
    m = _TR.search(t)
    if m:
        pro, n, suf = m.group(1), m.group(2), (m.group(3) or "")
        if n[0] in "12":
            sock = "TR4"
        elif n[0] == "3":
            sock = "sWRX8" if suf == "wx" else "sTRX4"
        elif n[0] == "5":
            sock = "sWRX8"
        else:
            sock = "sTR5"
        label = "Threadripper PRO" if (pro or suf == "wx") else "Threadripper"
        return {"id": f"tr-{n}{suf}", "name": f"{label} {n}{suf.upper()}", "socket": sock, "brand": "AMD"}
    m = _EPYC.search(t)
    if m:
        n = m.group(1)
        sock = "SP5" if n[0] == "9" and len(n) >= 4 and n[3] in "45" else ("AM5" if n[0] == "4" else "SP3")
        return {"id": f"epyc-{n}", "name": f"EPYC {n.upper()}", "socket": sock, "brand": "AMD"}
    m = _RYZEN.search(t)
    if m:
        tier, n, suf = m.group(1), m.group(2), (m.group(3) or "")
        tier = tier or _ryzen_tier(n)
        if suf in ("h", "hs", "hx", "u"):
            sock = "BGA"
        else:
            sock = "AM5" if n[0] in "789" else "AM4"
        return {"id": f"ryzen-{n}{suf}", "name": f"Ryzen {tier} {n}{suf.upper()}", "socket": sock, "brand": "AMD"}
    m = _ULTRA.search(t)
    if m:
        tier, n, suf = m.group(1), m.group(2), (m.group(3) or "")
        sock = "BGA" if suf in ("h", "hx", "u", "v") else "LGA1851"
        return {"id": f"core-ultra-{tier}-{n}{suf}", "name": f"Core Ultra {tier} {n}{suf.upper()}",
                "socket": sock, "brand": "Intel"}
    m = _CORE.search(t)
    if m:
        tier, n, suf = m.group(1), m.group(2), (m.group(3) or "")
        gen = int(n[:2]) if len(n) == 5 else int(n[0])
        if suf in ("h", "hx", "hk", "u", "p"):
            sock = "BGA"
        elif gen >= 12:
            sock = "LGA1700"
        elif gen >= 10:
            sock = "LGA1200"
        elif gen >= 6:
            sock = "LGA1151"
        elif gen >= 4:
            sock = "LGA1150"
        else:
            sock = "LGA1155"
        return {"id": f"core-i{tier}-{n}{suf}", "name": f"Core i{tier}-{n}{suf.upper()}",
                "socket": sock, "brand": "Intel"}
    m = _XEON.search(t)
    if m:
        if m.group(1):
            fam, n, v = m.group(1), m.group(2), m.group(3)
            key = f"xeon-{fam}-{n}" + (f"-v{v}" if v else "")
            name = f"Xeon {fam.upper()}-{n}" + (f" v{v}" if v else "")
            if fam == "e5":
                sock = "LGA2011-3" if v in ("3", "4") else "LGA2011"
            else:
                sock = "LGA1151"
        elif m.group(4):
            n = m.group(5)
            key, name = f"xeon-w-{n}", f"Xeon W-{n.upper()}"
            sock = {"1": "LGA1200", "2": "LGA2066", "3": "LGA4189/3647"}.get(n[0], "?")
        else:
            lvl, n = m.group(6), m.group(7)
            key, name = f"xeon-{lvl}-{n}", f"Xeon {lvl.title()} {n.upper()}"
            sock = "LGA4189" if n[1] == "3" else "LGA3647"
        return {"id": key, "name": name, "socket": sock, "brand": "Intel"}
    m = _LEGACY_CPU.search(t)
    if m:
        fam, n = m.group(1), m.group(2)
        brand = "Intel" if fam in ("pentium", "celeron") else "AMD"
        sock = "AM4" if fam == "athlon" and n[0] == "3" else "legacy"
        return {"id": f"{fam}-{n}", "name": f"{fam.title()} {n.upper()}", "socket": sock, "brand": brand}
    return None


def cpu_model(c: dict) -> tuple[str, str, dict]:
    ct = cpu_specs().get(c["id"])
    specs = {"brand": c["brand"], "socket": c["socket"],
             "cores": ct[0] if ct else None, "threads": ct[1] if ct else None}
    return f"cpu-{c['id']}", c["name"], specs


def parse_cpu(t: str, extra: str = "") -> Classification:
    c = find_cpu(t)
    if not c:
        return Classification("unclassified", "cpu", reason="no_cpu_model")
    mid, name, specs = cpu_model(c)
    ls = {} if specs["cores"] else {"specs_missing": True}
    return Classification("classified", "cpu", mid, name, specs, ls)


# ---------------------------------------------------------------- RAM

_SODIMM = re.compile(r"\bso-?dimm\b|\bso dimm\b|\bnotebook\b|\blaptop\b|\blpddr|\bsodimm\b|\bmacbook\b")
_DDR = re.compile(r"\bddr([2345])\b|\bddr([2345])(?=\d)|\bd([45])\b(?= )|\bpc([2345])[\s-]?\d{4,5}|\bpc([2345])l?\b")
_KIT = re.compile(r"(?<![\w.])([1-8])\s*x\s*(\d{1,3})gb\b")
_KIT_ALT = re.compile(r"(?<![\w.])(\d{1,3})gb\s*x\s*([1-8])\b")
_SPEED = re.compile(r"(?<!\d)(\d{4})\s*(?:mhz|mt s|mts|mt\b)")
_SPEED_DDR = re.compile(r"\bddr[45][\s-](\d{4})\b")
_ECC = re.compile(r"\becc\b")
_REG = re.compile(r"\brdimm\b|\bregistered\b|\bregistrada\b|\breg\b|\blrdimm\b|\bserver\b|\bservidor\b")


def parse_ram(t: str, extra: str = "") -> Classification:
    if _SODIMM.search(t):
        return Classification("out_of_scope", "ram", reason="notebook_ram")
    m = _DDR.search(t)
    if not m:
        return Classification("ambiguous", "ram", reason="ram_type_missing")
    ddr = f"DDR{next(g for g in m.groups() if g)}"
    k = _KIT.search(t)
    if k:
        kit_n, mod = int(k.group(1)), int(k.group(2))
    else:
        k2 = _KIT_ALT.search(t)
        if k2:
            mod, kit_n = int(k2.group(1)), int(k2.group(2))
        else:
            gbs = [int(x) for x in _GB.findall(t)]
            if not gbs:
                return Classification("ambiguous", "ram", reason="capacity_missing")
            mod, kit_n = gbs[0], 1
            km = re.search(r"\bkit\s*(?:com\s*)?([2-8])\b", t)
            if km:
                kit_n = int(km.group(1))
                if mod % kit_n == 0:
                    mod = mod // kit_n
    sm = _SPEED.search(t) or _SPEED_DDR.search(t)
    speed = int(sm.group(1)) if sm and 800 <= int(sm.group(1)) <= 12000 else None
    reg = bool(_REG.search(t))
    ecc = reg or bool(_ECC.search(t))
    mid = f"ram-{ddr.lower()}-{kit_n}x{mod}gb" + (f"-{speed}" if speed else "")
    name = f"{ddr} {kit_n}x{mod}GB" + (f" {speed}" if speed else "")
    if ecc:
        mid += "-ecc"
        name += " ECC"
    if reg:
        mid += "-rdimm"
        name += " RDIMM"
    specs = {"ram_type": ddr, "kit_n": kit_n, "module_gb": mod, "total_gb": kit_n * mod,
             "speed": speed, "ecc": ecc, "registered": reg}
    return Classification("classified", "ram", mid, name, specs)


# ---------------------------------------------------------------- storage

_CAP = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(tb|gb)\b")
_GEN = re.compile(r"pcie\s*(?:gen\s*)?([345])(?:\.0)?|\bgen\s*([345])\b|\bpcie\s*([345])\.0")


def _cap_gb(m: re.Match) -> int:
    v = float(m.group(1))
    return int(round(v * 1000)) if m.group(2) == "tb" else int(v)


def _cap_label(gb: int) -> str:
    return f"{gb // 1000}tb" if gb >= 1000 and gb % 1000 == 0 else (
        f"{gb / 1000:g}tb" if gb >= 1000 else f"{gb}gb")


# Product line of an SSD ("kingston-nv3", "samsung-990-pro"), else its brand:
# the price tier the deal rule compares within (one capacity spans R$ 1.000
# QLC drives and R$ 3.000 flagships). First match wins; "{}" takes the group.
_LINE_RULES = [(lid, re.compile(rx)) for lid, rx in (
    ("kingston-fury-renegade-g5", r"\bfury renegade g5\b|\bsfyr2"),
    ("kingston-fury-renegade", r"\bfury renegade\b|\bsfyr"),
    ("kingston-kc3000", r"\bkc3000\b"),
    ("kingston-nv3", r"\bnv3\b|\bsnv3s"),
    ("kingston-nv2", r"\bnv2\b|\bsnv2s"),
    ("kingston-nv1", r"\bnv1\b|\bsnvs\b"),
    ("kingston-a2000", r"\ba2000\b"),
    ("kingston-{}", r"\b(dc\d{4}m?e?)\b"),
    ("adata-mars-980-pro", r"\bmars 980 pro\b"),
    ("adata-mars-970-plus", r"\bmars 970 plus\b"),
    ("adata-s70-blade", r"\bs70 ?blade\b|\bgammixs70b"),
    ("adata-legend-{}", r"\blegend (\d{3}(?: pro)?)\b"),
    ("adata-gammix-{}", r"\bgammix (s\d{2})\b"),
    ("adata-spectrix", r"\bspectrix\b"),
    ("samsung-9100-pro", r"\b9100 pro\b"),
    ("samsung-990-evo-plus", r"\b990 evo plus\b"),
    ("samsung-990-evo", r"\b990 evo\b"),
    ("samsung-990-pro", r"\b990 pro\b"),
    ("samsung-980-pro", r"\b980 pro\b"),
    ("samsung-970-evo-plus", r"\b970 evo plus\b"),
    ("samsung-970-evo", r"\b970 evo\b"),
    ("samsung-970-pro", r"\b970 pro\b"),
    ("samsung-980", r"\bsamsung\b.*\b980\b"),
    ("samsung-oem", r"\bpm9\d\d[a-z]?\b"),
    ("sandisk-optimus-gx-pro", r"\boptimus gx ?pro\b"),
    ("sandisk-optimus-gx", r"\boptimus gx\b"),
    ("sandisk-optimus-{}", r"\boptimus (\d{4})\b"),
    ("sandisk-optimus", r"\boptimus\b"),
    ("wd-sn{}", r"\bsn(\d{3,4}[xm]?)\b"),
    ("sandisk-extreme", r"\bsdssdx3n|^(?=.*\bsandisk\b).*\bextreme\b"),
    ("sandisk-plus", r"\bsandisk plus\b|\bsdssda3n"),
    ("wd-{}", r"\bwd_?\s*(black|blue|green|red)\b|\bwestern digital (black|blue|green|red)\b"),
    ("crucial-{}", r"^(?=.*(?:\bcrucial\b|\bct\d+[pt]\d)).*\b(t70[05]|t500|p310|p3 plus|p3|p5 plus|p5)\b"),
    ("patriot-{}", r"^(?=.*\bpatriot\b).*\b(p[34]\d0(?: lite)?|vp4300(?: lite)?|viper)\b"),
    ("corsair-{}", r"\b(mp[5-7]00(?: (?:pro|elite|core|mini|micro|gs))?(?: (?:lpx|nh|xt))?)\b"),
    ("lexar-{}", r"\b(n[mq]\d{3,4}(?: pro)?)\b"),
    ("netac-{}", r"^(?=.*\bnetac\b).*\b(nv\d{4}|n\d{3,4})\b"),
    ("husky-thunderboost", r"\bthunderboost\b"),
    ("msi-spatium-{}", r"\bspatium (m\d{3})\b"),
    ("seagate-firecuda-{}", r"\bfirecuda (\d{3})\b"),
    ("hiksemi-{}", r"\bhiksemi (wave(?: pro)?|future|dagger)\b"),
)]
_LINE_BRAND = re.compile(
    r"\b(kingston|samsung|western digital|wd|sandisk|crucial|adata|xpg|corsair|lexar|kioxia|team ?group|"
    r"netac|seagate|msi|patriot|gigabyte|hiksemi|hikvision|husky|rise ?mode|redragon|mancer|pichau|"
    r"kingspec|fanxiang|keepdata|macrovip|ceamere|cusu|ediloca|pcyes|oscoo|winmemory|apacer|micron|"
    r"sk ?hynix|solidigm|pny|dale7|hawking|nyvo|knup|kootion|movespeed|bestmemory|magix|westgatte|"
    r"netcore|kingdian|goldenfir|multilaser|lenovo|dell)\b")
_BRAND_IDS = {"western digital": "wd", "xpg": "adata", "teamgroup": "team-group", "skhynix": "sk-hynix",
              "risemode": "rise-mode"}


def storage_line(t: str) -> str | None:
    for lid, rx in _LINE_RULES:
        m = rx.search(t)
        if m:
            g = next((x for x in m.groups() if x), None) if m.groups() else None
            return slug(lid.format(g)) if "{}" in lid else lid
    b = _LINE_BRAND.search(t)
    if b:
        key = b.group(1)
        return _BRAND_IDS.get(key) or _BRAND_IDS.get(key.replace(" ", "")) or slug(key)
    return None


def parse_storage(t: str, extra: str = "") -> Classification:
    if re.search(r"^storage\b|\bbaias\b|\bledger\b|\bnas\b.*\b(?:celeron|atom|ryzen|intel|torre)\b", t):
        return Classification("out_of_scope", "storage", reason="nas_or_enclosure")
    if re.search(r"\bexterno\b|\bportatil\b|\bexternal\b|\busb\b(?!.*\bnvme\b)", t):
        return Classification("out_of_scope", "storage", reason="external_drive")
    is_ssd = bool(re.search(r"\bssd\b|\bnvme\b|\bm\.2\b", t))
    nvme = bool(re.search(r"\bnvme\b|\bpcie\b", t))
    if is_ssd and nvme:
        kind = "nvme"
    elif is_ssd:
        kind = "sata-ssd"
    elif re.search(r"\bhd\b|\bhdd\b|disco rigido|\brpm\b|3\.5", t):
        kind = "hdd"
    else:
        return Classification("unclassified", "storage", reason="storage_kind_missing")
    caps = [m for m in _CAP.finditer(t)]
    if not caps:
        return Classification("ambiguous", "storage", reason="capacity_missing")
    gb = _cap_gb(caps[0])
    gen = None
    if kind == "nvme":
        g = _GEN.search(t)
        gen = int(next(x for x in g.groups() if x)) if g else None
    label = _cap_label(gb)
    names = {"nvme": "NVMe", "sata-ssd": "SSD SATA", "hdd": "HD"}
    mid = f"storage-{kind}" + (f"-gen{gen}" if gen else "") + f"-{label}"
    name = names[kind] + (f" Gen{gen}" if gen else "") + f" {label.upper()}"
    specs = {"interface": kind, "pcie_gen": gen, "capacity_gb": gb}
    ls = {"line": storage_line(t)} if kind != "hdd" else {}
    return Classification("classified", "storage", mid, name, specs, {k: v for k, v in ls.items() if v})


# ---------------------------------------------------------------- PSU

_WATTS = re.compile(r"(?<![\w.])(\d{3,4})\s*(?:w|watts?|wats|wts)\b")
_RATING = re.compile(r"80\s*\+?\s*plus\s*(white|bronze|silver|gold|platinum|titanium)?|"
                     r"\b(bronze|gold|platinum|titanium)\b")
_ATX3 = re.compile(r"\batx\s*3(?:\.[01])?\b|\bpcie\s*5\.[01]\b|\b12vhpwr\b|\b12v[\s-]*2x6\b")


def parse_psu(t: str, extra: str = "") -> Classification:
    if re.search(r"\bcarregador\b|\bnotebook\b|\bchromebook\b|\bhot swap\b|\bservidor\b|\bserver\b|"
                 r"\bnexus\b|\bpoweredge\b|\bproliant\b", t):
        return Classification("out_of_scope", "psu", reason="not_a_desktop_psu")
    m = _WATTS.search(t)
    if not m or not 150 <= int(m.group(1)) <= 3000:
        return Classification("ambiguous", "psu", reason="watts_missing")
    w = int(m.group(1))
    r = _RATING.search(t)
    rating = None
    if r:
        rating = (r.group(1) or r.group(2) or "white").lower()
    atx3 = bool(_ATX3.search(t))
    specs = {"watts": w, "rating": rating, "atx3": atx3,
             "modular": bool(re.search(r"modular", t))}
    mid = f"psu-{w}w" + (f"-{rating}" if rating else "") + ("-atx3" if atx3 else "")
    name = f"Fonte {w}W" + (f" 80 Plus {rating.title()}" if rating else "") + (" ATX 3.x" if atx3 else "")
    min_w = int((config.rules().get("scope") or {}).get("psu_min_watts", 650))
    if w < min_w:
        return Classification("out_of_scope", "psu", mid, name, specs, reason=f"under_{min_w}w")
    return Classification("classified", "psu", mid, name, specs)


# ---------------------------------------------------------------- UPS

_VA = re.compile(r"(?<![\w.])(\d{3,5})\s*va\b")
_KVA = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*kva\b")
_APPROX = re.compile(r"aproximad|pseudo|semi[\s-]*senoid|\bpwm\b|quadrada|retangular|stepped|"
                     r"simulated|simulada|senoidal por aprox")
_PURE = re.compile(r"senoidal pura|onda pura|true sine|pure sine|senoidal real|"
                   r"\bonline\b|dupla conversao|\bsenoidal\b|\bsenoide\b")


def parse_ups(t: str, extra: str = "") -> Classification:
    if re.search(r"\bmini ?no-?break\b|\bdc\b.*\b\d{1,3}\s*w\b|\bpoe\b", t):
        return Classification("out_of_scope", "ups", reason="dc_mini_ups")
    if re.search(r"\bportao\b|\bportoes\b|\bgate\b|\bmotor\b", t):
        return Classification("out_of_scope", "ups", reason="gate_opener_ups")
    m = _VA.search(t)
    va = int(m.group(1)) if m else None
    ls = {}
    if va is None:
        k = _KVA.search(t)
        va = int(float(k.group(1)) * 1000) if k else None
    if va is None:          # TS Shara & co. name the VA in the model ("XPro 1000", "Senoidal 2200")
        nm = re.search(r"(?<![\w.])(600|700|720|800|1000|1200|1400|1500|2000|2200|3000|3200)(?![\w.])", t)
        if nm:
            va = int(nm.group(1))
            ls["va_from_model_name"] = True
    if not va:
        return Classification("ambiguous", "ups", reason="va_missing")
    if _APPROX.search(t):
        wave = "approx"
    elif _PURE.search(t):
        wave = "pure"
    else:
        wave = "unknown"
    online = bool(re.search(r"\bonline\b|dupla conversao", t))
    labels = {"pure": "senoidal pura", "approx": "senoidal aproximada", "unknown": "onda ?"}
    specs = {"va": va, "waveform": wave, "online": online}
    return Classification("classified", "ups", f"ups-{va}va-{wave}",
                          f"Nobreak {va}VA {labels[wave]}", specs, ls)


# ---------------------------------------------------------------- motherboard

_SOCKET = re.compile(r"\b(am4|am5|am3\+?|str5|swrx8|strx4|tr4|swrx9|sp3|sp5)\b|"
                     r"\b(?:lga|socket|soquete)[\s-]*(1700|1851|1200|1151|1150|1155|1156|775|2066|"
                     r"2011[\s-]*3|2011|3647|4677|4189)\b|\b(1155|1156|1150|775)p?\b")
_CHIPSETS = ["a320", "a520", "a620", "b350", "b450", "b550", "b650e", "b650", "b840", "b850",
             "x370", "x470", "x570", "x670e", "x670", "x870e", "x870", "h610", "b660", "b760",
             "h670", "h770", "z690", "z790", "h810", "b860", "z890", "w680", "w790", "c621",
             "c422", "x299", "x99", "trx40", "trx50", "wrx80", "wrx90", "h510", "b560", "z590",
             "h410", "b460", "z490", "h310", "b360", "z390", "b365", "h110", "b250", "z370",
             "h61", "h81", "b75", "b85", "h97", "z97", "h55", "hm55", "h67", "z77", "g41", "g31",
             "x79", "a68", "a88", "x58"]
_CHIP_RE = re.compile(r"(?<![a-z0-9])(" + "|".join(_CHIPSETS) + r")(m|i)?(?![0-9])")
_CHIP_SOCKET = {
    **{c: "AM4" for c in ("a320", "a520", "b350", "b450", "b550", "x370", "x470", "x570")},
    **{c: "AM5" for c in ("a620", "b650", "b650e", "b840", "b850", "x670", "x670e", "x870", "x870e")},
    **{c: "LGA1700" for c in ("h610", "b660", "b760", "h670", "h770", "z690", "z790", "w680")},
    **{c: "LGA1851" for c in ("h810", "b860", "z890")},
    **{c: "LGA1200" for c in ("h410", "b460", "z490", "h510", "b560", "z590")},
    **{c: "LGA1151" for c in ("h310", "b360", "z390", "b365", "h110", "b250", "z370")},
    "x299": "LGA2066", "c422": "LGA2066", "x99": "LGA2011-3", "c621": "LGA3647",
    "w790": "LGA4677", "trx40": "sTRX4", "trx50": "sTR5", "wrx80": "sWRX8", "wrx90": "sTR5",
    **{c: "LGA1155" for c in ("h61", "b75", "h67", "z77")},
    **{c: "LGA1150" for c in ("h81", "b85", "h97", "z97")},
    **{c: "LGA1156" for c in ("h55", "hm55")}, **{c: "LGA775" for c in ("g41", "g31")},
    "x79": "LGA2011", "x58": "LGA1366",
}
_FF = [("e-atx", r"\be-?atx\b|\beatx\b"), ("mini-itx", r"\bmini[\s-]*itx\b|\bitx\b"),
       ("matx", r"\bm-?atx\b|\bmicro[\s-]*atx\b|\bmicroatx\b"), ("atx", r"\batx\b")]
# Memory slots, only when tied to a memory word (a board also has M.2 and PCIe slots).
_MEMWORD = r"(?:de\s*)?(?:memoria|ram|ddr[45]|u?dimm)"
_SLOTS = re.compile(r"\b([248]|dois|quatro|oito)\s*x?\s*(?:slots?|soquetes?)\s*" + _MEMWORD + r"\b|"
                    r"\b([248])\s*x\s*(?:ddr[45]\s*)?u?dimms?\b|\b([248])\s*x\s*ddr[45]\b|"
                    r"\bddr[45]\s*x\s*([248])\b|\bslots? de memoria\s*([248])\b|\b([248])\s*u?dimms?\b")
_WORDS = {"dois": 2, "quatro": 4, "oito": 8}


def parse_mobo(t: str, extra: str = "") -> Classification:
    sm = _SOCKET.search(t)
    socket = None
    if sm:
        socket = (sm.group(1) or "").upper().rstrip("+") or \
            f"LGA{re.sub(r'[^0-9]', '', sm.group(2) or sm.group(3))}"
        socket = {"STR5": "sTR5", "SWRX8": "sWRX8", "STRX4": "sTRX4", "LGA20113": "LGA2011-3"}.get(socket, socket)
    cm = _CHIP_RE.search(t)
    chipset = cm.group(1) if cm else None
    if not socket and chipset:
        socket = _CHIP_SOCKET.get(chipset)
    if not socket and not chipset:
        return Classification("unclassified", "mobo", reason="socket_and_chipset_missing")
    ff = next((f for f, rx in _FF if re.search(rx, t)), None)
    if not ff and cm and cm.group(2):
        ff = "matx" if cm.group(2) == "m" else "mini-itx"
    ddr = re.search(r"\bddr([45])\b", t)
    slots = None
    for src in (t, extra):
        s = _SLOTS.search(src or "")
        if s:
            g = next(x for x in s.groups() if x)
            slots = _WORDS.get(g) or int(g)
            break
    if slots is None and ff == "mini-itx":
        slots = 2
    ff_label = {"e-atx": "E-ATX", "mini-itx": "Mini-ITX", "matx": "mATX", "atx": "ATX"}
    mid = f"mobo-{slug(socket or 'x')}-{chipset or 'x'}-{ff or 'x'}"
    name = " ".join(x for x in (socket, (chipset or "").upper(), ff_label.get(ff or "", "")) if x)
    specs = {"socket": socket, "chipset": chipset, "form_factor": ff}
    ls = {"dimm_slots": slots, "ram_type": f"DDR{ddr.group(1)}" if ddr else None}
    return Classification("classified", "mobo", mid, name, specs, ls)


# ---------------------------------------------------------------- machines

_NOTEBOOK = re.compile(r"\bnotebook\b|\blaptop\b|\bmacbook\b|\bchromebook\b|\bultrabook\b|\bimac\b|\btablet\b")
_MAC = re.compile(r"\bmac\s*(mini|studio|pro)\b")
_MCHIP = re.compile(r"\bm([1-5])(?:\s*(pro|max|ultra))?\b")
_RAM_GB = [re.compile(r"(?<![\w.])(\d{1,3})gb\s*(?:de\s*)?(?:ram|memoria|ddr[345]|unificada|unified|lpddr5x?)\b"),
           re.compile(r"\b(?:ram|memoria)\s*(?:unificada\s*)?(?:de\s*)?(\d{1,3})gb\b"),
           re.compile(r"(?<![\w.])(\d{1,3})gb\s*\d{4}\s*mhz")]
_DISK = [re.compile(r"\b(?:ssd|nvme|m\.2|hd|hdd)\s*(?:nvme\s*)?(?:de\s*)?(\d+(?:\.\d+)?)\s*(tb|gb)\b"),
         re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(tb|gb)\s*(?:de\s*)?(?:ssd|nvme|m\.2|hd|hdd|armazenamento)\b"),
         re.compile(r"(?<![\w.])(\d{3,4})()\s*(?:ssd|nvme)\b")]
_STORAGE_BEFORE = re.compile(r"(?:ssd|nvme|m\.2|hd|hdd)\s*(?:nvme\s*)?(?:de\s*)?$")


_PAIR_BEFORE = re.compile(r"(?<![\w.])(\d{1,2})\s*gb\s*/?\s*$")   # norm() turns "/" into a space


def _ram_gb(t: str) -> int | None:
    """The machine's RAM: the earliest GB value tied to ram/memória/DDR that
    isn't a disk size ("SSD 240GB, Memória 8GB" -> 8)."""
    cands = []
    for rx in _RAM_GB:
        for m in rx.finditer(t):
            if _STORAGE_BEFORE.search(t[max(0, m.start() - 14):m.start()]):
                continue
            v = int(m.group(1))
            prev = _PAIR_BEFORE.search(t[max(0, m.start() - 10):m.start()]) if m.start(1) == m.start() else None
            if prev and v >= 128 and int(prev.group(1)) <= 32:
                continue           # "16gb/256gb ddr5": the disk of a RAM/disk pair
            if 1 <= v <= 512:
                cands.append((m.start(), v))
    return min(cands)[1] if cands else None
_CORES = re.compile(r"(?<![\w.])(\d{1,3})\s*(?:nucleos|cores|core|nucleo)\b")


def _machine_class(t: str) -> str:
    if re.search(r"\bdgx\s*spark\b|\bgb10\b|\bascent gx10\b", t):
        return "ai_desktop"
    if _MAC.search(t):
        return "mac"
    if re.search(r"\bworkstation\b|estacao de trabalho|\bprecision\b|\bthinkstation\b|"
                 r"\bhp z\s?\d|\bz[2468]\s?g\d\b|\bz[468]40\b|\bservidor\b|\bserver\b|\bpoweredge\b", t):
        return "workstation"
    if re.search(r"\bmini ?pc\b|\bnuc\b|\bminipc\b|\bbeelink\b|\bminisforum\b|\bgmktec\b|"
                 r"ryzen ai max|\bmini computador\b|\bcomputador mini\b", t):
        return "mini_pc"
    if re.search(r"\ball[\s-]*in[\s-]*one\b|\btudo em um\b", t) and not re.search(r"water|cooler", t):
        return "all_in_one"
    return "prebuilt"


def _first(rxs, t):
    for rx in rxs:
        m = rx.search(t)
        if m:
            return m
    return None


def parse_mac(t: str, cls: str) -> Classification:
    kind = _MAC.search(t).group(1)
    chip = _MCHIP.search(t)
    if not chip:
        return Classification("ambiguous", "pc", reason="mac_chip_missing",
                              listing_specs={"machine_class": "mac"})
    chip_name = f"M{chip.group(1)}" + (f" {chip.group(2).title()}" if chip.group(2) else "")
    dm = _first(_DISK, t)
    ram = _ram_gb(t)
    disk = _cap_gb(dm) if dm else None
    if ram is None or disk is None:      # "16gb 512gb": the smaller is the memory
        gbs = sorted({_cap_gb(m) for m in _CAP.finditer(t)})
        if ram is None and gbs and gbs[0] <= 192:
            ram = gbs[0]
        if disk is None and len(gbs) > 1:
            disk = gbs[-1]
    mid = f"mac-{kind}-{slug(chip_name)}" + (f"-{ram}gb" if ram else "") + (f"-{_cap_label(disk)}" if disk else "")
    name = f"Mac {kind} {chip_name}" + (f" {ram}GB" if ram else "") + (f"/{_cap_label(disk).upper()}" if disk else "")
    specs = {"machine_class": "mac", "mac_kind": kind, "chip": chip_name, "ram_gb": ram,
             "unified_memory": True, "storage_gb": disk}
    return Classification("classified", "pc", mid, name, specs)


def parse_pc(t: str, extra: str = "") -> Classification:
    if _NOTEBOOK.search(t):
        return Classification("out_of_scope", "pc", reason="notebook")
    cls = _machine_class(t)
    if cls == "mac":
        return parse_mac(t, cls)
    if cls == "ai_desktop":
        specs = {"machine_class": "ai_desktop", "chip": "NVIDIA GB10", "ram_gb": 128,
                 "unified_memory": True}
        return Classification("classified", "pc", "pc-ai-desktop-gb10", "NVIDIA DGX Spark / GB10 (128GB)", specs)
    ls: dict = {"machine_class": cls}
    cpu = find_cpu(t)
    if cpu:
        cid, cname, cspecs = cpu_model(cpu)
        ls.update({"cpu": cid, "cpu_name": cname, "cores": cspecs["cores"], "threads": cspecs["threads"]})
    cm = _CORES.search(t)
    if cm and not ls.get("cores"):
        ls["cores"] = int(cm.group(1))
    gpus = find_gpus(t, prefix_optional=False)
    gpu_label = "sem GPU dedicada"
    gpu_slug = "igpu"
    if gpus:
        e, m = gpus[0]
        near = _vram_near(t, m.end(), 12)
        vram = near if near in e["vram"] else (e["vram"][0] if len(e["vram"]) == 1 else None)
        ls.update({"gpu_chip": e["slug"], "gpu_name": e["name"], "vram_gb": vram,
                   "gpu": gpu_model(e, vram)[0] if vram else None})
        gpu_label, gpu_slug = e["name"], e["slug"]
        if len(gpus) > 1:
            ls["gpu_count"] = len(gpus)
    ram = _ram_gb(t)
    if ram:
        ls["ram_gb"] = ram
    elif cls == "mini_pc":     # "mini pc 16gb 512gb": the smaller is the memory; a lone 128gb is the disk
        caps = sorted({_cap_gb(m) for m in _CAP.finditer(t)})
        if caps and caps[0] <= (128 if len(caps) >= 2 else 64):
            ls["ram_gb"] = caps[0]
    if _RYZEN_AI_MAX.search(t) or re.search(r"\bunificada\b|\bunified\b", t):
        ls["unified_memory"] = True
    dm = _first(_DISK, t)
    if dm:
        ls["storage_gb"] = _cap_gb(dm)
    labels = {"prebuilt": "PC", "workstation": "Workstation", "mini_pc": "Mini PC",
              "all_in_one": "All-in-one"}
    mid = f"pc-{cls.replace('_', '-')}-{gpu_slug}"
    name = f"{labels.get(cls, cls)} · {gpu_label}"
    return Classification("classified", "pc", mid, name, {"machine_class": cls}, ls)


# ---------------------------------------------------------------- entry point

_PARSERS = {"gpu": parse_gpu, "cpu": parse_cpu, "ram": parse_ram, "storage": parse_storage,
            "psu": parse_psu, "ups": parse_ups, "mobo": parse_mobo, "pc": parse_pc}

_COND_USED = re.compile(r"\busad[oa]s?\b|\bseminov[oa]s?\b|\bsemi[\s-]novo\b|\bpouco us")
_COND_REFURB = re.compile(r"\brecondicionad|\brefurbished\b|\brefurb\b|\bopen ?box\b|\bvitrine\b")


def infer_condition(title: str, default: str) -> str:
    t = norm(title)
    if _COND_REFURB.search(t):
        return "refurbished"
    if _COND_USED.search(t):
        return "used"
    return default


def classify(raw: RawListing) -> Classification:
    t = norm(raw.title)
    extra = norm(raw.extra_text)[:4000] if raw.extra_text else ""
    cat = category_of(t, raw.category_hint)
    if cat in ("gpu", "cpu", "pc", "mobo", None) and (
            _SITE_NOTEBOOK.search(norm(raw.source_category)) or _NOTEBOOK.search(t)):
        # a search hint never makes a notebook a GPU/CPU ("Razer Blade 16 ... RTX 5090")
        return Classification("out_of_scope", "pc", reason="notebook")
    flag = _flag(t, raw.source_category)
    if flag == "bundle" and cat == "pc":
        flag = None              # "PC + monitor combo" is still a complete computer
    flag = flag or flag_whole_unit(t, cat)
    if flag:
        c = Classification("flagged", cat, reason=flag)
        if cat in _PARSERS:
            inner = _PARSERS[cat](t, extra)
            if inner.model_id:
                c.listing_specs["mentions"] = inner.model_id
        return c
    if cat is None:
        return Classification("unclassified", None, reason="no_category")
    if cat == "gpu":
        return parse_gpu(t, extra, prefix_optional=True)
    return _PARSERS[cat](t, extra)
