"""Preise aus einer Quelle für den Live-Lauf und den Kostenschätzer (9b-1a, TA-3, O-45).

Die Preise stehen in der gitignorten Datei `config/prices.local.toml` (Format der Vorlage `config/prices.toml`) und werden vom
Nutzer aus der offiziellen Preisseite gepflegt. Weder dieses Modul noch der Code kennt Preiszahlen; fehlt ein Wert oder ist er
nicht plausibel, ist das ein Fehler, nie ein Ersatzwert. Nur Standardbibliothek und `scout_research`.
"""

from __future__ import annotations

import math
import os
import stat
import tomllib
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from scout_research.config import PROJECT_ROOT

PRICE_FIELDS = ("input", "output", "cache_read", "cache_write")
ENTRY_KEYS = frozenset(("source", "checked", *PRICE_FIELDS))
LOCAL_PRICES = PROJECT_ROOT / "config" / "prices.local.toml"
"""Die eine Quelle der Preise für den Live-Lauf und (Standard) den Schätzer; gitignort, absolut über `PROJECT_ROOT`."""
PRICE_PLAUSIBILITY_MAX_USD_PER_MTOK = 1000.0
"""Tippfehler-Schutz (Komma verrutscht), keine Aussage über einen Preis."""
PRICE_PLAUSIBILITY_MIN_USD_PER_MTOK = 0.01
"""Tippfehler- und Einheitenschutz (Preis je Token statt je Million Token), keine Aussage über einen Preis."""
SOURCE_MAX_LEN = 300
MISSING_HINT = "Vorlage config/prices.toml nach config/prices.local.toml kopieren und aus der offiziellen Preisseite befüllen."


class PricesError(Exception):
    """Preisdatei, Konfiguration oder Trace-Datei sind unbrauchbar; die Meldung nennt nie Werte aus der `.env`."""


def _incomplete(path: Path, field: str, why: str) -> PricesError:
    return PricesError(f"Preise in {path} sind nicht vollständig gepflegt: {field} {why}. "
                       "Keine Rechnung mit Ersatzwerten.")


def _check_file(path: Path) -> None:
    """Kein Link, reguläre Datei, eigener Besitzer, nicht für Gruppe oder andere beschreibbar; sonst Fehler (nie ein Wert im Text)."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise PricesError(f"Preisdatei {path} nicht gefunden. {MISSING_HINT}") from None
    except OSError:
        raise PricesError(f"Preisdatei {path} nicht lesbar (kein gültiges TOML in UTF-8).") from None
    if (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise PricesError(f"Preisdatei {path} ist unsicher (Link, keine reguläre Datei, fremder Besitzer oder für Gruppe/andere "
                          "beschreibbar). Keine Rechnung mit Ersatzwerten.")


def _check_source(path: Path, raw: str) -> None:
    """`source` ist eine https-URL mit Host, ohne Steuer- und Formatzeichen (Kategorie C*), ohne Leerraum, höchstens 300 Zeichen."""
    if len(raw) > SOURCE_MAX_LEN:
        raise _incomplete(path, "source", f"ist länger als {SOURCE_MAX_LEN} Zeichen")
    if any(unicodedata.category(c).startswith("C") or c.isspace() for c in raw):
        raise _incomplete(path, "source", "enthält Steuerzeichen oder Leerraum")
    if not raw.startswith("https://"):
        raise _incomplete(path, "source", "muss mit https:// beginnen")
    try:
        parsed = urlparse(raw)
        host = parsed.hostname
    except ValueError:
        raise _incomplete(path, "source", "ist keine gültige URL") from None
    if parsed.scheme != "https" or not host:
        raise _incomplete(path, "source", "hat keinen Host")


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def load_prices(path: Path, model: str, *, today: Callable[[], date] = _utc_today) -> dict:
    """Liest und prüft die Preise eines Modells; jede Lücke und jeder unplausible Wert ist ein Fehler.

    Die Meldungen nennen Feldnamen und den Dateipfad, nie einen Wert. `today` ist die injizierbare Uhr (UTC-Tag)."""
    _check_file(path)
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        raise PricesError(f"Preisdatei {path} nicht gefunden. {MISSING_HINT}") from None
    except (tomllib.TOMLDecodeError, OSError, ValueError):
        raise PricesError(f"Preisdatei {path} nicht lesbar (kein gültiges TOML in UTF-8).") from None
    models = data.get("models")
    unknown_top = sorted(set(data) - {"models"})
    if unknown_top:
        raise PricesError(f"Preise in {path} sind nicht vollständig gepflegt: unbekannter Schlüssel "
                          f"{unknown_top[0]!r}. Keine Rechnung mit Ersatzwerten.")
    entry = models.get(model) if isinstance(models, dict) else None
    if not isinstance(entry, dict):
        raise PricesError(f"Preise in {path} sind nicht vollständig gepflegt: Modell {model!r} fehlt. "
                          "Keine Rechnung mit Ersatzwerten.")
    unknown = sorted(set(entry) - ENTRY_KEYS)
    if unknown:
        raise _incomplete(path, f"unbekannter Schlüssel {unknown[0]!r}", "(Tippfehler?)")
    out: dict = {}
    for field in ("source", "checked"):
        value = entry.get(field)
        if field == "checked" and isinstance(value, str) and value.strip():
            try:
                value = date.fromisoformat(value.strip())
            except ValueError:
                raise _incomplete(path, field, "ist kein Datum (JJJJ-MM-TT)") from None
        if isinstance(value, datetime):
            value = value.date()
        if isinstance(value, date):
            value = value.isoformat()
        if not isinstance(value, str) or not value.strip():
            raise _incomplete(path, field, "fehlt")
        out[field] = value if field == "source" else value.strip()  # `source` ungekürzt prüfen (Zeilenumbruch am Rand)
    _check_source(path, out["source"])
    if date.fromisoformat(out["checked"]) > today():
        raise _incomplete(path, "checked", "liegt in der Zukunft")
    for field in PRICE_FIELDS:
        if field not in entry:
            raise _incomplete(path, field, "fehlt")
        value = entry[field]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _incomplete(path, field, "ist keine Zahl")
        if not (math.isfinite(value) and value > 0):
            raise _incomplete(path, field, "muss endlich und positiv sein (> 0 verlangt)")
        if value > PRICE_PLAUSIBILITY_MAX_USD_PER_MTOK:
            raise _incomplete(path, field, "liegt über der Plausibilitätsgrenze (Tippfehler?)")
        if value < PRICE_PLAUSIBILITY_MIN_USD_PER_MTOK:
            raise _incomplete(path, field, "liegt unter der Plausibilitätsgrenze (Einheit: US-Dollar je Million Token)")
        out[field] = float(value)
    return out


PREVIEW_INPUT_TOKENS = 10_000
"""Annahme der Vorschau für die Obergrenze eines einzelnen Aufrufs (keine Aussage über echte Läufe)."""


def price_values(prices: dict) -> str:
    """Die vier Preise für Vorschau und Bericht, wie in der Preisdatei."""
    return (f"Input {prices['input']}, Output {prices['output']}, Cache-Read {prices['cache_read']}, "
            f"Cache-Write {prices['cache_write']}")
