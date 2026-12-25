"""TA-2, Runde 2 (Review): Abgleich gegen das BUCH (H-1), Abbruch und Exit 7 (H-2), Abgleich in allen Pfaden (M-1), Neuanlage nur mit
Terminal, Eingabe und ohne Spuren (M-2), Reihenfolge in `settle` (N-2), Pflicht der Sperre (N-4), Höchstwerte im Schätzer (N-5),
UTC in den Texten (N-6) und weitere Lücken (N-7)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import time
from contextlib import suppress
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import eval.run_scenarios as runner
from eval.run_scenarios import main
from eval.scenarios import load_all
from scout_research.agent import spend, texts
from scout_research.agent.budgets import Usage
from scout_research.agent.model_client import ModelCallError, ModelResponse, ScriptedModelClient
from scout_research.agent.spend import Booking, LedgerError, SpendBudget, SpendLedger
from tests.unit.loop_harness import Run, say
from tests.unit.test_eval_live import SCENARIO, Live, _clean_project, _local_prices, _no_sdk_import  # noqa: F401 — Fixtures der Datei
from tests.unit.test_spend_ledger_ta2 import (_Day, _Tampered, _book, _budget, _init_script, _private_dir, _SMALL, _tampered,
                                              _write_book)
from tests.unit.tool_world import standard_world

ROOT = Path(__file__).resolve().parents[2]
WRONG_DAY = "2026-01-01"


class _BadLedger(SpendLedger):
    """Ein Buch, das beim Abschließen falsch schreibt (Fehler im Buch, nicht in den Zählern des Loops)."""

    mode = "ok"

    def settle(self, token: str, amount_usd: float) -> None:
        if self.mode == "zero":
            super().settle(token, 0.0)
        elif self.mode == "wrong_day":
            old = json.loads(self.path.read_text(encoding="utf-8"))["days"]
            super().settle(token, amount_usd)
            data = json.loads(self.path.read_text(encoding="utf-8"))
            touched = next(d for d, v in data["days"].items() if v != old.get(d, 0.0))  # der Tag, in den gebucht wurde
            data["days"][WRONG_DAY] = data["days"].get(WRONG_DAY, 0.0) + data["days"].pop(touched)
            self.path.write_text(json.dumps(data), encoding="utf-8")
            os.chmod(self.path, 0o600)
        elif self.mode == "shuffle":  # Summe und Tag des Laufs stimmen, aber 0,5 $ wandern zwischen zwei fremden Tagen
            super().settle(token, amount_usd)
            data = json.loads(self.path.read_text(encoding="utf-8"))
            data["days"]["2026-01-01"] -= 0.5
            data["days"]["2026-01-02"] += 0.5
            self.path.write_text(json.dumps(data), encoding="utf-8")
            os.chmod(self.path, 0o600)
        elif self.mode == "skip":
            return
        elif self.mode == "raises":
            raise LedgerError("Buch nicht schreibbar")
        else:
            super().settle(token, amount_usd)


def _bad_budget(path: Path, mode: str) -> SpendBudget:
    ledger = _BadLedger(path)
    ledger.mode = mode
    return SpendBudget(1.0, 3.0, ledger)


def _scenarios() -> list:
    return [s for s in load_all() if s.scenario_id == "b03_ueberspringen"]


# --- H-1: der Abgleich liest das Buch -------------------------------------------------------------------------------------


@pytest.mark.parametrize(("mode", "prefix"), [
    ("zero", "Kostenabgleich: Buchsumme des Laufs"),
    ("wrong_day", "Kostenabgleich: Tagessumme 2026-"),
    ("skip", r"Kostenabgleich: \d+ Vormerkungen dieses Laufs sind im Buch noch offen"),
    ("raises", r"Kostenabgleich: \d+ Vormerkungen dieses Laufs sind im Buch noch offen"),
])
def test_a_wrong_write_in_the_book_itself_fails_the_reconciliation(tmp_path: Path, capsys, mode: str, prefix: str) -> None:
    book = _write_book(tmp_path / "l.json")
    code = main([*SCENARIO, "--out", str(tmp_path / "out")], env={}, budget_factory=lambda: _bad_budget(book, mode))
    report = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    assert code == 7 and len(report["cost_reconciliation"]) == 1
    assert re.match(prefix, report["cost_reconciliation"][0]["reason"])


def test_the_book_state_of_a_run_is_read_from_the_file(tmp_path: Path) -> None:
    budget = _budget(tmp_path)
    before = budget.book_state()
    _, token = budget.reserve(0.5)
    mid = budget.book_state()
    budget.settle(token, 0.25)
    after = budget.book_state()
    assert (before.total, before.days, before.open_tokens) == (0.0, {}, frozenset())
    assert mid.open_tokens == {token} and mid.total == pytest.approx(0.5) and mid.days == {}
    assert after.total == pytest.approx(0.25) and after.days == {"2026-11-05": pytest.approx(0.25)} and after.open_tokens == frozenset()
    assert budget.tokens == [token]
    (tmp_path / "ledger.json").unlink()
    assert budget.book_state() is None


def test_an_honest_dry_run_passes_the_book_checks(tmp_path: Path, capsys) -> None:
    book = _write_book(tmp_path / "l.json")
    assert main([*SCENARIO, "--out", str(tmp_path / "out")], env={}, budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(book))) == 0
    assert _book(book)["open"] == {} and sum(_book(book)["days"].values()) > 0


@pytest.mark.parametrize("case", ["tokens", "total", "today", "unreadable"])
def test_each_book_check_names_its_exact_cause(case: str) -> None:
    events = [SimpleNamespace(event="model_call", cost_usd=0.25, charged_usd=0.25, input_tokens=1),
              SimpleNamespace(event="end", session_cost_usd=0.25)]
    bookings = [Booking(0.25, 0.5, 0.25, "2026-11-05")]
    good = dict(book_delta=0.25, day_deltas={"2026-11-05": 0.25}, open_in_book=0)
    assert runner.cost_reconciliation(bookings, events, **good) is None
    if case == "tokens":
        assert runner.cost_reconciliation(bookings, events, **{**good, "open_in_book": 2}) == \
            "Kostenabgleich: 2 Vormerkungen dieses Laufs sind im Buch noch offen"
    elif case == "total":
        assert runner.cost_reconciliation(bookings, events, **{**good, "book_delta": 0.0}) == \
            "Kostenabgleich: Buchsumme des Laufs 0.000000000 weicht von den Beträgen im Trace 0.250000000 ab"
    elif case == "today":
        assert runner.cost_reconciliation(bookings, events, **{**good, "day_deltas": {"2026-11-05": 0.0}}) == \
            "Kostenabgleich: Tagessumme 2026-11-05 0.000000000 weicht von den Beträgen im Trace 0.250000000 ab"
    else:
        assert runner.cost_reconciliation(bookings, events, book_delta=None, day_deltas=None, open_in_book=0, book_checked=True) == \
            "Kostenabgleich: Kostenbuch vor oder nach dem Lauf nicht lesbar"


# --- Abgleich einzeln, Ursache exakt (N-7) --------------------------------------------------------------------------------


def _call(cost: float, charged: float | None = None) -> SimpleNamespace:
    return SimpleNamespace(event="model_call", cost_usd=cost, charged_usd=cost if charged is None else charged, input_tokens=10)


def _err(cost: float, charged: float, input_tokens: int | None) -> SimpleNamespace:
    return SimpleNamespace(event="model_error", cost_usd=cost, charged_usd=charged, input_tokens=input_tokens)


def _end(total: float) -> SimpleNamespace:
    return SimpleNamespace(event="end", session_cost_usd=total)


@pytest.mark.parametrize(("case", "expected"), [
    ("count", "Kostenabgleich: 1 Buchungen, aber 2 Modellereignisse im Trace"),
    ("open", "Kostenabgleich: 1 offene Vormerkungen des Laufs"),
    ("no_end", "Kostenabgleich: kein Abschluss-Ereignis im Trace"),
    ("sum", "Kostenabgleich: Summe der Istwerte 0.260000000 weicht von der Sitzungssumme 0.250000000 ab"),
    ("no_usage", "Kostenabgleich: 0 Buchungen ohne Nutzung, aber 1 Fehler ohne Nutzung im Trace"),
    ("charged", "Kostenabgleich: gebuchte Summe 1.000000000 weicht von der Summe im Trace 0.750000000 ab"),
])
def test_every_reconciliation_check_reports_exactly_its_own_cause(case: str, expected: str) -> None:
    events = [_call(0.25), _err(0.0, 0.5, None), _end(0.25)]
    bookings = [Booking(0.25, 0.5, 0.25), Booking(None, 0.5, 0.5)]
    open_in_run = 0
    if case == "count":
        bookings = bookings[:1]
    elif case == "open":
        open_in_run = 1
    elif case == "no_end":
        events = events[:-1]
    elif case == "sum":
        bookings[0] = Booking(0.26, 0.5, 0.26)
    elif case == "no_usage":
        bookings[1] = Booking(0.0, 0.5, 0.0)
        events[1] = _err(0.0, 0.0, None)
    else:
        bookings[1] = Booking(None, 0.5, 0.75)
    assert runner.cost_reconciliation(bookings, events, open_in_run) == expected


# --- H-2: Abbruch des Satzes und Exit 7 -----------------------------------------------------------------------------------


def test_a_cost_deviation_in_run_one_aborts_the_set_with_exit_7(tmp_path: Path, capsys) -> None:
    book = _write_book(tmp_path / "l.json")
    out = tmp_path / "out"
    code = main([*SCENARIO, "--out", str(out)], env={}, budget_factory=lambda: _tampered("drop", book))
    assert code == 7 == runner.EXIT_COST
    err = capsys.readouterr().err
    assert runner.COST_ABORT_TEXT == "Kostenbuch und Trace weichen ab; Satz abgebrochen. Siehe Bericht." and runner.COST_ABORT_TEXT in err
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    summary = data["scenarios"]["b03_ueberspringen"]
    assert len(summary["invalid"]) == 1 and len(summary["not_run"]) == 2 and data["aborted"] is not None
    text = (out / "report.md").read_text(encoding="utf-8")
    cost_section = text.split("## Kostenabgleich")[1].split("\n## ")[0]
    assert "Exit 5" not in cost_section and "Exit 7" in cost_section


def test_exit_7_ranks_above_hard_failures_aborts_and_invalid_runs_and_below_a_secret(tmp_path: Path, monkeypatch, capsys) -> None:
    real = runner.evaluate_run

    def failing(path, scenario, **kw):
        verdict = real(path, scenario, **kw)
        verdict.hard_failures.append("B3: erfunden für den Test")
        return verdict

    monkeypatch.setattr(runner, "evaluate_run", failing)
    book = _write_book(tmp_path / "l.json")
    assert main([*SCENARIO, "--out", str(tmp_path / "a")], env={}, budget_factory=lambda: _tampered("drop", book)) == 7
    monkeypatch.setattr(runner, "scan_findings", lambda paths, secrets, **kw: [SimpleNamespace(kind="secret", path=tmp_path / "b" / "x")])
    capsys.readouterr()
    assert main([*SCENARIO, "--out", str(tmp_path / "b")], env={}, budget_factory=lambda: _tampered("drop", book)) == 6
    err = capsys.readouterr().err  # Exit 6 aus dem Fund, nicht aus einem gescheiterten Scan
    assert runner.SECRET_FOUND_TEXT.format(files="x") in err and runner.SCAN_FAILED_TEXT not in err


def test_the_module_documents_exit_7_and_its_rank() -> None:
    assert "6 vor 7 vor 3 vor 4 vor 5 vor 0" in runner.__doc__ and "7 Kostenbuch" in runner.__doc__


# --- M-1: Abgleich in allen Pfaden mit Budget -----------------------------------------------------------------------------


def test_an_exception_that_is_not_a_model_call_error_leaves_an_open_reservation_that_is_reported(tmp_path: Path) -> None:
    def explode(request):
        raise RuntimeError("Programmfehler nach der Vormerkung")

    book = _write_book(tmp_path / "l.json")
    result = runner.run_set(_scenarios(), 3, tmp_path / "out", test_client_factory=lambda s, r: ScriptedModelClient([explode]),
                            budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(book)))
    first = result.records[0]
    assert first.cost_mismatch is not None and "Vormerkungen" in first.cost_mismatch
    assert result.aborted is not None and all(r.status == "nicht gelaufen" for r in result.records[1:])
    assert result.cost_aborted is True


def test_the_book_check_also_runs_when_the_run_raised_and_stays_separate_from_the_reason(tmp_path: Path, monkeypatch) -> None:
    real = runner.run_case

    def crashing(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("nach dem Lauf")

    monkeypatch.setattr(runner, "run_case", crashing)
    book = _write_book(tmp_path / "l.json")
    result = runner.run_set(_scenarios(), 3, tmp_path / "out", budget_factory=lambda: _bad_budget(book, "zero"))
    first = result.records[0]
    assert first.reason == "Ausnahme im Lauf: RuntimeError"  # der Grund des Laufs bleibt
    assert first.cost_mismatch is not None and first.cost_mismatch.startswith("Kostenabgleich: Buchsumme des Laufs")
    assert result.cost_aborted and [r.status for r in result.records[1:]] == ["nicht gelaufen"] * 2


def test_the_book_check_runs_for_an_invalid_verdict_too(tmp_path: Path, monkeypatch) -> None:
    real = runner.evaluate_run

    def invalid(path, scenario, **kw):
        verdict = real(path, scenario, **kw)
        verdict.valid, verdict.error = False, "erfunden ungültig"
        return verdict

    monkeypatch.setattr(runner, "evaluate_run", invalid)
    book = _write_book(tmp_path / "l.json")
    result = runner.run_set(_scenarios(), 3, tmp_path / "out", budget_factory=lambda: _bad_budget(book, "zero"))
    first = result.records[0]
    assert first.reason == "erfunden ungültig" and first.cost_mismatch.startswith("Kostenabgleich: Buchsumme des Laufs")
    assert result.cost_aborted


def test_an_honest_invalid_run_without_a_deviation_does_not_abort(tmp_path: Path, monkeypatch) -> None:
    real = runner.evaluate_run

    def invalid(path, scenario, **kw):
        verdict = real(path, scenario, **kw)
        verdict.valid, verdict.error = False, "erfunden ungültig"
        return verdict

    monkeypatch.setattr(runner, "evaluate_run", invalid)
    book = _write_book(tmp_path / "l.json")
    result = runner.run_set(_scenarios(), 3, tmp_path / "out", budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(book)))
    assert not result.cost_aborted and all(r.cost_mismatch is None for r in result.records) and len(result.records) == 3


def test_the_reconciliation_after_an_interrupt_of_the_call_is_consistent(tmp_path: Path) -> None:
    def factory(scenario, run):
        client = runner.dry_client(scenario, run)
        client._steps.insert(0, ModelCallError("interrupted", usage=Usage(1000, 50), usage_estimated=True))
        return client

    book = _write_book(tmp_path / "l.json")
    result = runner.run_set(_scenarios(), 3, tmp_path / "out", test_client_factory=factory,
                            budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(book)))
    assert not result.cost_aborted and all(r.cost_mismatch is None for r in result.records)


# --- N-4: Sperre als Pflichtparameter -------------------------------------------------------------------------------------


def test_the_live_body_refuses_to_run_without_the_held_lock() -> None:
    args = runner._parser().parse_args(["--live"])
    with pytest.raises(ValueError):
        runner._run_checked(args, None, None, None, None, None, None, None, lock=None)
    dry = runner._parser().parse_args(["--runs", "1"])  # ohne Live-Modus braucht es keine Sperre; hier bricht schon die Läufe-Prüfung ab
    assert runner._run_checked(dry, None, None, None, None, {}, None, None, lock=None) == 2


# --- M-2: Neuanlage nur mit Terminal, Eingabe und ohne Spuren ----------------------------------------------------------------


def _ok(**kw):
    return dict(isatty=lambda: True, input_fn=lambda prompt: "NEU", **kw)


def test_the_init_script_needs_a_terminal_and_the_typed_word(tmp_path: Path, capsys) -> None:
    script = _init_script()
    target = tmp_path / ".scout-research"
    assert script.main([], directory=target, isatty=lambda: False, input_fn=lambda p: "NEU") == 5
    assert script.NO_TTY_TEXT in capsys.readouterr().err and not target.exists()
    for answer in ("neu", "NEU ", "ja", "", " NEU"):
        assert script.main([], directory=target, isatty=lambda: True, input_fn=lambda p, a=answer: a) == 6
        assert script.NOT_CONFIRMED_TEXT in capsys.readouterr().err
    assert not (target / "spend_ledger.json").exists()
    for error in (EOFError(), KeyboardInterrupt()):
        def raising(prompt, e=error):
            raise e

        assert script.main([], directory=target, isatty=lambda: True, input_fn=raising) == 6
    assert not (target / "spend_ledger.json").exists()
    assert script.main([], directory=target, **_ok()) == 0 and (target / "spend_ledger.json").is_file()


@pytest.mark.parametrize("name", ["live.lock", "spend_ledger.json.lock", "spend_ledger.json.abc.tmp", "irgendwas"])
def test_the_init_script_refuses_a_directory_with_traces_of_an_earlier_book(tmp_path: Path, capsys, name: str) -> None:
    script = _init_script()
    target = _private_dir(tmp_path / ".scout-research")
    (target / name).write_text("", encoding="utf-8")
    asked: list[str] = []
    assert script.main([], directory=target, isatty=lambda: True, input_fn=lambda p: asked.append(p) or "NEU") == 4
    assert script.TRACES_TEXT in capsys.readouterr().err and asked == []  # keine Frage bei verweigerter Neuanlage
    assert sorted(p.name for p in target.iterdir()) == [name]


def test_the_init_script_accepts_an_existing_empty_directory(tmp_path: Path) -> None:
    script = _init_script()
    target = _private_dir(tmp_path / ".scout-research")
    assert script.main([], directory=target, **_ok()) == 0


# --- N-2: Reihenfolge in settle -----------------------------------------------------------------------------------------


class _InterruptAfterDelete(dict):
    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        raise KeyboardInterrupt


class _InterruptingList(list):
    def append(self, item) -> None:
        raise KeyboardInterrupt


@pytest.mark.parametrize("where", ["after_delete", "append", "ledger"])
def test_an_interrupt_in_settle_never_drops_a_paid_call_from_the_run_counter(tmp_path: Path, monkeypatch, where: str) -> None:
    budget = _budget(tmp_path)
    _, token = budget.reserve(0.5)
    if where == "after_delete":
        budget._open = _InterruptAfterDelete(budget._open)
    elif where == "append":
        budget.bookings = _InterruptingList()
    else:
        monkeypatch.setattr(budget.ledger, "settle", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        budget.settle(token, 0.25)
    assert budget.run_spent + sum(budget._open.values()) >= 0.25  # bezahlt und gezählt, in jedem Fall
    assert budget.exhausted() == "budget_ledger"  # Buchung ungewiss: gesperrt


def test_a_successful_settle_leaves_the_budget_unlocked_and_a_failed_one_locked(tmp_path: Path) -> None:
    budget = _budget(tmp_path)
    _, token = budget.reserve(0.5)
    budget.settle(token, 0.25)
    assert budget.exhausted() is None and budget.open_reservations == 0
    _write_book(budget.ledger.path)
    _, token = budget.reserve(0.1)
    _write_book(budget.ledger.path)  # Vormerkung weg: Buch ungültig für diesen Abschluss
    budget.settle(token, 0.05)
    assert budget.exhausted() == "budget_ledger"


def test_a_successful_settle_does_not_unlock_a_budget_locked_by_an_earlier_failure(tmp_path: Path, monkeypatch) -> None:
    budget = _budget(tmp_path)
    _, a = budget.reserve(0.3)
    _, b = budget.reserve(0.3)
    real_settle = budget.ledger.settle

    def fail_once(token: str, amount_usd: float) -> None:
        monkeypatch.setattr(budget.ledger, "settle", real_settle)
        raise LedgerError("Buch nicht schreibbar")

    monkeypatch.setattr(budget.ledger, "settle", fail_once)
    budget.settle(a, 0.1)
    assert budget.exhausted() == "budget_ledger"
    budget.settle(b, 0.1)
    assert list(json.loads(budget.ledger.path.read_text(encoding="utf-8"))["open"]) == [a]  # b ist im Buch abgeschlossen
    assert budget.exhausted() == "budget_ledger"  # die frühere Sperre bleibt
    assert budget.reserve(0.1) == ("budget_ledger", None)


# --- N-5: Höchstwerte im Kostenschätzer -----------------------------------------------------------------------------------


def _estimator():
    spec = importlib.util.spec_from_file_location("estimate_cost_r2", ROOT / "scripts" / "estimate_cost.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("name", "value"), [("BUDGET_RUN_USD", "1.5"), ("BUDGET_DAY_USD", "3.5"), ("BUDGET_DAY_USD", "1000000")])
def test_the_estimator_knobs_reject_a_budget_above_the_maximum(monkeypatch, name: str, value: str) -> None:
    module = _estimator()
    monkeypatch.setenv(name, value)
    with pytest.raises(module.PricesError):
        module.load_knobs()


def test_the_estimator_knobs_accept_the_maximum_and_lower_values(monkeypatch) -> None:
    module = _estimator()
    monkeypatch.setenv("BUDGET_RUN_USD", "1.0")
    monkeypatch.setenv("BUDGET_DAY_USD", "0.5")
    knobs = module.load_knobs()
    assert (knobs.budget_run_usd, knobs.budget_day_usd) == (1.0, 0.5)


# --- N-6: UTC in den Texten -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["de", "en"])
def test_the_daily_budget_text_names_the_utc_day_without_digits(language: str) -> None:
    text = texts.user_text(language, "budget_day_closed")
    assert "UTC" in text and "orgen" not in text and "tomorrow" not in text and not any(ch.isdigit() for ch in text)


def test_the_preview_names_the_utc_day(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)
    assert live.run() == 0
    shown = capsys.readouterr().out
    assert "je Tag (UTC-Tag)" in shown and "Heute bereits gebucht oder vorgemerkt (UTC-Tag)" in shown


# --- N-7: weitere Lücken ----------------------------------------------------------------------------------------------------


class _FakeDatetime:
    """Ersatz für `spend.datetime`: `now(tz)` liefert den festen Augenblick, in `tz` umgerechnet."""

    instant = datetime(2026, 11, 6, 0, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz is not None else cls.instant.astimezone().replace(tzinfo=None)


def test_the_day_is_the_utc_day_even_with_a_local_time_zone_far_behind_utc(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        monkeypatch.setattr(spend, "datetime", _FakeDatetime)
        ledger = SpendLedger(_write_book(tmp_path / "l.json"))  # echte Standarduhr `_utc_today`
        _FakeDatetime.instant = datetime(2026, 11, 5, 23, 59, tzinfo=timezone.utc)  # in Los Angeles: 5. November, 15:59
        ledger.add(0.25)
        _FakeDatetime.instant = datetime(2026, 11, 6, 0, 1, tzinfo=timezone.utc)  # in Los Angeles noch der 5. November, 16:01
        ledger.add(0.5)
        assert _book(ledger.path)["days"] == {"2026-11-05": 0.25, "2026-11-06": 0.5}
        assert ledger.day_total() == pytest.approx(0.5)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_an_exception_nobody_catches_leaves_the_reservation_that_counts_at_the_next_read(tmp_path: Path) -> None:
    budget = _budget(tmp_path)

    def explode(request):
        raise RuntimeError("Programmfehler im Client")

    run = Run(standard_world(), [explode], budget=budget)
    with suppress(BaseException):
        run.say("Frage")
    assert budget.ledger.open_count() == 1
    later = SpendBudget(1.0, 3.0, SpendLedger(budget.ledger.path, _Day()))
    upper = next(iter(_book(budget.ledger.path)["open"].values()))["upper"]
    assert later.day_total() == pytest.approx(upper) and upper > 0


@pytest.mark.parametrize("content", [
    '{"version": 2, "days": {"2026-11-05": "x"}, "open": {}}',
    '{"version": 2, "days": {}, "open": {"t": {"day": "2026-11-05", "upper": Infinity}}}',
    '{"version": 2, "days": {}, "open": {"t": {"day": "2026-11-05", "upper": true}}}',
    '{"version": 2, "days": {}, "open": {"t": {"day": "2026-11-05", "upper": "x"}}}',
    '{"version": 2, "days": {}, "open": {"": {"day": "2026-11-05", "upper": 0.1}}}',
    '{"version": 2, "days": {"2026-13-45": 1.0}, "open": {}}'])
def test_more_malformed_values_in_format_2_are_ledger_errors(tmp_path: Path, content: str) -> None:
    path = tmp_path / "ledger.json"
    path.write_text(content)
    with pytest.raises(LedgerError):
        SpendLedger(path, _Day()).day_total()
