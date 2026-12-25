"""In `.env.example` stehen nur Platzhalter (Anlass: dort stand einmal ein echter API-Key).

Keine Meldung enthält Zeileninhalt oder Werte, nur Variablenname und Zeilennummer. `.env` wird nicht angefasst.
"""

import re
import shutil
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"

# Je Variable der eine erlaubte Wert außer leer, wörtlich (Defaults aus `config.py`). Schlüssel: nur leer.
ALLOWED = {
    "EDGAR_CONTACT_EMAIL": "you@example.com",
    "EDGAR_APP_NAME": "Scout Research",
    "ANTHROPIC_MODEL": "claude-sonnet-5-5",
    "ANTHROPIC_EFFORT": "medium",
    "ANTHROPIC_MAX_TOKENS": "8000",
    "OUTPUT_LANGUAGE": "de",
    "RUNS_DIR": "runs",
    "BUDGET_RUN_USD": "1.0",
    "BUDGET_DAY_USD": "3.0",
    "FINNHUB_REQUESTS_PER_MINUTE": "55",
    "FINNHUB_API_KEY": "",
    "ANTHROPIC_API_KEY": "",
}

ASSIGNMENT = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)", re.IGNORECASE)
# Zuweisung hinter Vortext im Kommentar: Schlüsselname, GROSS_MIT_UNTERSTRICH oder langer Wert. Kurzes `wort=wert` ist Prosa.
COMMENTED_VALUE = re.compile(
    r"""(?:(?i:[A-Za-z0-9_]*(?:key|token|secret))|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\s*=\s*\S|=\s*["']?[A-Za-z0-9_-]{16,}"""
)


def violations(path: Path) -> list[tuple[str, int]]:
    """(Variablenname, Zeilennummer) je unzulässiger Zeile, nie ein Wert."""
    found = []
    for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        text = line.strip()
        match = ASSIGNMENT.fullmatch(text.lstrip("# \t"))
        if match is None:
            if text and (not text.startswith("#") or COMMENTED_VALUE.search(text)):
                found.append(("<Zeile ohne NAME=>", number))
            continue
        name, value = match[1], match[2].strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        known = name.upper()
        if known in ALLOWED and value in ("", ALLOWED[known]):
            continue
        if known not in ALLOWED:
            known = name if re.fullmatch(r"[A-Z][A-Z0-9_]{0,40}", name) else "<unbekannter Name>"
        found.append((known, number))
    return found


def _check(path: Path) -> None:
    found = violations(path)
    if found:
        pytest.fail(f"{path.name}: nur Platzhalter erlaubt, Verstöße (Name, Zeile): {found}", pytrace=False)


def _copy_with(tmp_path: Path, line: str) -> tuple[Path, int]:
    """Kopie der echten Datei mit angehängter Zeile; liefert Pfad und deren Zeilennummer."""
    copy = Path(shutil.copy(EXAMPLE, tmp_path / "env.example"))
    with copy.open("ab") as handle:
        handle.write(b"\n" + line.encode() + b"\n")
    return copy, len(copy.read_bytes().splitlines())


FAKE = "FAKE-KEY-000000000000"

CASES = {
    "schluessel_belegt": (f"ANTHROPIC_API_KEY={FAKE}", "ANTHROPIC_API_KEY"),
    "fremde_variable": (f"OTHER_TOKEN={FAKE}", "OTHER_TOKEN"),
    "fremde_variable_leer": ("OTHER_TOKEN=", "OTHER_TOKEN"),
    "auskommentiert": (f"# FINNHUB_API_KEY={FAKE}", "FINNHUB_API_KEY"),
    "export_klein_quotes": (f'#export anthropic_api_key="{FAKE}"', "ANTHROPIC_API_KEY"),
    "falscher_wert": (f"ANTHROPIC_MODEL={FAKE}", "ANTHROPIC_MODEL"),
    "lose_zeile": (FAKE, "<Zeile ohne NAME=>"),
    "name_sieht_nicht_nach_variable_aus": (f"{FAKE.replace('-', '_').lower()}=", "<unbekannter Name>"),
    "kommentar_mit_vortext": (f"# Beispiel: ANTHROPIC_API_KEY={FAKE}", "<Zeile ohne NAME=>"),
    "kommentar_aufzaehlung": (f"# - ANTHROPIC_API_KEY={FAKE}", "<Zeile ohne NAME=>"),
    "kommentar_set": (f"# set ANTHROPIC_API_KEY={FAKE}", "<Zeile ohne NAME=>"),
    "kommentar_nbsp": (f"#\u00a0ANTHROPIC_API_KEY={FAKE}", "<Zeile ohne NAME=>"),
    "kommentar_zweig_name_key": ("# Beispiel: other_token=x", "<Zeile ohne NAME=>"),
    "kommentar_zweig_gross_unterstrich": ("# set OTHER_NAME=x", "<Zeile ohne NAME=>"),
    "kommentar_zweig_langer_wert": (f"# Beispiel: wort={FAKE}", "<Zeile ohne NAME=>"),
    "kommentar_suffix_key": ("# Beispiel: other_KEY=x", "<Zeile ohne NAME=>"),
    "kommentar_suffix_secret": ("# Beispiel: other_secret=x", "<Zeile ohne NAME=>"),
}


def test_api_keys_allow_only_empty():
    assert [name for name, value in ALLOWED.items() if name.endswith("_API_KEY") and value] == []


def test_env_example_has_only_placeholders():
    _check(EXAMPLE)


@pytest.mark.parametrize("line, name", CASES.values(), ids=CASES.keys())
def test_violation_is_reported_without_value(tmp_path, line, name):
    copy, number = _copy_with(tmp_path, line)

    assert violations(copy) == [(name, number)]
    with pytest.raises(pytest.fail.Exception) as failure:
        _check(copy)
    assert FAKE.lower() not in str(failure.value).lower().replace("_", "-")


@pytest.mark.parametrize("line", ['ANTHROPIC_API_KEY=""', "# export OUTPUT_LANGUAGE='de'", "EXPORT OUTPUT_LANGUAGE=de", "# Freitext ohne Zuweisung", "# Hinweis: wort=wert"])
def test_placeholder_lines_pass(tmp_path, line):
    copy, _ = _copy_with(tmp_path, line)

    assert violations(copy) == []
