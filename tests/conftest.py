"""Test isolation: no network pacing waits, no real channels, a tmp DB."""
from pathlib import Path

import pytest

from src import config, http

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch):
    monkeypatch.setattr(http, "PACER", http.Pacer(gap=0, sleep=lambda s: None))


@pytest.fixture(autouse=True)
def _no_real_channels(monkeypatch):
    """No test can reach CallMeBot or ntfy with the real secrets from .env."""
    for name in ("CALLMEBOT_PHONE", "CALLMEBOT_APIKEY", "NTFY_TOPIC"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("HW_ROLE", "")


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "hw.db")


@pytest.fixture
def fixture_text():
    def _read(name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")
    return _read
