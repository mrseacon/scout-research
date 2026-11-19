"""Kostenbuch des Live-Laufs (Schritt 9b-1a, TA-2; Plan 12.8, O-24; Fable L-20 bis L-28, N-2, N-3): fester Höchstwert, fester
absoluter Ort, fehlendes Buch sperrt, Vormerkung vor dem Aufruf, Stillstandswächter, Prozesssperre, harter Abgleich.

Kein Test berührt das echte Home-Verzeichnis: `tests/conftest.py` leitet `spend.ledger_dir` je Test in einen Wegwerf-Ordner um, die Tests
der echten Funktion holen sie über `REAL_LEDGER_DIR` und setzen `pwd` selbst."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import multiprocessing
import os
import pwd
import signal
import stat
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

import eval.run_scenarios as runner
from eval.run_scenarios import main
from scout_research.agent import spend
from scout_research.agent.budgets import LoopConfig, Usage, cost_usd
from scout_research.agent.model_client import AnthropicAdapter, ManualClock, ModelCallError
from scout_research.agent.spend import LedgerError, SpendBudget, SpendLedger
from scout_research.agent.trace import TraceSchemaError, validate_loop_event
from scout_research.config import Settings
from tests.conftest import REAL_LEDGER_DIR
from tests.unit.loop_harness import Run, say
from tests.unit.test_eval_live import SCENARIO, Live, _clean_project, _local_prices, _no_sdk_import, _settings  # noqa: F401 — Fixtures der Datei
from tests.unit.test_model_client import _START, _Final, _Sdk, _Stream, _request
from tests.unit.test_spend_budget import _expected_first_upper, _first_request
from tests.unit.tool_world import standard_world

ROOT = Path(__file__).resolve().parents[2]
_SMALL = Usage(1_000, 200)
_SMALL_COST = cost_usd(_SMALL, LoopConfig().price)


class _Day:
    def __init__(self, day: date = date(2026, 11, 5)) -> None:
        self.day = day

    def __call__(self) -> date:
        return self.day


def _fixed_day() -> date:
    return date(2026, 11, 5)


def _write_book(path: Path, days: dict | None = None, open_: dict | None = None) -> Path:
    path.write_text(json.dumps({"version": 2, "days": days or {}, "open": open_ or {}}), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _ledger(tmp_path: Path, clock=None, **kw) -> SpendLedger:
    """Ein vorhandenes, leeres Buch (Format 2) und ein Kostenbuch darauf, ohne Anlegen (`create=False`)."""
    path = tmp_path / "ledger.json"
    if not path.exists():
        _write_book(path)
    return SpendLedger(path, clock or _Day(), **kw)


def _budget(tmp_path: Path, run: float = 1.0, day: float = 3.0, clock=None) -> SpendBudget:
    return SpendBudget(run, day, _ledger(tmp_path, clock))


def _book(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _private_dir(path: Path) -> Path:
    path.mkdir()
    os.chmod(path, 0o700)
    return path


# --- 1. Fester Höchstwert (L-20) -------------------------------------------------------------------------------------------


def test_the_maxima_are_fixed_in_the_code_and_are_the_settings_defaults() -> None:
    assert (spend.MAX_RUN_USD, spend.MAX_DAY_USD) == (1.0, 3.0)
    defaults = Settings(_env_file=None, edgar_contact_email="tester@example.org")
    assert (defaults.budget_run_usd, defaults.budget_day_usd) == (spend.MAX_RUN_USD, spend.MAX_DAY_USD)


@pytest.mark.parametrize(("field", "value"), [("budget_run_usd", 1.01), ("budget_run_usd", 1e6), ("budget_day_usd", 3.01),
                                              ("budget_day_usd", 1e6)])
def test_settings_reject_a_budget_above_the_maximum(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, edgar_contact_email="tester@example.org", **{field: value})


@pytest.mark.parametrize(("name", "value"), [("BUDGET_DAY_USD", "1000000"), ("BUDGET_RUN_USD", "1.5")])
def test_an_environment_variable_cannot_lift_the_budget_above_the_maximum(monkeypatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, edgar_contact_email="tester@example.org")


def test_settings_may_lower_the_budget_and_accept_exactly_the_maximum() -> None:
    low = Settings(_env_file=None, edgar_contact_email="tester@example.org", budget_run_usd=0.25, budget_day_usd=0.5)
    assert (low.budget_run_usd, low.budget_day_usd) == (0.25, 0.5)
    top = Settings(_env_file=None, edgar_contact_email="tester@example.org", budget_run_usd=1.0, budget_day_usd=3.0)
    assert (top.budget_run_usd, top.budget_day_usd) == (1.0, 3.0)


@pytest.mark.parametrize(("run", "day"), [(1.01, 3.0), (1.0, 3.01), (1e6, 1e6), (0.0, 3.0), (1.0, 0.0), (float("nan"), 3.0),
                                          (1.0, float("inf")), (-1.0, 3.0)])
def test_the_budget_constructor_itself_rejects_values_outside_the_range(tmp_path: Path, run: float, day: float) -> None:
    with pytest.raises(ValueError):
        SpendBudget(run, day, _ledger(tmp_path))
    assert SpendBudget(1.0, 3.0, _ledger(tmp_path)).day_limit_usd == 3.0


# --- 2. Fester absoluter Ort (N-2) -----------------------------------------------------------------------------------------


def test_ledger_dir_comes_from_the_password_database_not_from_home_or_cwd(tmp_path: Path, monkeypatch) -> None:
    real_home = _private_dir(tmp_path / "pw_home")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("HOME", str(elsewhere))
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(real_home)))
    found = REAL_LEDGER_DIR()
    assert found == real_home / ".scout-research" and found.is_absolute()


def test_the_book_lives_at_a_fixed_place_independent_of_runs_dir_and_the_working_directory(tmp_path: Path, monkeypatch) -> None:
    base = spend.ledger_dir()
    first_cwd, second_cwd = tmp_path / "a", tmp_path / "b"
    first_cwd.mkdir()
    second_cwd.mkdir()
    spend.create_book(base / spend.LEDGER_FILE_NAME)
    settings = Settings(_env_file=None, edgar_contact_email="tester@example.org", runs_dir=Path("runs"))
    monkeypatch.chdir(first_cwd)
    one = SpendBudget.from_settings(settings)
    one.charge(0.5)
    monkeypatch.chdir(second_cwd)
    two = SpendBudget.from_settings(settings)
    assert one.ledger.path == two.ledger.path == base / "spend_ledger.json"
    assert two.day_total() == pytest.approx(0.5)  # ein zweites Arbeitsverzeichnis sieht dieselbe Tagessumme
    assert not (first_cwd / "runs").exists() and not (second_cwd / "runs").exists()


def test_a_runs_dir_does_not_move_the_book(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, edgar_contact_email="tester@example.org", runs_dir=tmp_path / "anywhere")
    assert SpendBudget.from_settings(settings).ledger.path == spend.ledger_dir() / "spend_ledger.json"


def test_the_ledger_dir_is_created_with_mode_0700_even_under_a_loose_umask(tmp_path: Path) -> None:
    target = tmp_path / ".scout-research"
    old = os.umask(0)
    try:
        spend.create_ledger_dir(target)
    finally:
        os.umask(old)
    assert stat.S_IMODE(target.lstat().st_mode) == 0o700


@pytest.mark.parametrize("case", ["loose_mode", "symlink", "foreign_owner", "not_a_directory", "missing"])
def test_an_insecure_ledger_dir_is_a_ledger_error(tmp_path: Path, monkeypatch, case: str) -> None:
    target = _private_dir(tmp_path / "d")
    if case == "loose_mode":
        os.chmod(target, 0o755)
    elif case == "symlink":
        real = _private_dir(tmp_path / "real")
        target.rmdir()
        target.symlink_to(real)
    elif case == "foreign_owner":
        monkeypatch.setattr(spend.os, "getuid", lambda: os.stat(target).st_uid + 1)
    elif case == "not_a_directory":
        target.rmdir()
        target.write_text("x")
    else:
        target.rmdir()
    with pytest.raises(LedgerError):
        spend.check_ledger_dir(target)
    if case != "missing":  # `create_ledger_dir` legt Fehlendes an, prüft aber Vorhandenes genauso streng
        with pytest.raises(LedgerError):
            spend.create_ledger_dir(target)


def test_a_book_in_a_secure_directory_must_itself_be_private_and_the_directory_is_checked_on_every_access(tmp_path: Path) -> None:
    directory = _private_dir(tmp_path / "d")
    book = spend.create_book(directory / "spend_ledger.json")
    ledger = SpendLedger(book, _Day(), secure_dir=True)
    assert ledger.day_total() == 0.0 and stat.S_IMODE(book.stat().st_mode) == 0o600
    os.chmod(book, 0o644)
    with pytest.raises(LedgerError):
        ledger.day_total()
    os.chmod(book, 0o600)
    assert ledger.day_total() == 0.0
    os.chmod(directory, 0o755)  # auch während des Laufs: die Rechte werden nicht nur beim Start geprüft
    with pytest.raises(LedgerError):
        ledger.day_total()
    assert SpendBudget(1.0, 3.0, ledger).exhausted() == "budget_ledger"
    os.chmod(directory, 0o700)


def test_every_write_keeps_the_book_private(tmp_path: Path) -> None:
    directory = _private_dir(tmp_path / "d")
    ledger = SpendLedger(spend.create_book(directory / "spend_ledger.json"), _Day(), secure_dir=True)
    ledger.add(0.1)
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600


# --- 3. Fehlendes Buch sperrt (L-21) und ausdrückliches Anlegen -------------------------------------------------------------


def test_a_missing_book_is_an_error_and_locks_the_budget_and_creates_nothing(tmp_path: Path) -> None:
    tmp_path = tmp_path / "d"
    tmp_path.mkdir()
    ledger = SpendLedger(tmp_path / "ledger.json", _Day())
    with pytest.raises(LedgerError):
        ledger.day_total()
    with pytest.raises(LedgerError):
        ledger.add(0.1)
    budget = SpendBudget(1.0, 3.0, ledger)
    assert budget.exhausted() == "budget_ledger" and budget.day_total() is None
    assert budget.reserve(0.01) == ("budget_ledger", None)
    assert list(tmp_path.iterdir()) == []


def test_a_deleted_book_locks_the_running_budget(tmp_path: Path) -> None:
    budget = _budget(tmp_path)
    budget.charge(0.5)
    assert budget.exhausted() is None
    (tmp_path / "ledger.json").unlink()
    assert budget.day_total() is None and budget.exhausted() == "budget_ledger"  # nicht: Tagessumme 0 ohne Grund


def test_a_deleted_book_blocks_the_call_in_the_loop(tmp_path: Path) -> None:
    budget = _budget(tmp_path)
    (tmp_path / "ledger.json").unlink()
    run = Run(standard_world(), [], budget=budget)
    result = run.say("Frage")
    assert result.outcome == "closed" and result.reason == "budget_ledger" and run.client.requests == []


def test_create_true_starts_an_empty_book_for_the_demo_and_the_dry_run(tmp_path: Path) -> None:
    ledger = SpendLedger(tmp_path / "sub" / "ledger.json", _Day(), create=True)
    assert ledger.day_total() == 0.0
    ledger.add(0.25)
    assert _book(tmp_path / "sub" / "ledger.json") == {"version": 2, "days": {"2026-11-05": 0.25}, "open": {}}


def test_the_scripted_budget_creates_its_own_book_explicitly(tmp_path: Path) -> None:
    from scout_research import cli

    budget = cli.make_budget(scripted=True, ledger_dir=tmp_path / "demo")
    assert budget.exhausted() is None and budget.day_total() == 0.0
    assert budget.ledger.path.parent == tmp_path / "demo"


def _init_script():
    spec = importlib.util.spec_from_file_location("init_spend_ledger", ROOT / "scripts" / "init_spend_ledger.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_init_script_creates_the_directory_and_an_empty_book_once(tmp_path: Path, capsys) -> None:
    script = _init_script()
    target = tmp_path / ".scout-research"
    assert script.main([], directory=target, isatty=lambda: True, input_fn=lambda p: "NEU") == 0
    book = target / "spend_ledger.json"
    assert stat.S_IMODE(target.stat().st_mode) == 0o700 and stat.S_IMODE(book.stat().st_mode) == 0o600
    assert _book(book) == {"version": 2, "days": {}, "open": {}}
    assert script.CREATED_TEXT.format(path=book) in capsys.readouterr().out
    SpendLedger(book, _Day(), secure_dir=True).add(0.5)
    before = book.read_text()
    assert script.main([], directory=target, isatty=lambda: True, input_fn=lambda p: "NEU") == 3  # ein vorhandenes Buch wird nie überschrieben
    captured = capsys.readouterr()
    assert script.EXISTS_TEXT in captured.err and book.read_text() == before


def test_the_init_script_refuses_an_insecure_directory(tmp_path: Path, capsys) -> None:
    script = _init_script()
    loose = tmp_path / "loose"
    loose.mkdir()
    os.chmod(loose, 0o755)
    assert script.main([], directory=loose, isatty=lambda: True, input_fn=lambda p: "NEU") == 2
    assert script.INSECURE_TEXT in capsys.readouterr().err and not (loose / "spend_ledger.json").exists()
    link = tmp_path / "link"
    link.symlink_to(_private_dir(tmp_path / "real"))
    assert script.main([], directory=link, isatty=lambda: True, input_fn=lambda p: "NEU") == 2 and not (tmp_path / "real" / "spend_ledger.json").exists()


def test_the_init_script_uses_the_fixed_place_by_default(tmp_path: Path, capsys) -> None:
    script = _init_script()
    assert script.main([], isatty=lambda: True, input_fn=lambda p: "NEU") == 0  # `ledger_dir` ist je Test umgeleitet
    assert (spend.ledger_dir() / "spend_ledger.json").is_file()


# --- 4. Format 2 -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("content", [
    '{"2026-11-05": 0.5}',  # altes Format
    '{"version": 1, "days": {}, "open": {}}', '{"version": true, "days": {}, "open": {}}', '{"version": 2, "days": {}}',
    '{"version": 2, "days": {}, "open": {}, "extra": 1}', '{"version": 2, "days": [], "open": {}}',
    '{"version": 2, "days": {"gestern": 1.0}, "open": {}}', '{"version": 2, "days": {"2026-11-05": -1}, "open": {}}',
    '{"version": 2, "days": {"2026-11-05": NaN}, "open": {}}', '{"version": 2, "days": {"2026-11-05": true}, "open": {}}',
    '{"version": 2, "days": {}, "open": {"t": {"day": "2026-11-05"}}}',
    '{"version": 2, "days": {}, "open": {"t": {"day": "2026-11-05", "upper": -0.1}}}',
    '{"version": 2, "days": {}, "open": {"t": {"day": "x", "upper": 0.1}}}',
    '{"version": 2, "days": {}, "open": {"t": {"day": "2026-11-05", "upper": 0.1, "x": 1}}}',
    '{"version": 2, "days": {}, "open": {"t": 0.1}}', "[1]", "{kaputt", ""])
def test_a_book_in_the_old_or_a_malformed_format_is_a_ledger_error_and_is_never_overwritten(tmp_path: Path, content: str) -> None:
    path = tmp_path / "ledger.json"
    path.write_text(content)
    ledger = SpendLedger(path, _Day())
    with pytest.raises(LedgerError):
        ledger.day_total()
    with pytest.raises(LedgerError):
        ledger.add(0.1)
    with pytest.raises(LedgerError):
        ledger.reserve(0.1, 3.0)
    assert path.read_text() == content


def test_a_valid_book_is_read_and_written_in_format_2(tmp_path: Path) -> None:
    path = _write_book(tmp_path / "ledger.json", {"2026-11-04": 1.25, "2026-11-05": 0.5},
                       {"t1": {"day": "2026-11-05", "upper": 0.125}, "t0": {"day": "2026-11-04", "upper": 9.0}})
    ledger = SpendLedger(path, _Day())
    assert ledger.day_total() == pytest.approx(0.625)  # Tag 5: gebucht plus offene Vormerkung dieses Tages
    assert ledger.open_count() == 2
    ledger.add(0.25)
    assert _book(path)["version"] == 2 and _book(path)["days"]["2026-11-05"] == 0.75 and set(_book(path)) == {"version", "days", "open"}


# --- 5. Vormerkung (L-22, L-23, N-3) ---------------------------------------------------------------------------------------


def test_reserve_writes_an_open_entry_and_counts_it_in_the_day_and_the_run(tmp_path: Path) -> None:
    budget = _budget(tmp_path, run=1.0, day=3.0)
    reason, token = budget.reserve(0.4)
    assert reason is None and isinstance(token, str) and token
    assert _book(budget.ledger.path)["open"] == {token: {"day": "2026-11-05", "upper": 0.4}}
    assert budget.ledger.day_total() == pytest.approx(0.4)
    assert budget.reserve(0.4)[0] is None  # 0,8 < 1
    assert budget.reserve(0.2)[0] == "budget_run"  # 0,4 + 0,4 + 0,2 >= 1: die offenen Vormerkungen zählen im Lauf mit


def test_the_run_limit_is_checked_with_greater_or_equal_in_reserve(tmp_path: Path) -> None:
    budget = _budget(tmp_path, run=0.5, day=3.0)
    assert budget.reserve(0.5) == ("budget_run", None)
    assert budget.reserve(0.5 - 1e-9)[0] is None


def test_the_day_limit_is_checked_with_greater_or_equal_in_reserve(tmp_path: Path) -> None:
    path = _write_book(tmp_path / "ledger.json", {"2026-11-05": 0.5})
    budget = SpendBudget(1.0, 1.0, SpendLedger(path, _Day()))
    assert budget.reserve(0.5) == ("budget_day", None)  # 0,5 + 0,5 >= 1,0
    assert _book(path)["open"] == {}  # eine abgewiesene Vormerkung wird nicht geschrieben
    assert budget.reserve(0.5 - 1e-9)[0] is None


def test_open_reservations_of_today_count_in_the_day_total_for_everyone(tmp_path: Path) -> None:
    path = _write_book(tmp_path / "ledger.json", {"2026-11-05": 0.25},
                       {"a": {"day": "2026-11-05", "upper": 0.5}, "b": {"day": "2026-11-04", "upper": 2.0}})
    budget = SpendBudget(1.0, 1.0, SpendLedger(path, _Day()))
    assert budget.day_total() == pytest.approx(0.75)  # die offene Vormerkung von gestern zählt nicht heute
    assert budget.reserve(0.25) == ("budget_day", None)
    other = SpendBudget(1.0, 3.0, SpendLedger(path, _Day()))  # zweiter Lauf, dasselbe Buch
    assert other.reserve(0.25)[0] is None


def test_a_concurrent_run_sees_the_reservation_of_the_first(tmp_path: Path) -> None:
    first = _budget(tmp_path, run=1.0, day=1.0)
    second = SpendBudget(1.0, 1.0, SpendLedger(first.ledger.path, _Day()))
    assert first.reserve(0.6)[0] is None
    assert second.reserve(0.6) == ("budget_day", None)  # ohne Vormerkung (nur Gebuchtes) wäre das durchgegangen


def test_settle_replaces_the_reservation_by_the_actual_cost_in_the_day_of_the_reservation(tmp_path: Path) -> None:
    day = _Day()
    budget = _budget(tmp_path, clock=day)
    _, token = budget.reserve(0.5)
    day.day = date(2026, 11, 6)  # der Tag wechselt während des Aufrufs
    budget.settle(token, 0.125)
    assert _book(budget.ledger.path) == {"version": 2, "days": {"2026-11-05": 0.125}, "open": {}}
    assert budget.run_spent == pytest.approx(0.125)
    assert [(b.actual, b.upper, b.charged) for b in budget.bookings] == [(0.125, 0.5, 0.125)]


def test_settle_without_known_usage_books_the_upper_bound_not_zero(tmp_path: Path) -> None:
    budget = _budget(tmp_path)
    _, token = budget.reserve(0.375)
    budget.settle(token, None)
    assert _book(budget.ledger.path)["days"] == {"2026-11-05": 0.375} and _book(budget.ledger.path)["open"] == {}
    assert budget.run_spent == pytest.approx(0.375) and budget.bookings[0].actual is None and budget.bookings[0].charged == 0.375


def test_settle_with_an_unknown_token_locks_the_budget(tmp_path: Path) -> None:
    budget = _budget(tmp_path)
    _, token = budget.reserve(0.1)
    _write_book(budget.ledger.path)  # das Buch wurde zurückgesetzt: die Vormerkung fehlt
    budget.settle(token, 0.05)
    assert budget.exhausted() == "budget_ledger"


def _reserve_then_die(path: str, upper: float) -> None:
    budget = SpendBudget(1.0, 3.0, SpendLedger(Path(path), _fixed_day))
    reason, token = budget.reserve(upper)
    assert reason is None and token
    os._exit(0)  # kein Abschluss: der Prozess stirbt zwischen Vormerkung und Buchung


def test_a_reservation_without_settlement_counts_fully_at_the_next_start(tmp_path: Path) -> None:
    path = _write_book(tmp_path / "ledger.json")
    proc = multiprocessing.get_context("spawn").Process(target=_reserve_then_die, args=(str(path), 0.9))
    proc.start()
    proc.join(120)
    assert proc.exitcode == 0
    assert len(_book(path)["open"]) == 1
    nxt = SpendBudget(1.0, 1.0, SpendLedger(path, _fixed_day))
    assert nxt.day_total() == pytest.approx(0.9)  # die Vormerkung zählt voll
    assert nxt.reserve(0.1) == ("budget_day", None)  # 0,9 + 0,1 >= 1,0; ohne die offene Vormerkung ginge es durch


def test_a_failed_settlement_locks_the_run_and_the_reservation_stays_open(tmp_path: Path, monkeypatch) -> None:
    budget = _budget(tmp_path)
    _, token = budget.reserve(0.5)

    def failing_replace(src, dst) -> None:
        raise PermissionError("kein Schreibrecht")

    monkeypatch.setattr("scout_research.agent.spend.os.replace", failing_replace)
    budget.settle(token, 0.1)
    monkeypatch.undo()
    assert budget.exhausted() == "budget_ledger"
    assert budget.run_spent == pytest.approx(0.1)  # der Lauf zählt trotzdem
    assert _book(budget.ledger.path)["open"][token]["upper"] == 0.5  # und im Buch zählt die Vormerkung voll


def test_ctrl_c_during_the_settlement_locks_the_run_and_propagates(tmp_path: Path, monkeypatch) -> None:
    budget = _budget(tmp_path)
    _, token = budget.reserve(0.5)

    def boom(*args) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(budget.ledger, "settle", boom)
    with pytest.raises(KeyboardInterrupt):
        budget.settle(token, 0.1)
    assert budget.exhausted() == "budget_ledger"


def test_a_failed_reservation_write_locks_the_run_and_calls_nothing(tmp_path: Path, monkeypatch) -> None:
    budget = _budget(tmp_path)
    monkeypatch.setattr("scout_research.agent.spend.os.replace", lambda a, b: (_ for _ in ()).throw(PermissionError("x")))
    assert budget.reserve(0.1) == ("budget_ledger", None)
    monkeypatch.undo()
    assert budget.exhausted() == "budget_ledger"
    assert _book(budget.ledger.path)["open"] == {}


# --- Loop -----------------------------------------------------------------------------------------------------------------


def test_the_loop_reserves_before_the_call_and_settles_with_the_actual_cost(tmp_path: Path) -> None:
    budget = _budget(tmp_path)
    seen: list[tuple[int, float]] = []

    def step(request):
        seen.append((budget.ledger.open_count(), budget.ledger.day_total()))
        return say("Hallo", usage=_SMALL)

    run = Run(standard_world(), [step], budget=budget)
    run.say("Frage")
    upper = _expected_first_upper(_first_request("Frage"))
    assert seen == [(1, pytest.approx(upper))]  # während des Aufrufs steht die Obergrenze im Buch
    assert budget.ledger.open_count() == 0 and budget.ledger.day_total() == pytest.approx(_SMALL_COST)
    event = next(e for e in run.loop.events if e["event"] == "model_call")
    assert event["charged_usd"] == pytest.approx(_SMALL_COST) == pytest.approx(event["cost_usd"])
    assert [b.actual for b in budget.bookings] == [pytest.approx(_SMALL_COST)]


def test_a_failed_call_without_usage_books_the_upper_bound_and_the_trace_says_so(tmp_path: Path) -> None:
    budget = _budget(tmp_path)
    run = Run(standard_world(), [ModelCallError("unavailable")], budget=budget)
    run.say("Frage")
    upper = _expected_first_upper(_first_request("Frage"))
    error = next(e for e in run.loop.events if e["event"] == "model_error")
    assert error["input_tokens"] is None and error["cost_usd"] == 0.0 and error["charged_usd"] == pytest.approx(upper)
    assert budget.ledger.day_total() == pytest.approx(upper) and budget.run_spent == pytest.approx(upper)
    assert run.loop.session_cost == 0.0  # die Sitzungskosten sind unverändert: nur das Buch trägt die Obergrenze
    assert budget.ledger.open_count() == 0


def test_a_failed_call_with_known_usage_books_the_actual_cost(tmp_path: Path) -> None:
    budget = _budget(tmp_path)
    run = Run(standard_world(), [ModelCallError("stalled", usage=_SMALL, usage_estimated=True)], budget=budget)
    run.say("Frage")
    error = next(e for e in run.loop.events if e["event"] == "model_error")
    assert error["charged_usd"] == pytest.approx(_SMALL_COST) == pytest.approx(error["cost_usd"])
    assert budget.ledger.day_total() == pytest.approx(_SMALL_COST)


def test_without_a_budget_the_events_carry_the_session_cost_as_charged(tmp_path: Path) -> None:
    run = Run(standard_world(), [say("Hallo", usage=_SMALL), ModelCallError("unavailable")], budget=None)
    run.say("a")
    run.say("b")
    call = next(e for e in run.loop.events if e["event"] == "model_call")
    error = next(e for e in run.loop.events if e["event"] == "model_error")
    assert call["charged_usd"] == call["cost_usd"] and error["charged_usd"] == 0.0


def test_a_reservation_that_crosses_the_limit_means_no_call_and_no_open_entry(tmp_path: Path) -> None:
    upper = _expected_first_upper(_first_request("Frage"))
    budget = _budget(tmp_path, run=upper)
    run = Run(standard_world(), [], budget=budget)
    result = run.say("Frage")
    assert result.reason == "budget_run" and run.client.requests == [] and budget.ledger.open_count() == 0


# --- Schema ---------------------------------------------------------------------------------------------------------------

_CALL = {"event": "model_call", "stop_reason": "end_turn", "request_id": None, "model": "m", "input_tokens": 1,
         "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "cost_usd": 0.0,
         "charged_usd": 0.0, "session_cost_usd": 0.0, "tool_choice": "auto", "messages": 1, "latency_s": 0.1,
         "upper_input_tokens": 5}
_ERROR = {"event": "model_error", "kind": "unavailable", "error_class": None, "status_code": None, "request_id": None,
          "input_tokens": None, "output_tokens": None, "cache_read_input_tokens": None, "cache_creation_input_tokens": None,
          "cost_usd": 0.0, "charged_usd": 0.5, "usage_estimated": False, "session_cost_usd": 0.0}


@pytest.mark.parametrize("event", [_CALL, _ERROR])
def test_the_schema_requires_charged_usd_as_a_number(event: dict) -> None:
    validate_loop_event(event)
    without = {k: v for k, v in event.items() if k != "charged_usd"}
    for bad in (without, {**event, "charged_usd": "1"}, {**event, "charged_usd": None}):
        with pytest.raises(TraceSchemaError):
            validate_loop_event(bad)


# --- 6. Stillstandswächter (L-27) -----------------------------------------------------------------------------------------


def test_the_usage_of_the_first_event_is_counted_before_the_stall_check() -> None:
    clock = ManualClock()
    stream = _Stream([("message_start", 61.0, {"message_usage": _START})], _Final([]), clock)  # erstes Ereignis nach 61 s
    with pytest.raises(ModelCallError) as exc:
        AnthropicAdapter(_Sdk(stream), clock=clock).create(_request(max_tokens=4000), lambda k: None)
    error = exc.value
    assert error.kind == "stalled" and error.usage is not None
    assert error.usage == Usage(1200, 4000, 300, 50) and error.usage_estimated is True


# --- 7. Exklusive Prozesssperre (L-24) ------------------------------------------------------------------------------------

_HOLDER = ("import sys, time\nfrom pathlib import Path\nfrom scout_research.agent.spend import LiveLock\n"
           "with LiveLock(Path(sys.argv[1])):\n    print('locked', flush=True)\n    time.sleep(60)\n")


def _holder(directory: Path) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(directory)], stdout=subprocess.PIPE, text=True, env=env)
    assert proc.stdout is not None and proc.stdout.readline() == "locked\n"
    return proc


@contextlib.contextmanager
def _within(seconds: float):
    """Zeitlimit für Tests, die ohne `LOCK_NB` ewig blockierten: `SIGALRM` bricht den blockierten `flock` ab."""
    def expired(signum, frame):
        raise AssertionError(f"blockiert länger als {seconds} s (Sperre ohne LOCK_NB?)")

    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def test_the_live_lock_is_exclusive_non_blocking_and_released_on_exit(tmp_path: Path) -> None:
    directory = _private_dir(tmp_path / "d")
    with spend.LiveLock(directory):
        started = time.monotonic()
        with _within(5.0), pytest.raises(spend.LiveLockBusy):
            with spend.LiveLock(directory):
                pytest.fail("die zweite Sperre darf nicht greifen")
        assert time.monotonic() - started < 2.0
    with spend.LiveLock(directory):
        pass  # frei nach dem Verlassen


def test_a_lock_held_by_another_process_is_busy_and_free_after_it_ends(tmp_path: Path) -> None:
    directory = _private_dir(tmp_path / "d")
    proc = _holder(directory)
    try:
        started = time.monotonic()
        with _within(5.0), pytest.raises(spend.LiveLockBusy):
            spend.LiveLock(directory).__enter__()
        assert time.monotonic() - started < 2.0
    finally:
        proc.kill()
        proc.wait(10)
    with spend.LiveLock(directory):  # der Kernel gibt die Sperre mit dem Prozess frei
        pass


def test_the_live_lock_refuses_an_insecure_or_missing_directory(tmp_path: Path) -> None:
    loose = tmp_path / "loose"
    loose.mkdir()
    os.chmod(loose, 0o755)
    for target in (loose, tmp_path / "missing"):
        with pytest.raises(LedgerError):
            spend.LiveLock(target).__enter__()


def test_a_second_live_run_fails_at_the_lock_before_settings_budget_factory_or_output(tmp_path: Path, capsys) -> None:
    proc = _holder(spend.ledger_dir())
    try:
        live = Live(tmp_path)
        with _within(10.0):
            assert live.run() == 2
    finally:
        proc.kill()
        proc.wait(10)
    err = capsys.readouterr().err
    assert err.strip() == runner.LOCK_BUSY_TEXT == "Live-Modus: Ein anderer Live-Lauf läuft gerade (Sperre belegt)."
    assert live.factory_calls == [] and live.settings_calls == 0 and live.input_calls == 0 and not live.out.exists()


def test_the_lock_comes_after_the_environment_checks_and_before_the_settings(tmp_path: Path, capsys) -> None:
    proc = _holder(spend.ledger_dir())
    try:
        live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": "kurz"})
        assert live.run() == 2
    finally:
        proc.kill()
        proc.wait(10)
    assert runner.KEY_FORM_TEXT in capsys.readouterr().err  # die Umgebungsprüfung kommt zuerst


def test_the_lock_is_held_for_the_whole_set_and_released_afterwards(tmp_path: Path, capsys) -> None:
    during: list[str] = []

    def factory(scenario, run):
        try:
            with spend.LiveLock():
                during.append("free")
        except spend.LiveLockBusy:
            during.append("busy")
        return runner.dry_client(scenario, run)

    live = Live(tmp_path, factory=factory)
    assert live.run() == 0
    assert during == ["busy"] * 3
    with spend.LiveLock():
        pass


def test_the_lock_is_released_when_the_run_is_refused_after_the_lock(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path, answer="nein")
    assert live.run() == 2
    with spend.LiveLock():
        pass


# --- 8. Harter Abgleich (L-28) --------------------------------------------------------------------------------------------


def _call(cost: float, charged: float | None = None) -> SimpleNamespace:
    return SimpleNamespace(event="model_call", cost_usd=cost, charged_usd=cost if charged is None else charged, input_tokens=10)


def _err(cost: float, charged: float, input_tokens: int | None) -> SimpleNamespace:
    return SimpleNamespace(event="model_error", cost_usd=cost, charged_usd=charged, input_tokens=input_tokens)


def _end(total: float) -> SimpleNamespace:
    return SimpleNamespace(event="end", session_cost_usd=total)


def _b(actual: float | None, upper: float = 0.5) -> spend.Booking:
    return spend.Booking(actual, upper, upper if actual is None else actual)


def test_the_reconciliation_accepts_a_consistent_run() -> None:
    events = [_call(0.25), _err(0.0, 0.5, None), _err(0.125, 0.125, 100), _end(0.375)]
    bookings = [_b(0.25), _b(None, 0.5), _b(0.125)]
    assert runner.cost_reconciliation(bookings, events) is None
    assert runner.cost_reconciliation([], [_end(0.0)]) is None


@pytest.mark.parametrize("case", ["count", "sum", "no_usage", "charged", "no_end", "open"])
def test_the_reconciliation_flags_every_kind_of_deviation(case: str) -> None:
    events = [_call(0.25), _err(0.0, 0.5, None), _end(0.25)]
    bookings = [_b(0.25), _b(None, 0.5)]
    open_in_run = 0
    if case == "count":
        bookings = bookings[:1]
    elif case == "sum":
        bookings[0] = _b(0.26)
    elif case == "no_usage":
        bookings[1] = _b(0.0, 0.5)
    elif case == "charged":
        bookings[1] = spend.Booking(None, 0.5, 0.75)
    elif case == "no_end":
        events = events[:-1]
    else:
        open_in_run = 1
    reason = runner.cost_reconciliation(bookings, events, open_in_run)
    assert reason is not None and reason.startswith("Kostenabgleich: ")


def test_the_reconciliation_tolerates_float_noise_only() -> None:
    assert runner.cost_reconciliation([_b(0.25 + 1e-12)], [_call(0.25), _end(0.25)]) is None
    assert runner.cost_reconciliation([_b(0.25 + 1e-6)], [_call(0.25), _end(0.25)]) is not None


class _Tampered(SpendBudget):
    mode = "none"

    def settle(self, token, actual_usd):
        charged = super().settle(token, actual_usd)
        if self.mode == "drop":
            self.bookings.pop()
        elif self.mode == "amount":
            last = self.bookings[-1]
            self.bookings[-1] = last._replace(actual=(last.actual or 0.0) + 0.01, charged=last.charged + 0.01)
        elif self.mode == "charged":
            self.bookings[-1] = self.bookings[-1]._replace(charged=self.bookings[-1].charged + 0.01)
        elif self.mode == "no_usage":
            self.bookings[-1] = self.bookings[-1]._replace(actual=None)
        return charged


@pytest.mark.parametrize("mode", ["none", "drop", "amount", "charged", "no_usage"])
def test_the_runner_marks_a_run_invalid_when_a_booking_does_not_match_the_trace(tmp_path: Path, capsys, mode: str) -> None:
    ledger_path = _write_book(tmp_path / "l.json")
    code = main([*SCENARIO, "--out", str(tmp_path / "out")], env={},
                budget_factory=lambda: _Tampered(1.0, 3.0, SpendLedger(ledger_path)) if mode == "none" else _tampered(mode, ledger_path))
    report = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    invalid = report["scenarios"]["b03_ueberspringen"]["invalid"]
    if mode == "none":
        assert code == 0 and invalid == [] and report["cost_reconciliation"] == []
        return
    assert code == 7 and len(invalid) == 1 and invalid[0]["reason"].startswith("Kostenabgleich: ")  # Abbruch des Satzes (H-2)
    assert len(report["cost_reconciliation"]) == 1 and len(report["scenarios"]["b03_ueberspringen"]["not_run"]) == 2
    assert "Kostenabgleich" in (tmp_path / "out" / "report.md").read_text(encoding="utf-8")


def _tampered(mode: str, ledger_path: Path) -> SpendBudget:
    budget = _Tampered(1.0, 3.0, SpendLedger(ledger_path))
    budget.mode = mode
    return budget


def test_a_honest_live_run_passes_the_reconciliation(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)
    assert live.run() == 0
    report = json.loads((live.out / "report.json").read_text(encoding="utf-8"))
    assert report["cost_reconciliation"] == [] and report["not_checkable_runs"] == 0


# --- 9. Vorschau ----------------------------------------------------------------------------------------------------------


def test_the_preview_shows_the_place_of_the_book_and_the_number_of_open_reservations(tmp_path: Path, capsys) -> None:
    ledger_path = _write_book(tmp_path / "ledger.json", {}, {"t1": {"day": "2026-11-05", "upper": 0.1},
                                                             "t2": {"day": "2026-11-04", "upper": 0.2}})
    live = Live(tmp_path)
    budget = SpendBudget(1.0, 3.0, SpendLedger(ledger_path, _Day()))
    assert main([*SCENARIO, "--live", "--out", str(live.out)], live_client_factory=live.factory, budget_factory=lambda: budget,
                env=live.env, isatty=live._isatty, input_fn=live._input, settings_loader=live._settings_loader) == 0
    shown = capsys.readouterr().out
    assert f"Kostenbuch: {ledger_path}" in shown and "Offene Vormerkungen: 2" in shown
