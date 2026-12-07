"""Polite HTTP: one shared session, one request at a time per host.

Every request goes through ``fetch``: it waits until the host's last request
is ``gap`` seconds (± jitter) old, and turns bot walls into ``Blocked`` so the
run logs the source as blocked rather than as an error. Nothing here solves a
captcha, logs in or tries to get round a wall: a blocked source stays blocked.
"""
from __future__ import annotations

import random
import time
from typing import Callable
from urllib.parse import urlparse

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

# Markers of a bot wall / challenge page (checked on small pages only).
_WALL_MARKERS = ("just a moment", "cf-chl", "captcha", "account-verification",
                 "are you a human", "access denied")


class Blocked(Exception):
    """The site answered with a bot wall (403/429/503 or a challenge page)."""


class Pacer:
    def __init__(self, gap: float = 5.0, jitter: float = 0.3,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.gap, self.jitter, self.sleep, self.clock = gap, jitter, sleep, clock
        self._last: dict[str, float] = {}

    def wait(self, host: str, gap: float | None = None) -> None:
        g = self.gap if gap is None else gap
        last = self._last.get(host)
        if last is not None and g > 0:
            target = g * random.uniform(1 - self.jitter, 1 + self.jitter)
            remaining = target - (self.clock() - last)
            if remaining > 0:
                self.sleep(remaining)
        self._last[host] = self.clock()


PACER = Pacer()


def session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    })
    return s


def check_wall(r: requests.Response) -> None:
    if r.status_code in (403, 429, 503):
        raise Blocked(f"HTTP {r.status_code} from {urlparse(r.url).netloc}")
    if "account-verification" in r.url or "/captcha" in r.url:
        raise Blocked(f"redirected to a verification wall: {r.url[:120]}")
    ctype = r.headers.get("content-type", "")
    if "html" in ctype and len(r.content) < 20000:
        low = r.text.lower()
        for m in _WALL_MARKERS:
            if m in low:
                raise Blocked(f"challenge page ({m!r}) from {urlparse(r.url).netloc}")


def fetch(sess: requests.Session, url: str, method: str = "GET",
          gap: float | None = None, timeout: float = 30, **kw) -> requests.Response:
    """Paced request; raises Blocked on a wall, HTTPError on other failures."""
    PACER.wait(urlparse(url).netloc, gap)
    r = sess.request(method, url, timeout=timeout, **kw)
    check_wall(r)
    r.raise_for_status()
    return r
