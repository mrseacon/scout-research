"""TA-2, Runde 3: Tagesvergleich je Tag (Lauf über 00:00 UTC), Übersprung bei unlesbarem Buch, Hinweis auf Programmfehler im Befund."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

import eval.run_scenarios as runner
from eval.run_scenarios import main
from scout_research.agent.model_client import ScriptedModelClient
from scout_research.agent.spend import SpendBudget, SpendLedger
from tests.unit.test_eval_live import SCENARIO, _clean_project, _local_prices, _no_sdk_import  # noqa: F401 — Fixtures der Datei
from tests.unit.test_spend_ledger_ta2 import _Day, _book, _tampered, _write_book
from tests.unit.test_spend_ledger_ta2_r2 import WRONG_DAY, _BadLedger, _scenarios

DAY_ONE, DAY_TWO = date(2026, 11, 5), date(2026, 11, 6)


def _midnight_client(day: _Day):
    """Test-Hook: Im ersten Aufruf des Satzes springt die Uhr zwischen Vormerkung und Abschluss über Mitternacht UTC."""
    flipped: list[bool] = []

    def factory(scenario, run):
        client = runner.dry_client(scenario, run)
        first = client._steps[0]

        def step(request):
            if not flipped:
                flipped.append(True)
                day.day = DAY_TWO
            return first

        client._steps[0] = step
        return client

    return factory


def test_an_honest_run_across_midnight_utc_passes_the_per_day_comparison(tmp_path: Path, capsys) -> None:
    book = _write_book(tmp_path / "l.json")
    day = _Day(DAY_ONE)
    code = main([*SCENARIO, "--out", str(tmp_path / "out")], env={}, test_client_factory=_midnight_client(day),
                budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(book, day)))
    report = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    assert code == 0 and report["cost_reconciliation"] == []
    days = _book(book)["days"]
    assert set(days) == {"2026-11-05", "2026-11-06"} and days["2026-11-05"] > 0  # die Buchung ging in den Tag der Vormerkung


def test_a_wrong_day_across_midnight_is_still_found(tmp_path: Path, capsys) -> None:
    book = _write_book(tmp_path / "l.json")
    day = _Day(DAY_ONE)

    def bad() -> SpendBudget:
        ledger = _BadLedger(book, day)
        ledger.mode = "wrong_day"
        return SpendBudget(1.0, 3.0, ledger)

    code = main([*SCENARIO, "--out", str(tmp_path / "out")], env={}, test_client_factory=_midnight_client(day), budget_factory=bad)
    assert code == 7


def test_a_change_on_a_day_the_run_did_not_touch_is_found(tmp_path: Path, capsys) -> None:
    """Die Gesamtsumme und der Tag des Laufs stimmen, aber 0,5 $ wandern zwischen zwei fremden Tagen: nur der Vergleich
    „alle anderen Tage unverändert“ sieht das."""
    book = _write_book(tmp_path / "l.json", {"2026-01-01": 1.0, "2026-01-02": 0.0})

    def shuffled() -> SpendBudget:
        ledger = _BadLedger(book)
        ledger.mode = "shuffle"
        return SpendBudget(1.0, 3.0, ledger)

    code = main([*SCENARIO, "--out", str(tmp_path / "out")], env={}, budget_factory=shuffled)
    report = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    assert code == 7 and report["cost_reconciliation"][0]["reason"].startswith("Kostenabgleich: Tagessumme 2026-01-0")


def test_an_unreadable_book_before_the_run_ends_with_exit_4_not_0_and_without_a_cost_finding(tmp_path: Path, capsys) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("kein json", encoding="utf-8")
    assert main([*SCENARIO, "--out", str(tmp_path / "a")], env={},
                budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(broken))) == 4
    result = runner.run_set(_scenarios(), 3, tmp_path / "b", budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(broken)))
    assert result.aborted == "budget_ledger" and not result.cost_aborted and result.records[0].cost_mismatch is None


# --- niedrig 3: Hinweis auf einen Programmfehler ------------------------------------------------------------------------


def test_the_finding_names_a_program_error_with_a_fixed_phrase_and_no_exception_text(tmp_path: Path) -> None:
    def explode(request):
        raise RuntimeError("GEHEIMER Ausnahmetext")

    book = _write_book(tmp_path / "l.json")
    result = runner.run_set(_scenarios(), 3, tmp_path / "out", test_client_factory=lambda s, r: ScriptedModelClient([explode]),
                            budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(book)))
    finding = result.records[0].cost_mismatch
    assert finding is not None and (finding.endswith(runner.CAUSE_LOOP_ERROR) or finding.endswith(runner.CAUSE_EXCEPTION))
    assert "GEHEIMER" not in finding and runner.CAUSE_LOOP_ERROR == " Ursache vermutlich Programmfehler: loop_error."


def test_a_plain_deviation_carries_no_program_error_hint(tmp_path: Path, capsys) -> None:
    book = _write_book(tmp_path / "l.json")
    main([*SCENARIO, "--out", str(tmp_path / "out")], env={}, budget_factory=lambda: _tampered("drop", book))
    reason = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))["cost_reconciliation"][0]["reason"]
    assert "Programmfehler" not in reason


def test_a_crash_after_the_run_gets_the_exception_hint(tmp_path: Path, monkeypatch) -> None:
    real = runner.run_case

    def crashing(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("nach dem Lauf")

    monkeypatch.setattr(runner, "run_case", crashing)
    book = _write_book(tmp_path / "l.json")

    def zero() -> SpendBudget:
        ledger = _BadLedger(book)
        ledger.mode = "zero"
        return SpendBudget(1.0, 3.0, ledger)

    result = runner.run_set(_scenarios(), 3, tmp_path / "out", budget_factory=zero)
    assert result.records[0].cost_mismatch.endswith(runner.CAUSE_EXCEPTION)
