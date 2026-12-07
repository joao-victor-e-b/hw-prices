"""Registry entry -> Source instance (``src.sources.<module>.SOURCE``)."""
from __future__ import annotations

import importlib

from .base import Source


def load_source(cfg: dict) -> Source | None:
    module = cfg.get("module")
    if not module:
        return None
    try:
        mod = importlib.import_module(f"src.sources.{module}")
    except ModuleNotFoundError:
        return None
    cls = getattr(mod, "SOURCE", None)
    return cls(cfg) if cls else None
