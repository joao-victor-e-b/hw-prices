"""Paths, secrets and the YAML config files.

Secrets come from environment variables; locally a gitignored ``.env`` at the
repo root fills in the ones not already set (in GitHub Actions they come from
repository secrets and no ``.env`` exists).
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO_ROOT / "config"
CATALOG_DIR = REPO_ROOT / "catalog"
DB_PATH = Path(os.environ.get("HW_DB_PATH", REPO_ROOT / "data" / "hw.db"))

ROLES = ("cloud", "pc")


def load_env(path: Path | None = None) -> None:
    """Populate os.environ from .env if present. The real environment wins."""
    env_path = path or (REPO_ROOT / ".env")
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def get(name: str, default: str | None = None) -> str | None:
    load_env()
    return os.environ.get(name) or default


def role(value: str | None = None) -> str:
    """Where this process runs: 'cloud' (GitHub Actions, default) or 'pc'."""
    raw = (value or get("HW_ROLE") or "cloud").strip().lower()
    if raw not in ROLES:
        raise ValueError(f"HW_ROLE / --role must be one of {ROLES}, not {raw!r}")
    return raw


def _yaml(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@lru_cache(maxsize=None)
def rules() -> dict:
    """config/rules.yaml: deal thresholds and report settings (one place)."""
    return _yaml(CONFIG_DIR / "rules.yaml")


def registry(include_disabled: bool = False) -> list[dict]:
    """config/registry.yaml sources; ``enabled: false`` ones dropped by default."""
    srcs = _yaml(CONFIG_DIR / "registry.yaml").get("sources") or []
    if include_disabled:
        return srcs
    return [s for s in srcs if s.get("enabled", True)]


def watchlist(path: Path | None = None) -> list[dict]:
    """config/watchlist.yaml entries (re-read every run: editable without code)."""
    return _yaml(path or CONFIG_DIR / "watchlist.yaml").get("items") or []
