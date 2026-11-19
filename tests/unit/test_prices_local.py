"""Preise aus einer Quelle (9b-1a, TA-3, O-45): der gemeinsame Validator und der Standardpfad des Schätzers.

Alle Preise in diesen Tests sind frei erfundene Testwerte, keine Listenpreise. Der Runner-Teil steht in test_eval_live.py."""

from __future__ import annotations

import importlib.util
import os
from datetime import date
from pathlib import Path

import pytest

from scout_research import prices as prices_module
from scout_research.config import PROJECT_ROOT
from scout_research.prices import (LOCAL_PRICES, PRICE_PLAUSIBILITY_MAX_USD_PER_MTOK, PRICE_PLAUSIBILITY_MIN_USD_PER_MTOK,
                                   PricesError, load_prices)

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("estimate_cost_ta3", ROOT / "scripts" / "estimate_cost.py")
estimate_cost = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(estimate_cost)

MODEL = "claude-sonnet-5-5"
FAKE = {"input": "1.7", "output": "13.0", "cache_read": "0.9", "cache_write": "2.3"}  # frei erfunden
TODAY = date(2026, 6, 15)


def _file(tmp_path: Path, name: str = "p.toml", *, source: str | None = '"https://example.test/preise"',
          checked: str | None = '"2026-06-01"', model: str = MODEL, **over: str | None) -> Path:
    values = {**FAKE, **over}
    lines = [f'[models."{model}"]']
    if source is not None:
        lines.append(f"source = {source}")
    if checked is not None:
        lines.append(f"checked = {checked}")
    lines += [f"{k} = {v}" for k, v in values.items() if v is not None]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _load(path: Path, model: str = MODEL) -> dict:
    return load_prices(path, model, today=lambda: TODAY)


# --- Konstanten ----------------------------------------------------------------------------------------------------------


def test_the_local_file_is_absolute_in_the_project_root_and_the_ceiling_is_1000() -> None:
    assert LOCAL_PRICES == PROJECT_ROOT / "config" / "prices.local.toml" and LOCAL_PRICES.is_absolute()
    assert PRICE_PLAUSIBILITY_MAX_USD_PER_MTOK == 1000.0 and PRICE_PLAUSIBILITY_MIN_USD_PER_MTOK == 0.01


def test_a_valid_file_is_read_with_its_own_values(tmp_path: Path) -> None:
    got = _load(_file(tmp_path))
    assert got == {"source": "https://example.test/preise", "checked": "2026-06-01", "input": 1.7, "output": 13.0,
                   "cache_read": 0.9, "cache_write": 2.3}


def test_the_value_at_the_ceiling_is_accepted_and_today_is_not_the_future(tmp_path: Path) -> None:
    got = _load(_file(tmp_path, input="1000.0", checked='"2026-06-15"'))
    assert got["input"] == 1000.0 and got["checked"] == "2026-06-15"


def test_the_default_clock_is_the_real_utc_day(tmp_path: Path) -> None:
    with pytest.raises(PricesError, match="checked liegt in der Zukunft"):
        load_prices(_file(tmp_path, "f.toml", checked='"9999-12-31"'), MODEL)
    assert load_prices(_file(tmp_path, "g.toml", checked='"2000-01-01"'), MODEL)["checked"] == "2000-01-01"


# --- Ablehnungen (je ein Abbruch, die Meldung nennt das Feld, nie den Wert) ---------------------------------------------------


@pytest.mark.parametrize("field", ["input", "output", "cache_read", "cache_write"])
@pytest.mark.parametrize("value", ["0", "-1.5", "inf", "nan", "1000.5", "1e9", "0.009", "0.0000017", '"2.0"', "true"])
def test_every_unfit_price_value_is_refused_naming_the_field_not_the_value(tmp_path: Path, field: str, value: str) -> None:
    with pytest.raises(PricesError) as err:
        _load(_file(tmp_path, **{field: value}))
    text = str(err.value)
    assert f"{field} " in text and "nicht vollständig gepflegt" in text
    if value in ("-1.5", "1000.5", "1e9", "0.009", "0.0000017"):
        assert value not in text  # nie der Wert im Text


