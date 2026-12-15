"""WhatsApp (CallMeBot) for the weekly report, ntfy for deal pings.

From S25: ``money()`` keeps a space after "R$" (CallMeBot's PHP eats "$" + a
digit), long text is packed into WhatsApp-sized messages, and every send
reports whether it was delivered so callers record only what went out. A
report batch WhatsApp didn't take is mirrored to ntfy, titled with why
WhatsApp failed, so it isn't lost and the failure is seen.

CallMeBot (measured 2026-12-15): HTTP 200 with "Message queued" is delivered;
HTTP 208 with "Your Account is Paused ... send the word resume to your bot"
is not (the account stays paused until "resume" is sent on WhatsApp). The
body echoes the text sent, so its markers are counted net of the echo, and it
names the phone, so it is never logged as is.
"""
from __future__ import annotations

import html
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass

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


@dataclass
class Sent:
    """A WhatsApp send: truthy when CallMeBot took the message."""
    ok: bool
    reason: str = ""          # why not (Portuguese: it goes into ntfy titles)
    permanent: bool = False   # retrying the next message is pointless (paused, no key)

    def __bool__(self) -> bool:
        return self.ok


# (marker in the reply, reason, permanent). Checked in order, net of the echoed text.
_CMB_ERRORS = (
    ("paused", 'conta CallMeBot pausada: mande "resume" ao bot +34 623 78 95 80', True),
    ("apikey is invalid", "APIKey do CallMeBot inválida", True),
    ("invalid apikey", "APIKey do CallMeBot inválida", True),
    ("not allowed", "CallMeBot recusou (not allowed)", True),
    ("blocked", "CallMeBot bloqueou o envio", True),
    ("error", "CallMeBot respondeu com erro", False),
)


def _net_has(body: str, message: str, word: str) -> bool:
    """``word`` appears in the reply more often than in the echo of our text."""
    b = body.lower()
    echo = max(message.lower().count(word), html.escape(message).lower().count(word))
    return b.count(word) > echo


def _redacted_tail(body: str, message: str, n: int = 160) -> str:
    """The end of the reply (where CallMeBot says what happened), without tags,
    our text or long digit runs (the phone number)."""
    t = re.sub(r"<[^>]+>", " ", body or "")
    t = html.unescape(t)
    for m in (message, html.unescape(html.escape(message))):
        if m:
            t = t.replace(m, " ")
    t = re.sub(r"\d[\d\s-]{4,}\d", "<n>", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[-n:]


def classify_callmebot(status: int, body: str, message: str) -> Sent:
    """Read CallMeBot's reply: delivered only on HTTP 200 without an error marker."""
    for word, reason, permanent in _CMB_ERRORS:
        if _net_has(body or "", message, word):
            return Sent(False, reason, permanent)
    if status != 200:
        return Sent(False, f"CallMeBot HTTP {status}")
    return Sent(True)


def send_whatsapp(message: str) -> Sent:
    phone, key = config.get("CALLMEBOT_PHONE"), config.get("CALLMEBOT_APIKEY")
    if not phone or not key:
        print("[whatsapp] not configured", file=sys.stderr)
        return Sent(False, "WhatsApp não configurado", permanent=True)
    url = _CALLMEBOT_URL + "?" + urllib.parse.urlencode(
        {"phone": phone, "text": message, "apikey": key})
    try:
        r = requests.get(url, timeout=30)
    except requests.RequestException as e:
        print(f"[whatsapp] {type(e).__name__}", file=sys.stderr)   # never the URL: it holds the key
        return Sent(False, f"CallMeBot fora do ar ({type(e).__name__})")
    res = classify_callmebot(r.status_code, r.text or "", message)
    if not res:
        print(f"[whatsapp] NOT delivered: HTTP {r.status_code}: {res.reason} | "
              f"{_redacted_tail(r.text or '', message)!r}", file=sys.stderr)
    return res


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
    """Weekly report: WhatsApp batches; one WhatsApp didn't take goes to ntfy,
    titled with why. After a permanent failure (account paused, no key) the
    remaining batches go straight to ntfy."""
    msgs = pack(blocks, max_chars)
    wa_ok = nt_ok = 0
    error: Sent | None = None
    for i, m in enumerate(msgs):
        if i:
            sleep(pause_s)
        res = error if error is not None and error.permanent else send_whatsapp(m)
        if res:
            wa_ok += 1
            continue
        error = res
        title = f"Relatório hardware ({i + 1}/{len(msgs)}) · WhatsApp falhou: {res.reason}"
        if send_ntfy(m, title=title, tags=["warning"]):
            nt_ok += 1
    return {"messages": len(msgs), "whatsapp": wa_ok, "ntfy_fallback": nt_ok,
            "delivered": wa_ok + nt_ok == len(msgs),
            "whatsapp_error": error.reason if error is not None else None}


_COND = {"new": "novo", "used": "usado", "refurbished": "recondicionado"}


def format_deal(d) -> tuple[str, str]:
    """(title, body) of a deal ping."""
    raw, st = d.raw, d.stats
    where = " · ".join(x for x in (raw.seller, "/".join(y for y in (raw.city, raw.state) if y)) if x)
    if d.rule == "alert_below":
        why = f"abaixo do seu alvo {money(float(d.item['alert_below']))}"
    else:
        pct = (1 - d.price / st.median) * 100 if st.median else 0
        of = f" de {st.tier}" if st.tier and st.tier != "?" else ""
        why = f"{pct:.0f}% abaixo da mediana de 30 dias{of} ({money(st.median)}, {st.n_listings} anúncios)"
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
