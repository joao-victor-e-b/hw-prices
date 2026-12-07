"""WhatsApp (CallMeBot) for the weekly report, ntfy for deal pings.

From S25: ``money()`` keeps a space after "R$" (CallMeBot's PHP eats "$" + a
digit), long text is packed into WhatsApp-sized messages, and every send
reports whether it was delivered so callers record only what went out. A
report batch WhatsApp didn't take is mirrored to ntfy, so it isn't lost.
"""
from __future__ import annotations

import re
import sys
import time
import urllib.parse

import requests

from . import config

_CALLMEBOT_URL = "https://api.callmebot.com/whatsapp.php"
_NTFY_BASE = "https://ntfy.sh"


def brl(value: float | None) -> str:
    if value is None:
        return "-"
    s = f"{value:,.2f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def money(value: float | None) -> str:
    """'R$ 4.399,90' (space after R$: see module doc). Whole reais drop ',00'."""
    if value is None:
        return "-"
    s = brl(value)
    return f"R$ {s[:-3] if s.endswith(',00') else s}"


def safe_text(text: str | None) -> str:
    return re.sub(r"\$(?=\d)", "$ ", text or "")


def pack(blocks: list[str], max_chars: int = 900) -> list[str]:
    """Join blocks into messages of at most ``max_chars`` (a block longer than
    that goes alone)."""
    out, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > max_chars:
            out.append(cur)
            cur = b
        else:
            cur = f"{cur}\n\n{b}" if cur else b
    if cur:
        out.append(cur)
    return out


def channels() -> list[str]:
    out = []
    if config.get("CALLMEBOT_PHONE") and config.get("CALLMEBOT_APIKEY"):
        out.append("whatsapp")
    if config.get("NTFY_TOPIC"):
        out.append("ntfy")
    return out


def send_whatsapp(message: str) -> bool:
    phone, key = config.get("CALLMEBOT_PHONE"), config.get("CALLMEBOT_APIKEY")
    if not phone or not key:
        print("[whatsapp] not configured", file=sys.stderr)
        return False
    url = _CALLMEBOT_URL + "?" + urllib.parse.urlencode(
        {"phone": phone, "text": message, "apikey": key})
    try:
        r = requests.get(url, timeout=30)
    except requests.RequestException as e:
        print(f"[whatsapp] {type(e).__name__}", file=sys.stderr)   # never the URL: it holds the key
        return False
    if r.status_code != 200:
        body = re.sub(r"\s+", " ", r.text or "")[:200]
        print(f"[whatsapp] HTTP {r.status_code}: {body!r}", file=sys.stderr)
        return False
    return True


def send_ntfy(message: str, title: str | None = None, click: str | None = None,
              tags: list[str] | None = None, priority: int = 3) -> bool:
    topic = config.get("NTFY_TOPIC")
    if not topic:
        print("[ntfy] not configured", file=sys.stderr)
        return False
    body = {"topic": topic, "message": message, "priority": priority}
    if title:
        body["title"] = title
    if click:
        body["click"] = click
    if tags:
        body["tags"] = tags
    try:
        r = requests.post(_NTFY_BASE, json=body, timeout=20)   # JSON publish: UTF-8 titles
    except requests.RequestException as e:
        print(f"[ntfy] {type(e).__name__}", file=sys.stderr)
        return False
    if r.status_code not in (200, 201):
        print(f"[ntfy] HTTP {r.status_code}", file=sys.stderr)
        return False
    return True


def send_report(blocks: list[str], max_chars: int = 900, pause_s: float = 4.0,
                sleep=time.sleep) -> dict:
    """Weekly report: WhatsApp batches, each mirrored to ntfy if WhatsApp failed."""
    msgs = pack(blocks, max_chars)
    wa_ok = nt_ok = 0
    for i, m in enumerate(msgs):
        if i:
            sleep(pause_s)
        if send_whatsapp(m):
            wa_ok += 1
        elif send_ntfy(m, title=f"Relatório hardware ({i + 1}/{len(msgs)})"):
            nt_ok += 1
    return {"messages": len(msgs), "whatsapp": wa_ok, "ntfy_fallback": nt_ok,
            "delivered": wa_ok + nt_ok == len(msgs)}


_COND = {"new": "novo", "used": "usado", "refurbished": "recondicionado"}


def format_deal(d) -> tuple[str, str]:
    """(title, body) of a deal ping."""
    raw, st = d.raw, d.stats
    where = " · ".join(x for x in (raw.seller, "/".join(y for y in (raw.city, raw.state) if y)) if x)
    if d.rule == "alert_below":
        why = f"abaixo do seu alvo {money(float(d.item['alert_below']))}"
    else:
        pct = (1 - d.price / st.median) * 100 if st.median else 0
        why = f"{pct:.0f}% abaixo da mediana de 30 dias ({money(st.median)}, {st.n_listings} anúncios)"
    lines = [
        safe_text(raw.title)[:160],
        f"{money(d.price)} à vista · {_COND.get(raw.condition, raw.condition)}"
        + (f" · frete {money(raw.shipping)}" if raw.shipping else ""),
        safe_text(where) if where else "",
        why,
        raw.url,
    ]
    return f"{d.item['name']}: {money(d.price)}", "\n".join(x for x in lines if x)


def send_deal(d) -> bool:
    title, body = format_deal(d)
    return send_ntfy(body, title=title, click=d.raw.url, tags=["moneybag"], priority=4)