@pytest.mark.parametrize("field", ["input", "output", "cache_read", "cache_write", "source", "checked"])
def test_every_missing_field_is_refused(tmp_path: Path, field: str) -> None:
    kwargs = {field: None}
    with pytest.raises(PricesError, match=f"{field} fehlt"):
        _load(_file(tmp_path, **kwargs))


def test_a_source_without_https_is_refused(tmp_path: Path) -> None:
    for source in ('"http://example.test/preise"', '"example.test/preise"', '"ftp://x.test"'):
        with pytest.raises(PricesError, match="source muss mit https:// beginnen"):
            _load(_file(tmp_path, source=source))


def test_a_check_date_after_today_utc_is_refused_and_a_bad_date_too(tmp_path: Path) -> None:
    with pytest.raises(PricesError, match="checked liegt in der Zukunft"):
        _load(_file(tmp_path, checked='"2026-06-16"'))
    with pytest.raises(PricesError, match="checked ist kein Datum"):
        _load(_file(tmp_path, checked='"gestern"'))


def test_another_model_and_unknown_keys_are_refused(tmp_path: Path) -> None:
    with pytest.raises(PricesError, match="Modell"):
        _load(_file(tmp_path, model="claude-anderes-9"))
    with pytest.raises(PricesError, match="cache_wirte"):
        _load(_file(tmp_path, cache_wirte="2.0"))
    path = _file(tmp_path)
    path.write_text(path.read_text() + "\n[extra]\nx = 1\n")
    with pytest.raises(PricesError, match="extra"):
        _load(path)


def test_a_missing_file_names_the_path_and_the_template_hint(tmp_path: Path) -> None:
    with pytest.raises(PricesError) as err:
        _load(tmp_path / "fehlt.toml")
    assert str(tmp_path / "fehlt.toml") in str(err.value)
    assert "Vorlage config/prices.toml nach config/prices.local.toml kopieren" in str(err.value)


def test_estimate_cost_uses_the_shared_validator() -> None:
    assert estimate_cost.load_prices is prices_module.load_prices and estimate_cost.PricesError is PricesError


# --- Schätzer: Standardquelle ----------------------------------------------------------------------------------------------


ASSUME = ["--runs", "10", "--calls-per-run", "4", "--input-tokens", "10000", "--output-tokens", "1000"]


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch) -> Path:
    for name in ("ANTHROPIC_MODEL", "ANTHROPIC_MAX_TOKENS", "BUDGET_RUN_USD", "BUDGET_DAY_USD"):
        monkeypatch.delenv(name, raising=False)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return tmp_path


def test_the_estimator_default_is_the_local_file_not_the_template(isolated: Path, monkeypatch, capsys) -> None:
    assert estimate_cost.LOCAL_PRICES == LOCAL_PRICES
    local = _file(isolated, "prices.local.toml", source='"https://local.test/lokal"')
    _file(isolated, "prices.toml", source='"https://koeder.test/vorlage"', input="777.0")  # Köder: befüllte Vorlage daneben
    monkeypatch.setattr(estimate_cost, "LOCAL_PRICES", local)
    assert estimate_cost.main(ASSUME) == 0
    out = capsys.readouterr().out
    assert str(local) in out and "https://local.test/lokal" in out and "koeder" not in out
    assert estimate_cost.build_parser().parse_args(ASSUME).prices == local


def test_without_the_local_file_the_estimator_stops_with_the_hint_and_never_reads_the_template(isolated: Path, monkeypatch,
                                                                                               capsys) -> None:
    _file(isolated, "prices.toml", source='"https://koeder.test/vorlage"')  # Köder neben der fehlenden lokalen Datei
    missing = isolated / "prices.local.toml"
    monkeypatch.setattr(estimate_cost, "LOCAL_PRICES", missing)
    assert estimate_cost.main(ASSUME) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "Vorlage config/prices.toml nach config/prices.local.toml kopieren" in captured.err
    assert "koeder" not in captured.err


