"""Pytest-Einstieg für den Netzwerk-Wächter gegen Anthropic-Aufrufe (Logik in tests/network_guard.py, Plan 12.10)."""

from __future__ import annotations

import os

import pytest

from scout_research.agent import spend
from tests import network_guard  # noqa: F401  (Import installiert den Wächter)

pytest_plugins = ["pytester"]

REAL_LEDGER_DIR = spend.ledger_dir
"""Die echte Funktion `spend.ledger_dir` (vor der Umleitung durch `_isolated_ledger_dir`), nur für Tests der Funktion selbst."""

_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
FAKE_API_KEY = "sk-ant-FAKE-test-guard-0000"


def pytest_configure(config):
    """Umgebung der Sitzung festlegen: keine Proxys/Base-URL (Host-Abgleich trifft die echte API), Fake-Schlüssel."""
    for name in _PROXY_VARS:
        os.environ.pop(name, None)
        os.environ.pop(name.lower(), None)
    os.environ.pop("ANTHROPIC_BASE_URL", None)
    os.environ["ANTHROPIC_API_KEY"] = FAKE_API_KEY


def pytest_sessionfinish(session, exitstatus):
    """Fallnetz: auch ein abgefangener Versuch lässt die Sitzung scheitern."""
    if network_guard.ATTEMPTS:
        print(
            f"\nERROR NETZWERKWAECHTER: {len(network_guard.ATTEMPTS)} Versuch(e) an die Anthropic-API: "
            f"{network_guard.ATTEMPTS}"
        )
        if session.exitstatus == 0:
            session.exitstatus = 1


@pytest.fixture(autouse=True)
def _isolated_ledger_dir(tmp_path_factory, monkeypatch):
    """Kein Test berührt das echte Home-Verzeichnis: Der feste Ort des Kostenbuchs (`spend.ledger_dir`) liegt je Test in einem
    Wegwerf-Ordner (Rechte 0700, wie der echte). Alle Leser rufen `spend.ledger_dir()` über das Modul auf."""
    directory = tmp_path_factory.mktemp("ledger_home") / ".scout-research"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    monkeypatch.setattr(spend, "ledger_dir", lambda: directory)
    return directory