def test_the_estimator_applies_the_plausibility_rules_too(isolated: Path, capsys) -> None:
    assert estimate_cost.main(["--prices", str(_file(isolated, input="5000.0")), *ASSUME]) == 2
    err = capsys.readouterr().err
    assert "input " in err and "Plausibilitätsgrenze" in err
    assert estimate_cost.main(["--prices", str(_file(isolated, source='"http://x.test"')), *ASSUME]) == 2
    assert "source" in capsys.readouterr().err


# --- Runde 2: Untergrenze, source, Datei, native TOML-Werte ----------------------------------------------------------------


def test_the_lower_bound_is_inclusive_and_there_is_no_order_rule_between_fields(tmp_path: Path) -> None:
    got = _load(_file(tmp_path, input="0.01", output="0.01", cache_read="900.0", cache_write="0.01"))
    assert got["input"] == 0.01 and got["cache_read"] == 900.0
    with pytest.raises(PricesError, match="cache_write liegt unter der Plausibilitätsgrenze"):
        _load(_file(tmp_path, cache_write="0.0099"))


@pytest.mark.parametrize("source", [
    '"https://"', '"https://exa\\u001bmple.test"', '"https://example.test/a\\nb"', '"https://example.test/a b"',
    '"https://example.test/\\u200bx"', '"https://' + "a" * 300 + '.test"', '"https:///pfad"', '"https://\\u00a0x.test"',
])
def test_a_source_with_control_characters_whitespace_no_host_or_too_long_is_refused(tmp_path: Path, source: str) -> None:
    with pytest.raises(PricesError, match="source"):
        _load(_file(tmp_path, source=source))


def test_a_source_of_300_characters_is_still_fine(tmp_path: Path) -> None:
    url = "https://example.test/" + "a" * (300 - len("https://example.test/"))
    assert _load(_file(tmp_path, source=f'"{url}"'))["source"] == url


def test_a_symlink_a_non_regular_file_and_loose_rights_are_refused(tmp_path: Path) -> None:
    real = _file(tmp_path, "real.toml")
    link = tmp_path / "link.toml"
    link.symlink_to(real)
    with pytest.raises(PricesError, match="unsicher"):
        _load(link)
    with pytest.raises(PricesError, match="unsicher"):
        _load(tmp_path)  # ein Ordner
    for mode in (0o664, 0o646, 0o620, 0o602):
        real.chmod(mode)
        with pytest.raises(PricesError, match="unsicher"):
            _load(real)
    real.chmod(0o600)
    assert _load(real)["input"] == 1.7
    real.chmod(0o644)
    assert _load(real)["input"] == 1.7


def test_a_foreign_owner_is_refused(tmp_path: Path, monkeypatch) -> None:
    real = _file(tmp_path, "real.toml")
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(real).st_uid + 1)
    with pytest.raises(PricesError, match="unsicher"):
        _load(real)


def test_native_toml_dates_datetimes_and_integer_prices(tmp_path: Path) -> None:
    got = _load(_file(tmp_path, checked="2026-06-01", input="2", output="10", cache_read="1", cache_write="3"))
    assert got["checked"] == "2026-06-01" and got["input"] == 2.0 and isinstance(got["input"], float)
    for value in ("2026-06-01T10:00:00", "2026-06-01T10:00:00+02:00", "2026-06-01T23:59:59-05:00", "2026-06-01 10:00:00Z"):
        assert _load(_file(tmp_path, checked=value))["checked"] == "2026-06-01"
    with pytest.raises(PricesError, match="checked liegt in der Zukunft"):
        _load(_file(tmp_path, checked="2026-06-16T00:00:00+02:00"))
    for value in ("10:00:00", "2026", "1", "true", "[1]"):
        with pytest.raises(PricesError, match="checked"):
            _load(_file(tmp_path, checked=value))
