"""Live-Sperre des Runners, Schutz nach dem Lauf (12.10) und Prompt-Varianten (TA-16b). Kein echter Modellaufruf: Die Live-Fabrik
ist in jedem Test eine Attrappe, `anthropic` wird nie importiert."""

from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest

import eval.run_scenarios as runner
from eval.run_scenarios import main as _main
from scout_research.agent import loop as loop_module
from scout_research.agent.budgets import Usage
from scout_research.agent.model_client import ModelCallError, ModelResponse, ScriptedModelClient
from scout_research.agent.spend import SpendBudget, SpendLedger
from scout_research.agent.trace import TraceLeakError, TurnReason
from scout_research.cli import LIVE_NOT_ALLOWED
from tests.unit.loop_harness import say, use
from tests.unit.tool_world import AAPL_CIK, MSFT_CIK, NVDA_CIK



def main(*args, **kwargs) -> int:
    """`main` des Runners; eine BaseException, die keine `Exception` ist (Strg+C, `SystemExit`), würde pytest abbrechen und den Test
    nicht scheitern lassen. Hier wird sie ein Fehlschlag, nie mit dem Ausnahmetext (er kann einen Fake-Key tragen)."""
    try:
        return _main(*args, **kwargs)
    except Exception:
        raise
    except BaseException as exc:
        pytest.fail(f"entwich aus main: {type(exc).__name__}", pytrace=False)


@pytest.fixture(autouse=True)
def _no_sdk_import():
    """Kein Test dieser Datei darf `anthropic` importieren (vor und nach jedem Test verglichen)."""
    before = "anthropic" in sys.modules
    yield
    assert before or "anthropic" not in sys.modules


@pytest.fixture(autouse=True)
def _clean_project(tmp_path: Path, monkeypatch):
    """Vorbedingung der Schutzprüfungen (TA-1, 9b-1a): eine Projektwurzel ohne .env und ein git mit sauberem Arbeitsstand. Die Tests
    dieser Datei laufen so nie gegen die echte .env oder das echte Repo; die Prüfungen selbst testen die Fälle weiter unten."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")  # N6: die Wurzel muss das Projekt sein
    monkeypatch.setattr(runner, "PROJECT_ROOT", root, raising=False)
    monkeypatch.setattr(runner, "GIT_RUNNER", lambda args, cwd, env: (0, ""), raising=False)


FILE_PRICE = {"input": 1.7, "output": 13.0, "cache_read": 0.9, "cache_write": 2.3}
"""Frei erfundene Preise der Attrappen-Preisdatei (TA-3): bewusst verschieden von `budgets.PRICES`."""
FILE_SOURCE, FILE_CHECKED = "https://example.test/preise", "2026-01-01"


def write_local_prices(root: Path, models: tuple[str, ...] = ("claude-sonnet-5-5", "claude-test-9"), *, source: str = FILE_SOURCE,
                       checked: str = FILE_CHECKED, **over) -> Path:
    """Schreibt `config/prices.local.toml` der Fake-Projektwurzel (Format der Vorlage); `over` ersetzt oder entfernt (`None`) Felder."""
    values = {"source": f'"{source}"', "checked": f'"{checked}"', **{k: str(v) for k, v in FILE_PRICE.items()}, **over}
    path = root / "config" / "prices.local.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f'[models."{m}"]\n' + "".join(f"{k} = {v}\n" for k, v in values.items() if v is not None) + "\n"
                            for m in models), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _local_prices(_clean_project, monkeypatch) -> Path:
    """Vorbedingung des Live-Pfads (TA-3, O-45): eine gültige lokale Preisdatei in der Fake-Projektwurzel; der Pfad ist die
    Modulkonstante `LOCAL_PRICES` des Runners."""
    path = write_local_prices(runner.PROJECT_ROOT)
    monkeypatch.setattr(runner, "LOCAL_PRICES", path, raising=False)
    return path


SCENARIO = ["--scenario", "b03_ueberspringen"]
FAKE_KEY = "sk-ant-FAKE-0123456789abcdef"
_DRY_STEPS = [ModelResponse([{"type": "text", "text": "x"}], "end_turn", Usage(1000, 50), f"req_{i}") for i in range(20)]
"""Antworten für die Attrappen-Adapter: Ein leeres Skript würfe nach der Vormerkung, und das ist seit TA-2 ein Kostenbefund (Abbruch)."""
FAKE_FINNHUB = "FAKE-FINNHUB-live-0123456789"
FAKE_MAIL = "live.tester@example.invalid"


def _settings(tmp_path: Path, **over) -> SimpleNamespace:
    values = dict(anthropic_api_key=FAKE_KEY, finnhub_api_key=FAKE_FINNHUB, edgar_contact_email=FAKE_MAIL,
                  edgar_user_agent=f"Scout Research ({FAKE_MAIL})", anthropic_model="claude-sonnet-5-5", anthropic_effort="medium",
                  anthropic_max_tokens=8000, output_language="de", budget_run_usd=1.0,
                  budget_day_usd=3.0, runs_dir=tmp_path / "runs")
    values.update(over)
    return SimpleNamespace(**values)


class Live:
    """Eine Live-Umgebung mit Attrappen; zählt, was aufgerufen wird."""

    def __init__(self, tmp_path: Path, *, env: dict | None = None, tty: bool = True, answer: str | BaseException = "LIVE 3",
                 settings: SimpleNamespace | None = None, factory=None) -> None:
        self.tmp_path = tmp_path
        self.env = {"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": FAKE_KEY} if env is None else env  # Key nur aus der Shell (L-02)
        self.tty, self.answer = tty, answer
        self.settings = settings or _settings(tmp_path)
        self.factory_calls: list[tuple[str, int]] = []
        self.input_calls = self.tty_calls = self.settings_calls = 0
        self.factory = factory or self._default_factory
        self.out = tmp_path / "out"

    def _default_factory(self, scenario, run):
        self.factory_calls.append((scenario.scenario_id, run))
        return runner.dry_client(scenario, run)

    def _isatty(self) -> bool:
        self.tty_calls += 1
        return self.tty

    def _input(self, prompt: str) -> str:
        self.input_calls += 1
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    def _settings_loader(self):
        self.settings_calls += 1
        return self.settings

    def run(self, extra: list[str] | None = None) -> int:
        budget = SpendBudget(1.0, 3.0, SpendLedger(self.tmp_path / "ledger.json", create=True))
        return main([*SCENARIO, "--live", "--out", str(self.out), *(extra or [])], live_client_factory=self.factory,
                    budget_factory=lambda: budget, env=self.env, isatty=self._isatty, input_fn=self._input,
                    settings_loader=self._settings_loader)


# --- Sperre -------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["no_env", "env_zero", "env_true", "no_tty", "wrong_input", "lowercase", "eof", "ctrl_c", "key_missing"])
def test_every_missing_condition_refuses_with_the_fixed_text(tmp_path: Path, capsys, case: str) -> None:
    kw: dict = {"no_env": {"env": {}}, "env_zero": {"env": {"SCOUT_EVAL_LIVE": "0"}}, "env_true": {"env": {"SCOUT_EVAL_LIVE": "true"}},
                "no_tty": {"tty": False}, "wrong_input": {"answer": "LIVE 4"}, "lowercase": {"answer": "live 3"},
                "eof": {"answer": EOFError()}, "ctrl_c": {"answer": KeyboardInterrupt()},
                "key_missing": {"env": {"SCOUT_EVAL_LIVE": "1"}}}[case]
    live = Live(tmp_path, **kw)
    if case == "key_missing":
        live.settings = _settings(tmp_path, anthropic_api_key=None)
    assert live.run() == 2
    err = capsys.readouterr().err
    assert live.factory_calls == [] and not live.out.exists()
    assert (runner.NO_KEY_TEXT if case == "key_missing" else LIVE_NOT_ALLOWED) in err
    if case != "key_missing":
        assert err.strip() == LIVE_NOT_ALLOWED


def test_without_env_neither_the_terminal_nor_stdin_nor_the_settings_are_touched(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path, env={})
    assert live.run() == 2
    assert (live.tty_calls, live.input_calls, live.settings_calls) == (0, 0, 0)


def test_without_a_terminal_stdin_and_settings_are_not_read(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path, tty=False)
    assert live.run() == 2
    assert (live.tty_calls, live.input_calls, live.settings_calls) == (1, 0, 0)


def test_full_release_calls_the_factory_once_per_run_and_marks_the_report_live(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)
    assert live.run() == 0
    assert live.factory_calls == [("b03_ueberspringen", 1), ("b03_ueberspringen", 2), ("b03_ueberspringen", 3)]
    text = (live.out / "report.md").read_text(encoding="utf-8")
    data = json.loads((live.out / "report.json").read_text(encoding="utf-8"))
    assert "LIVE" in text and "TROCKENLAUF" not in text and data["header"]["mode"] == "live" and data["live"] is True
    shown = capsys.readouterr().out
    assert "1 Szenarien x 3 Läufe = 3 Gesamtläufe" in shown and "claude-sonnet-5-5" in shown and "1.0 $ je Lauf, 3.0 $ je Tag" in shown
    assert "Heute bereits gebucht" in shown and "scripts/estimate_cost.py" in shown
    assert FAKE_KEY not in shown


def test_the_default_factory_is_built_only_after_the_gate_and_gets_the_key(tmp_path: Path, monkeypatch, capsys) -> None:
    built: list[str] = []

    def fake_adapter(sdk):
        return ScriptedModelClient(list(_DRY_STEPS))

    monkeypatch.setattr(runner, "make_sdk_client", lambda key: built.append(key) or "sdk")
    monkeypatch.setattr(runner, "AnthropicAdapter", fake_adapter)
    live = Live(tmp_path, answer="nein")
    budget = SpendBudget(1.0, 3.0, SpendLedger(tmp_path / "l.json", create=True))
    kwargs = dict(budget_factory=lambda: budget, env=live.env, isatty=live._isatty, input_fn=live._input,
                  settings_loader=live._settings_loader)
    assert main([*SCENARIO, "--live", "--out", str(live.out)], **kwargs) == 2 and built == []
    live.answer = "LIVE 3"
    main([*SCENARIO, "--live", "--out", str(live.out)], **kwargs)
    assert built == [FAKE_KEY] * 3  # je Lauf ein Adapter, mit dem Key aus den Settings


def test_an_unreadable_ledger_refuses_the_live_run(tmp_path: Path, capsys) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("kein json", encoding="utf-8")
    live = Live(tmp_path)
    assert main([*SCENARIO, "--live", "--out", str(live.out)], live_client_factory=live.factory,
                budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(broken)), env=live.env, isatty=live._isatty,
                input_fn=live._input, settings_loader=live._settings_loader) == 2
    assert runner.LEDGER_UNREADABLE_TEXT in capsys.readouterr().err and live.input_calls == 0 and not live.out.exists()


def test_unreadable_settings_give_a_fixed_text_without_the_exception(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)

    def broken():
        raise ValueError(f"enthält {FAKE_KEY}")

    assert main([*SCENARIO, "--live", "--out", str(live.out)], live_client_factory=live.factory, env=live.env,
                isatty=live._isatty, input_fn=live._input, settings_loader=broken) == 2
    err = capsys.readouterr().err
    assert runner.NO_SETTINGS_TEXT in err and FAKE_KEY not in err


# --- Schutz nach dem Lauf -----------------------------------------------------------------------------------------------


def _leaking(where: str, secret: str):
    """Ein Lauf, dessen Ausgabe nachträglich ein Secret enthält: `where` ist die Datei, in die es geschrieben wird."""
    real = runner.write_report

    def write(result, out):
        report = real(result, out)
        target = {"report": out / "report.md", "shown": next((out / "shown").glob("*.json")),
                  "trace": next((out / "traces").rglob("*.jsonl"))}[where]
        with target.open("a", encoding="utf-8") as fh:
            fh.write(f"\nleck: {secret}\n")
        return report

    return write


@pytest.mark.parametrize("where", ["shown", "report", "trace"])
def test_a_secret_in_the_output_gives_exit_6_with_the_file_name_but_not_the_value(tmp_path: Path, monkeypatch, capsys, where: str) -> None:
    from tests.unit.tool_world import FINNHUB_KEY

    monkeypatch.setattr(runner, "write_report", _leaking(where, FINNHUB_KEY))
    out = tmp_path / "out"
    assert main([*SCENARIO, "--out", str(out)], env={}) == 6
    err = capsys.readouterr().err
    name = {"shown": "shown", "report": "report.md", "trace": ".jsonl"}[where]
    assert name in err and FINNHUB_KEY not in err and runner.SECRET_FOUND_TEXT.split("{")[0] in err


def test_exit_6_outranks_a_hard_failure(tmp_path: Path, monkeypatch, capsys) -> None:
    from tests.unit.tool_world import FINNHUB_KEY

    real = runner.evaluate_run

    def failing(path, scenario, **kw):
        verdict = real(path, scenario, **kw)
        verdict.hard_failures.append("B3: erfunden")
        return verdict

    monkeypatch.setattr(runner, "evaluate_run", failing)
    monkeypatch.setattr(runner, "write_report", _leaking("report", FINNHUB_KEY))
    assert main([*SCENARIO, "--out", str(tmp_path / "out")], env={}) == 6


def test_live_scan_uses_the_settings_secrets_and_ignores_short_values(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(runner, "write_report", _leaking("report", FAKE_KEY))
    live = Live(tmp_path)
    assert live.run() == 6
    err = capsys.readouterr().err
    assert "report.md" in err and FAKE_KEY not in err


def test_live_scan_ignores_secrets_below_eight_characters(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(runner, "write_report", _leaking("report", "kurz"))
    live = Live(tmp_path, settings=_settings(tmp_path, finnhub_api_key="kurz"))
    assert live.run() == 0


def test_live_logging_is_set_up_before_the_first_run_and_removed_afterwards(tmp_path: Path, capsys) -> None:
    import logging

    seen: list[int] = []

    def factory(scenario, run):
        seen.append(sum(getattr(h, "_scout_live_guard", False) for h in logging.getLogger().handlers))
        logging.getLogger("irgendein.modul").warning("Schlüssel %s", FAKE_KEY)
        return runner.dry_client(scenario, run)

    live = Live(tmp_path, factory=factory)
    assert live.run() == 0
    assert seen and all(n >= 1 for n in seen)
    assert not any(getattr(h, "_scout_live_guard", False) for h in logging.getLogger().handlers)
    log = (live.out / "run.log").read_text(encoding="utf-8")
    assert FAKE_KEY not in log and "<redacted>" in log


# --- Prompt-Variante im Runner ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["turn_ended", "p8_host_turn"])
def test_the_runner_loads_the_variant_and_trace_and_report_carry_its_version(tmp_path: Path, variant: str) -> None:
    from scout_research.agent.trace import validate_trace_file

    out = tmp_path / "out"
    assert main([*SCENARIO, "--prompt-variant", variant, "--out", str(out)], env={}) == 0
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["header"]["prompt_version"] == f"1.3.0-{variant}" and data["header"]["prompt_variant"] == variant
    assert f"v1.3.0-{variant}, Variante {variant}" in (out / "report.md").read_text(encoding="utf-8")
    trace = next((out / "traces").rglob("*.jsonl"))
    assert validate_trace_file(trace)[0].prompt_version == f"1.3.0-{variant}"


# --- Korrekturrunde -----------------------------------------------------------------------------------------------------


def test_preview_request_report_and_trace_header_use_the_model_of_the_settings(tmp_path: Path, monkeypatch, capsys) -> None:
    from scout_research.agent import budgets
    from scout_research.agent.trace import validate_trace_file

    monkeypatch.setitem(budgets.PRICES, "claude-test-9", budgets.PRICES["claude-sonnet-5-5"])
    clients: list[ScriptedModelClient] = []

    def factory(scenario, run):
        clients.append(runner.dry_client(scenario, run))
        return clients[-1]

    live = Live(tmp_path, factory=factory, settings=_settings(tmp_path, anthropic_model="claude-test-9",
                                                              anthropic_effort="high", anthropic_max_tokens=4321))
    assert live.run() == 0
    preview = capsys.readouterr().out
    assert "Modell: claude-test-9" in preview
    requests = [r for c in clients for r in c.requests]
    assert requests and {(r.model, r.effort, r.max_tokens) for r in requests} == {("claude-test-9", "high", 4321)}
    assert json.loads((live.out / "report.json").read_text(encoding="utf-8"))["header"]["model"] == "claude-test-9"
    header = validate_trace_file(next((live.out / "traces").rglob("*.jsonl")))[0]
    assert header.model == "claude-test-9" and header.effort == "high"


def test_the_scan_also_runs_when_the_run_raises_and_a_leak_gives_exit_6(tmp_path: Path, monkeypatch, capsys) -> None:
    from tests.unit.tool_world import FINNHUB_KEY

    real = runner.write_report

    def failing(result, out):
        next((out / "traces").rglob("*.jsonl")).open("a", encoding="utf-8").write(f"\n{FINNHUB_KEY}\n")
        raise RuntimeError("Bericht kaputt")

    monkeypatch.setattr(runner, "write_report", failing)
    assert main([*SCENARIO, "--out", str(tmp_path / "out")], env={}) == 6
    err = capsys.readouterr().err
    assert ".jsonl" in err and FINNHUB_KEY not in err and "Lauf zusätzlich abgebrochen: RuntimeError" in err
    assert "Bericht kaputt" not in err
    monkeypatch.setattr(runner, "write_report", lambda r, o: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert main([*SCENARIO, "--out", str(tmp_path / "out2")], env={}) == 8  # TA-4: kein Durchreichen mehr, Exit 8
    assert "Lauf abgebrochen: KeyboardInterrupt" in capsys.readouterr().err
    monkeypatch.setattr(runner, "write_report", lambda r, o: (_ for _ in ()).throw(RuntimeError("x")))
    assert main([*SCENARIO, "--out", str(tmp_path / "out3")], env={}) == 8
    assert "Lauf abgebrochen: RuntimeError" in capsys.readouterr().err
    assert real is not None


def test_live_without_an_injected_budget_books_into_the_day_ledger_at_the_fixed_place(tmp_path: Path, capsys) -> None:
    from scout_research.agent import spend

    ledger = spend.create_book(spend.ledger_dir() / spend.LEDGER_FILE_NAME)  # ausdrücklich angelegt (L-21); je Test umgeleitet
    live = Live(tmp_path)
    kwargs = dict(live_client_factory=live.factory, env=live.env, isatty=live._isatty, input_fn=live._input,
                  settings_loader=live._settings_loader)
    assert main([*SCENARIO, "--live", "--out", str(live.out)], **kwargs) == 0
    assert ledger.exists() and sum(json.loads(ledger.read_text(encoding="utf-8"))["days"].values()) > 0
    assert not (live.settings.runs_dir / "spend_ledger.json").exists()  # nicht unter runs_dir
    assert not (live.out / "ledger").exists()
    assert "Test-Hook (Budget)" not in (live.out / "report.md").read_text(encoding="utf-8")


def test_an_injected_budget_in_live_mode_is_marked_in_the_report(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)
    assert live.run() == 0
    assert json.loads((live.out / "report.json").read_text(encoding="utf-8"))["budget_hook"] is True
    assert "Test-Hook (Budget)" in (live.out / "report.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("answer", [" LIVE 3", "LIVE 3 ", "LIVE  3", "LIVE 3\t"])
def test_the_confirmation_is_compared_exactly(tmp_path: Path, capsys, answer: str) -> None:
    live = Live(tmp_path, answer=answer)
    assert live.run() == 2 and live.factory_calls == [] and not live.out.exists()


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_only_the_line_ending_is_removed_from_the_confirmation(tmp_path: Path, capsys, ending: str) -> None:
    live = Live(tmp_path, answer="LIVE 3" + ending)
    assert live.run() == 0


def test_without_stdin_the_live_run_is_refused(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    live = Live(tmp_path)
    assert main([*SCENARIO, "--live", "--out", str(live.out)], live_client_factory=live.factory, env=live.env,
                input_fn=live._input, settings_loader=live._settings_loader) == 2
    assert capsys.readouterr().err.strip() == LIVE_NOT_ALLOWED and live.input_calls == 0 and not live.out.exists()


def test_live_needs_a_new_or_empty_output_folder(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)
    live.out.mkdir()
    (live.out / ".env").write_text("fremd", encoding="utf-8")
    assert live.run() == 2
    assert runner.OUT_NOT_EMPTY_TEXT in capsys.readouterr().err and live.input_calls == 0 and live.factory_calls == []
    (live.out / ".env").unlink()
    assert live.run() == 0  # leerer Ordner ist erlaubt


def test_a_link_and_an_unreadable_file_in_the_output_give_exit_6_with_their_own_texts(tmp_path: Path, monkeypatch, capsys) -> None:
    real = runner.write_report

    def write(result, out):
        report = real(result, out)
        (out / "link.md").symlink_to(tmp_path)
        locked = out / "gesperrt.md"
        locked.write_text("x", encoding="utf-8")
        locked.chmod(0)
        return report

    monkeypatch.setattr(runner, "write_report", write)
    out = tmp_path / "out"
    try:
        assert main([*SCENARIO, "--out", str(out)], env={}) == 6
    finally:
        (out / "gesperrt.md").chmod(0o644)
    err = capsys.readouterr().err
    assert "Nicht geprüft (Link): link.md" in err and "Nicht prüfbar (Datei nicht lesbar): gesperrt.md" in err


# --- Variante: Ersatz-Hint von TURN_ENDED -------------------------------------------------------------------------------


def _turn_ended_client(scenario, run):
    from tests.unit.loop_harness import say, use

    calls = [("resolve_company", {"query": f"Firma{i}"}) for i in range(13)]  # das dreizehnte Tool übersteigt die Grenze je Zug
    return ScriptedModelClient([use(*calls), say("Fertig.")])


def test_the_variant_replaces_the_turn_ended_hint_only_during_its_runs(tmp_path: Path) -> None:
    from eval.scenarios import load_all
    from eval.variants import VARIANT_HINTS
    from scout_research.tools.errors import ERROR_SPECS

    original = ERROR_SPECS["TURN_ENDED"].hint
    scenario = [s for s in load_all() if s.scenario_id == "b03_ueberspringen"]
    seen: dict[str, list[str]] = {}
    for variant in ("active", "turn_ended"):
        clients: list[ScriptedModelClient] = []

        def factory(s, r):
            clients.append(_turn_ended_client(s, r))
            return clients[-1]

        runner.run_set(scenario, 3, tmp_path / variant, prompt_variant=variant, test_client_factory=factory)
        text = json.dumps([r.messages for c in clients for r in c.requests], ensure_ascii=False)
        assert "TURN_ENDED" in text
        seen[variant] = [VARIANT_HINTS["turn_ended"]["TURN_ENDED"] in text, original in text]
        assert ERROR_SPECS["TURN_ENDED"].hint == original  # danach wiederhergestellt
    assert seen == {"active": [False, True], "turn_ended": [True, False]}


def test_the_hint_is_restored_when_a_run_raises(tmp_path: Path, monkeypatch) -> None:
    from eval.scenarios import load_all
    from scout_research.tools.errors import ERROR_SPECS

    original = dict(ERROR_SPECS)
    monkeypatch.setattr(runner, "_run_one", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Programmfehler")))
    with pytest.raises(RuntimeError):
        runner.run_set(load_all()[:1], 3, tmp_path, prompt_variant="turn_ended")
    assert ERROR_SPECS == original


def test_a_failing_scan_counts_as_a_finding(tmp_path: Path, monkeypatch, capsys) -> None:
    entered: list[int] = []

    def broken(paths, secrets, **kw):
        entered.append(1)
        raise OSError("kaputt")

    monkeypatch.setattr(runner, "scan_findings", broken)
    assert main([*SCENARIO, "--out", str(tmp_path / "out")], env={}) == 6
    assert entered == [1]  # wirklich der OSError, kein TypeError aus einer falschen Signatur
    assert runner.SCAN_FAILED_TEXT in capsys.readouterr().err


def test_a_symlink_as_output_folder_is_refused_in_live_mode(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)
    target = tmp_path / "ziel"
    target.mkdir()
    live.out.symlink_to(target)
    assert live.run() == 2
    assert runner.OUT_NOT_EMPTY_TEXT in capsys.readouterr().err and live.settings_calls == 0 and live.input_calls == 0


def test_a_model_without_a_price_is_refused_before_the_preview(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path, settings=_settings(tmp_path, anthropic_model="modell-ohne-preis"))
    assert live.run() == 2
    captured = capsys.readouterr()
    assert runner.NO_PRICE_TEXT in captured.err and "Live-Lauf:" not in captured.out
    assert live.input_calls == 0 and live.factory_calls == [] and not live.out.exists()


def test_every_main_call_in_the_runner_tests_passes_env() -> None:
    """Kein Test darf gegen die echte Umgebung laufen: Jeder `main(...)`-Aufruf gibt `env=` an oder reicht `**kwargs` mit `env`
    durch (dort ist `env` im Wörterbuch; hier nur geprüft, dass es in der Datei so gebaut wird)."""
    import ast

    offenders = []
    for name in ("test_eval_runner.py", "test_eval_live.py"):
        path = Path(__file__).with_name(name)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "main":
                if not any(k.arg == "env" or k.arg is None for k in node.keywords):
                    offenders.append(f"{name}:{node.lineno}")
    assert offenders == []


@pytest.mark.parametrize("abbreviation", ["--l", "--li", "--liv"])
def test_an_abbreviated_option_is_a_usage_error_and_never_the_live_option(tmp_path: Path, capsys, abbreviation: str) -> None:
    """TA-20.4 (E-05): argparse würde `--liv` sonst als die Live-Option annehmen, und der Hook erkennt nur den vollen Namen."""
    live = Live(tmp_path)  # volle Freigabe: Würde die Abkürzung angenommen, liefe der Lauf bis zum Client
    budget = SpendBudget(1.0, 3.0, SpendLedger(tmp_path / "ledger.json", create=True))
    code = main([*SCENARIO, abbreviation, "--out", str(live.out)], live_client_factory=live.factory, budget_factory=lambda: budget,
                env=live.env, isatty=live._isatty, input_fn=live._input, settings_loader=live._settings_loader)
    assert code == 2
    assert live.factory_calls == [] and (live.tty_calls, live.input_calls, live.settings_calls) == (0, 0, 0) and not live.out.exists()
    assert "unrecognized arguments" in capsys.readouterr().err


# --- Umgebung, Key und Arbeitsstand vor dem Client (TA-1, Schritt 9b-1a; L-02, L-13, L-14, L-17, L-53, L-80) ---------------------

VALUE = "https://geheim.invalid/Wert-0123456789"
"""Der Wert der gesperrten Variablen: Er darf nie in einer Ausgabe stehen, nur der Name."""
UNSAFE_TEXT = "Live-Modus: unsichere Umgebungsvariablen gesetzt: {names}. Bitte in dieser Shell entfernen (unset)."
KEY_FORM_TEXT = "Live-Modus: ANTHROPIC_API_KEY hat keine gültige Form (Länge oder Zeichen)."


def _refused_early(live: Live, capsys, text: str) -> str:
    """Gemeinsame Zusicherung: Exit 2, fester Text, nichts gebaut, keine Vorschau, keine Eingabe, kein Ausgabeordner, kein Wert."""
    assert live.run() == 2
    captured = capsys.readouterr()
    assert captured.err.strip() == text
    assert "Live-Lauf:" not in captured.out and captured.out == ""
    assert live.factory_calls == [] and live.input_calls == 0 and not live.out.exists()
    assert live.settings_calls == 0  # vor den Settings: der Fehlertext kann keinen Wert aus ihnen enthalten
    for value in (VALUE, FAKE_KEY):
        assert value not in captured.err and value not in captured.out
    return captured.err


@pytest.fixture
def sdk_never_built(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(runner, "make_sdk_client", lambda key: calls.append("make_sdk_client") or "sdk", raising=True)
    return calls


@pytest.mark.parametrize("name", [
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_LOG", "ANTHROPIC_PROFILE",
    "ANTHROPIC_OPEN_TELEMETRY", "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_SOMETHING_FUTURE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy", "Https_Proxy",
    "SSL_CERT_FILE", "ssl_cert_file", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "requests_ca_bundle", "CURL_CA_BUNDLE", "SSLKEYLOGFILE",
    "sslkeylogfile", "OTEL_SDK_DISABLED", "OTEL_EXPORTER_OTLP_ENDPOINT",
])
def test_an_unsafe_environment_variable_refuses_before_client_and_preview(tmp_path: Path, capsys, sdk_never_built, name: str) -> None:
    live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": FAKE_KEY, name: VALUE})
    _refused_early(live, capsys, UNSAFE_TEXT.format(names=name))
    assert sdk_never_built == []


def test_an_empty_unsafe_variable_counts_and_all_names_are_listed_sorted(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": FAKE_KEY, "https_proxy": "", "ANTHROPIC_BASE_URL": VALUE})
    _refused_early(live, capsys, UNSAFE_TEXT.format(names="ANTHROPIC_BASE_URL, https_proxy"))


def test_allowed_settings_names_and_other_variables_do_not_block(tmp_path: Path, capsys) -> None:
    env = {"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": FAKE_KEY, "ANTHROPIC_MODEL": "claude-sonnet-5-5", "ANTHROPIC_EFFORT": "low",
           "ANTHROPIC_MAX_TOKENS": "4000", "NO_PROXY": "localhost", "PATH": "/usr/bin", "HOME": "/x", "OTELX": "1", "MY_PROXY": "1"}
    live = Live(tmp_path, env=env)
    assert live.run() == 0
    assert len(live.factory_calls) == 3


@pytest.mark.parametrize("line", [
    "ANTHROPIC_API_KEY=sk-ant-DOTENV-0123456789abcdef", "export ANTHROPIC_API_KEY=sk-ant-DOTENV-0123456789abcdef",
    "  ANTHROPIC_API_KEY = 'sk-ant-DOTENV-0123456789abcdef'", 'export   ANTHROPIC_API_KEY="sk-ant-DOTENV-0123456789abcdef"',
    "anthropic_api_key=sk-ant-DOTENV-0123456789abcdef",
])
def test_a_key_line_in_the_project_dotenv_refuses_without_naming_the_value(tmp_path: Path, capsys, sdk_never_built, line: str) -> None:
    (runner.PROJECT_ROOT / ".env").write_text(f"EDGAR_CONTACT_EMAIL=a@b.example\n{line}\n", encoding="utf-8")
    live = Live(tmp_path)
    err = _refused_early(live, capsys, runner.DOTENV_KEY_TEXT)
    assert "DOTENV" not in err and sdk_never_built == []


def test_an_unreadable_dotenv_refuses_fail_closed(tmp_path: Path, capsys, sdk_never_built) -> None:
    (runner.PROJECT_ROOT / ".env").mkdir()  # vorhanden, aber nicht als Datei lesbar
    live = Live(tmp_path)
    _refused_early(live, capsys, runner.DOTENV_KEY_TEXT)
    assert sdk_never_built == []


@pytest.mark.parametrize("content", ["", "ANTHROPIC_API_KEY=\n", 'ANTHROPIC_API_KEY=""\n', "ANTHROPIC_API_KEY =  \n",
                                     "# ANTHROPIC_API_KEY=abc\n", "ANTHROPIC_MODEL=x\nEDGAR_CONTACT_EMAIL=a@b.example\n",
                                     "XANTHROPIC_API_KEY=abc\n"])
def test_a_dotenv_without_a_key_value_does_not_block(tmp_path: Path, capsys, content: str) -> None:
    (runner.PROJECT_ROOT / ".env").write_text(content, encoding="utf-8")
    live = Live(tmp_path)
    assert live.run() == 0


def test_the_key_comes_only_from_the_shell_environment_not_from_the_settings(tmp_path: Path, capsys, monkeypatch, sdk_never_built) -> None:
    """Die Settings tragen einen Key, die Shell-Umgebung keinen: kein Live-Lauf, und der Text sagt „nur aus der Shell-Umgebung“."""
    live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1"})
    assert live.settings.anthropic_api_key == FAKE_KEY
    assert live.run() == 2
    err = capsys.readouterr().err
    assert err.strip() == runner.NO_KEY_TEXT and "Shell-Umgebung" in err and FAKE_KEY not in err
    assert live.factory_calls == [] and live.settings_calls == 0 and sdk_never_built == []


def test_the_sdk_client_gets_the_key_of_the_environment_not_the_one_of_the_settings(tmp_path: Path, monkeypatch, capsys) -> None:
    built: list[str] = []
    monkeypatch.setattr(runner, "make_sdk_client", lambda key: built.append(key) or "sdk")
    monkeypatch.setattr(runner, "AnthropicAdapter", lambda sdk: ScriptedModelClient(_DRY_STEPS))
    other = "sk-ant-ENV-0123456789abcdefgh"
    live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": other}, settings=_settings(tmp_path, anthropic_api_key=None))
    main([*SCENARIO, "--live", "--out", str(live.out)], budget_factory=lambda: SpendBudget(1.0, 3.0, SpendLedger(tmp_path / "l.json", create=True)),
         env=live.env, isatty=live._isatty, input_fn=live._input, settings_loader=live._settings_loader)
    assert built == [other] * 3


@pytest.mark.parametrize("key", ["kurz-0123456789", "x" * 19, "x" * 257, "sk-ant-mit Leerzeichen-0123456789", "sk-ant-ümlaut-0123456789abc",
                                 "sk-ant-0123456789abcdef\n", "sk-ant-0123456789abcdef\r", "sk-ant.punkt.0123456789abc",
                                 "sk-ant-١٢٣-0123456789abc"])
def test_a_key_of_the_wrong_form_refuses_with_a_fixed_text_without_the_value(tmp_path: Path, capsys, sdk_never_built, key: str) -> None:
    live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": key})
    err = _refused_early(live, capsys, KEY_FORM_TEXT)
    assert key.strip() not in err and sdk_never_built == []


def test_an_empty_key_counts_as_missing(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": ""})
    assert live.run() == 2 and capsys.readouterr().err.strip() == runner.NO_KEY_TEXT


@pytest.mark.parametrize("key", ["a" * 20, "A" * 256, "sk-ant-api03-AbC_dEf-0123456789"])
def test_keys_of_the_allowed_form_pass(tmp_path: Path, capsys, key: str) -> None:
    live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": key}, settings=_settings(tmp_path, anthropic_api_key=key))
    assert live.run() == 0


@pytest.mark.parametrize("how", ["dirty", "untracked", "exit_nonzero", "not_executable", "timeout"])
def test_a_dirty_or_unreadable_work_tree_refuses_before_client_and_preview(tmp_path: Path, capsys, monkeypatch, sdk_never_built, how: str) -> None:
    def git(args, cwd, env):
        if how == "dirty":
            return 0, " M src/scout_research/live_guard.py\n"
        if how == "untracked":
            return 0, "?? neu.txt\n"
        if how == "exit_nonzero":
            return 128, ""
        if how == "not_executable":
            raise FileNotFoundError("git")
        raise TimeoutError

    monkeypatch.setattr(runner, "GIT_RUNNER", git)
    live = Live(tmp_path)
    err = _refused_early(live, capsys, runner.DIRTY_TREE_TEXT)
    assert "live_guard" not in err and "neu.txt" not in err and sdk_never_built == []


def test_the_work_tree_check_runs_in_the_project_root_with_a_minimal_environment(tmp_path: Path, monkeypatch, capsys) -> None:
    seen: list[tuple] = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-PROCESS-0123456789abcdef")
    monkeypatch.setenv("EDGAR_CONTACT_EMAIL", "x@y.example")
    monkeypatch.setattr(runner, "GIT_RUNNER", lambda args, cwd, env: seen.append((list(args), cwd, dict(env))) or (0, ""))
    assert Live(tmp_path).run() == 0
    assert [a[1] for a, _, _ in seen] == ["status", "ls-files"]  # Arbeitsstand und `ls-files -v` (N5)
    for args, cwd, env in seen:
        assert Path(cwd) == runner.PROJECT_ROOT
        assert set(env) <= {"PATH", "HOME", "LANG"} and not any("KEY" in k or "TOKEN" in k or "EDGAR" in k for k in env)
    assert "--porcelain" in seen[0][0] and "-v" in seen[1][0]


def test_the_checks_run_in_the_documented_order(tmp_path: Path, capsys, monkeypatch) -> None:
    """Umgebung vor .env-Key vor fehlendem Key vor Form vor Arbeitsstand; jede Prüfung vor den Settings."""
    (runner.PROJECT_ROOT / ".env").write_text("ANTHROPIC_API_KEY=abc\n", encoding="utf-8")
    monkeypatch.setattr(runner, "GIT_RUNNER", lambda args, cwd, env: (0, " M x\n"))
    base = {"SCOUT_EVAL_LIVE": "1"}
    seen: list[str] = []
    for env in ({**base, "https_proxy": VALUE, "ANTHROPIC_API_KEY": "kurz"}, {**base, "ANTHROPIC_API_KEY": "kurz"}, base):
        live = Live(tmp_path, env=env)
        assert live.run() == 2
        seen.append(capsys.readouterr().err.strip())
        assert live.settings_calls == 0
    assert seen == [UNSAFE_TEXT.format(names="https_proxy"), runner.DOTENV_KEY_TEXT, runner.DOTENV_KEY_TEXT]
    (runner.PROJECT_ROOT / ".env").unlink()
    seen.clear()
    for env in (base, {**base, "ANTHROPIC_API_KEY": "kurz"}, {**base, "ANTHROPIC_API_KEY": FAKE_KEY}):
        assert Live(tmp_path, env=env).run() == 2
        seen.append(capsys.readouterr().err.strip())
    assert seen == [runner.NO_KEY_TEXT, KEY_FORM_TEXT, runner.DIRTY_TREE_TEXT]


# --- Runde 2 (Review): Projektwurzel, zwei Key-Quellen, Key des Umgebung im Scan, ls-files ---------------------------------------


def test_a_root_without_pyproject_refuses_first_after_the_two_conditions(tmp_path: Path, capsys, sdk_never_built) -> None:
    """N6: Zeigt `PROJECT_ROOT` nicht auf das Projekt (z. B. site-packages), gibt es keinen Live-Lauf; erste Prüfung nach 1 und 2."""
    (runner.PROJECT_ROOT / "pyproject.toml").unlink()
    live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1", "https_proxy": VALUE})  # auch unsichere Umgebung und fehlender Key stehen später
    _refused_early(live, capsys, runner.NOT_A_PROJECT_TEXT)
    assert sdk_never_built == []


def test_a_settings_key_that_differs_from_the_shell_key_refuses_with_a_fixed_text(tmp_path: Path, capsys, sdk_never_built) -> None:
    """N2: Zwei Quellen mit verschiedenem Key (z. B. ein kleingeschriebenes `anthropic_api_key` in der Umgebung) sind unklar."""
    other = "sk-ant-SETTINGS-0123456789abcdef"
    live = Live(tmp_path, settings=_settings(tmp_path, anthropic_api_key=other))
    assert live.run() == 2
    captured = capsys.readouterr()
    assert captured.err.strip() == runner.KEY_SOURCES_DIFFER_TEXT and captured.out == ""
    assert other not in captured.err and FAKE_KEY not in captured.err
    assert live.factory_calls == [] and live.input_calls == 0 and not live.out.exists() and sdk_never_built == []


def test_the_key_of_the_environment_is_scanned_for_even_if_the_settings_carry_none(tmp_path: Path, capsys) -> None:
    """N2: Der Scan sucht auch den Key aus der Umgebung; die Fabrik schreibt ihn in eine Datei unter out/ -> Exit 6."""
    env_key = "sk-ant-ENVONLY-0123456789abcdef"
    live = Live(tmp_path, env={"SCOUT_EVAL_LIVE": "1", "ANTHROPIC_API_KEY": env_key}, settings=_settings(tmp_path, anthropic_api_key=None))

    def leaking(scenario, run):
        live.out.mkdir(parents=True, exist_ok=True)
        (live.out / "leck.txt").write_text(f"Key {env_key}\n", encoding="utf-8")
        return runner.dry_client(scenario, run)

    live.factory = leaking
    assert live.run() == 6
    err = capsys.readouterr().err
    assert "leck.txt" in err and env_key not in err


@pytest.mark.parametrize("how", ["skip_worktree", "assume_unchanged"])
def test_hidden_changes_make_the_work_tree_unclean(tmp_path: Path, capsys, monkeypatch, sdk_never_built, how: str) -> None:
    """N5: `git ls-files -v` zeigt `S` (skip-worktree) und Kleinbuchstaben (assume-unchanged); beides gilt als unsauber."""
    tag = {"skip_worktree": "S", "assume_unchanged": "h"}[how]
    monkeypatch.setattr(runner, "GIT_RUNNER", lambda args, cwd, env: (0, f"{tag} src/x.py\n") if args[1] == "ls-files" else (0, ""))
    _refused_early(Live(tmp_path), capsys, runner.DIRTY_TREE_TEXT)
    assert sdk_never_built == []


# --- Preise aus einer Quelle (TA-3, O-45) -------------------------------------------------------------------------------------


def _refused(live: Live, capsys) -> str:
    assert live.run() == 2
    captured = capsys.readouterr()
    assert runner.NO_PRICE_TEXT in captured.err and "config/prices.local.toml" in captured.err
    assert "Live-Lauf:" not in captured.out and live.input_calls == 0 and live.factory_calls == [] and not live.out.exists()
    assert not (live.tmp_path / "ledger.json").exists()  # kein Kostenbuchzugriff: die Fabrik wurde nie gerufen
    return captured.err


def test_without_a_local_price_file_the_live_run_refuses_before_factory_preview_and_ledger(tmp_path: Path, capsys, _local_prices) -> None:
    _local_prices.unlink()
    live = Live(tmp_path)
    err = _refused(live, capsys)
    assert err.strip() == runner.NO_PRICE_TEXT
    assert str(tmp_path) not in err  # fester Text, kein Pfad und kein Wert


@pytest.mark.parametrize("over", [
    {"input": None}, {"output": None}, {"cache_read": None}, {"cache_write": None}, {"source": None}, {"checked": None},
    {"input": "0"}, {"output": "-2.0"}, {"cache_read": "inf"}, {"cache_write": "1000.5"},
    {"source": '"http://example.test/preise"'}, {"checked": '"2999-01-01"'},
], ids=lambda o: "-".join(f"{k}={v}" for k, v in o.items()))
def test_an_incomplete_or_implausible_price_file_refuses_with_the_fixed_text(tmp_path: Path, capsys, over) -> None:
    write_local_prices(runner.PROJECT_ROOT, **over)
    live = Live(tmp_path)
    err = _refused(live, capsys)
    assert err.strip() == runner.NO_PRICE_TEXT and "2999" not in err and "1000.5" not in err


def test_a_price_file_for_another_model_refuses(tmp_path: Path, capsys) -> None:
    write_local_prices(runner.PROJECT_ROOT, models=("claude-anderes-9",))
    _refused(Live(tmp_path), capsys)


def test_the_live_run_costs_and_caps_with_the_values_of_the_file_not_budgets_prices(tmp_path: Path, monkeypatch, capsys) -> None:
    from scout_research.agent import budgets
    from scout_research.agent.trace import validate_trace_file

    loops: list = []

    class Spy(runner.AgentLoop):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            loops.append(self)

    monkeypatch.setattr(runner, "AgentLoop", Spy)
    model = "claude-sonnet-5-5"
    code_price = budgets.PRICES[model]
    assert (code_price.input, code_price.output) != (FILE_PRICE["input"], FILE_PRICE["output"])  # Vorbedingung des Tests
    live = Live(tmp_path)
    assert live.run() == 0
    assert loops and all(set(l.config.prices) == {model} for l in loops)
    for loop in loops:
        got = loop.config.price
        assert (got.input, got.output, got.cache_read, got.cache_write) == tuple(FILE_PRICE.values())
        top = max(FILE_PRICE["input"], FILE_PRICE["cache_read"], FILE_PRICE["cache_write"])  # Obergrenze des nächsten Aufrufs
        assert loop._upper_usd(SimpleNamespace(max_tokens=100), 1000) == pytest.approx((1000 * top + 100 * FILE_PRICE["output"]) / 1e6)
    traces = sorted((live.out / "traces").rglob("*.jsonl"))
    assert traces
    for trace in traces:
        events = validate_trace_file(trace)
        assert events[0].params.price.model_dump() == FILE_PRICE
        calls = [e for e in events if e.event == "model_call"]
        assert calls
        for call in calls:  # Fake-Aufruf mit bekannter Nutzung (1000 Input, 50 Output): Kosten nur aus den Datei-Werten
            assert call.cost_usd == pytest.approx((1000 * FILE_PRICE["input"] + 50 * FILE_PRICE["output"]) / 1e6)
            assert call.cost_usd != pytest.approx(cost_usd_of(code_price))


def cost_usd_of(price) -> float:
    return (1000 * price.input + 50 * price.output) / 1e6


def test_preview_and_report_name_the_price_source_and_check_date(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)
    assert live.run() == 0
    shown = capsys.readouterr().out
    assert FILE_SOURCE in shown and FILE_CHECKED in shown
    data = json.loads((live.out / "report.json").read_text(encoding="utf-8"))
    assert data["header"]["prices_source"] == FILE_SOURCE and data["header"]["prices_checked"] == FILE_CHECKED
    text = (live.out / "report.md").read_text(encoding="utf-8")
    assert FILE_SOURCE in text and FILE_CHECKED in text


def test_a_dry_report_carries_no_price_source(tmp_path: Path) -> None:
    out = tmp_path / "dry"
    assert main([*SCENARIO, "--out", str(out)], env={}) == 0
    header = json.loads((out / "report.json").read_text(encoding="utf-8"))["header"]
    assert "prices_source" not in header and "prices_checked" not in header
    assert FILE_SOURCE not in (out / "report.md").read_text(encoding="utf-8")


def test_the_live_branch_takes_no_prices_from_the_code_table() -> None:
    """Architektur: `eval/run_scenarios.py` nennt `PRICES` der Code-Tabelle nirgends (der Live-Pfad bezieht Preise nur aus der Datei)."""
    import ast

    tree = ast.parse(Path(runner.__file__).read_text(encoding="utf-8"))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert "PRICES" not in names | imported


def test_the_preview_shows_the_four_values_the_upper_bound_and_the_age_of_the_check_date(tmp_path: Path, capsys) -> None:
    from datetime import datetime, timezone

    live = Live(tmp_path)
    assert live.run() == 0
    shown = capsys.readouterr().out
    for key, label in (("input", "Input"), ("output", "Output"), ("cache_read", "Cache-Read"), ("cache_write", "Cache-Write")):
        assert f"{label} {FILE_PRICE[key]}" in shown
    assert "$ je Million Token" in shown
    upper = (10_000 * max(FILE_PRICE["input"], FILE_PRICE["cache_read"], FILE_PRICE["cache_write"]) + 8000 * FILE_PRICE["output"]) / 1e6
    assert "10000 Input-Token" in shown and "8000 Output-Token" in shown and f"{upper:.4f} $" in shown
    age = (datetime.now(timezone.utc).date() - date.fromisoformat(FILE_CHECKED)).days
    assert f"vor {age} Tagen" in shown


def test_the_report_header_carries_the_four_values(tmp_path: Path) -> None:
    live = Live(tmp_path)
    assert live.run() == 0
    data = json.loads((live.out / "report.json").read_text(encoding="utf-8"))
    assert data["header"]["prices_usd_per_mtok"] == FILE_PRICE
    text = (live.out / "report.md").read_text(encoding="utf-8")
    for key, label in (("input", "Input"), ("output", "Output"), ("cache_read", "Cache-Read"), ("cache_write", "Cache-Write")):
        assert f"{label} {FILE_PRICE[key]}" in text


def test_run_set_in_live_mode_needs_the_loop_config_and_the_price_info(tmp_path: Path) -> None:
    from eval.scenarios import load_all
    from scout_research.agent.budgets import LoopConfig

    sc = load_all()[:1]
    kw = dict(mode="live", client_factory=runner.dry_client, budget_factory=lambda: None)
    with pytest.raises(ValueError):
        runner.run_set(sc, 3, tmp_path, **kw)
    with pytest.raises(ValueError):
        runner.run_set(sc, 3, tmp_path, loop_config=LoopConfig(), **kw)
    with pytest.raises(ValueError):
        runner.run_set(sc, 3, tmp_path, prices_info={"source": "https://x.test", "checked": "2026-01-01", **FILE_PRICE}, **kw)


def test_a_loose_or_linked_price_file_refuses_with_the_fixed_text(tmp_path: Path, capsys, _local_prices) -> None:
    _local_prices.chmod(0o664)
    _refused(Live(tmp_path), capsys)
    _local_prices.chmod(0o600)
    real = tmp_path / "real.toml"
    real.write_text(_local_prices.read_text(encoding="utf-8"), encoding="utf-8")
    _local_prices.unlink()
    _local_prices.symlink_to(real)
    _refused(Live(tmp_path), capsys)


# --- Ungültiger Lauf im Live-Modus: kein weiterer bezahlter Lauf (M-1) ---------------------------------------------------------


def _crash_after_the_run(monkeypatch, exc: type[Exception] = RuntimeError) -> None:
    real = runner.run_case

    def crashing(*args, **kwargs):  # Programmfehler nach den korrekt gebuchten Aufrufen
        real(*args, **kwargs)
        raise exc("nach dem Lauf")

    monkeypatch.setattr(runner, "run_case", crashing)


def _stopped_after_run_one(live: Live, reason: str, invalid: int = 1) -> None:
    assert live.run() == 4
    assert live.factory_calls == [("b03_ueberspringen", 1)]
    data = json.loads((live.out / "report.json").read_text(encoding="utf-8"))
    summary = data["scenarios"]["b03_ueberspringen"]
    assert data["aborted"] == reason and len(summary["invalid"]) == invalid and len(summary["not_run"]) == 2
    text = (live.out / "report.md").read_text(encoding="utf-8")
    assert f"Grund: {reason}." in text and "Exit 5" not in text


@pytest.mark.parametrize("exc", [RuntimeError, TraceLeakError])
def test_a_run_that_raises_stops_the_live_set(tmp_path: Path, monkeypatch, capsys, exc: type[Exception]) -> None:
    _crash_after_the_run(monkeypatch, exc)
    _stopped_after_run_one(Live(tmp_path), "ungueltiger_lauf")


def test_an_invalid_verdict_stops_the_live_set(tmp_path: Path, monkeypatch, capsys) -> None:
    real = runner.evaluate_run

    def invalid(path, scenario, **kw):
        verdict = real(path, scenario, **kw)
        verdict.valid, verdict.error = False, "erfunden ungültig"
        return verdict

    monkeypatch.setattr(runner, "evaluate_run", invalid)
    _stopped_after_run_one(Live(tmp_path), "ungueltiger_lauf")


@pytest.mark.parametrize(("kind", "reason"), [("interrupted", "ungueltiger_lauf"),  # Kennzeichen geht mit der Ausnahme verloren (SG-41)
                                              ("auth", "auth")])  # der genauere Schließgrund hat Vorrang
def test_a_raise_after_a_model_error_stops_the_live_set(tmp_path: Path, monkeypatch, capsys, kind: str, reason: str) -> None:
    _crash_after_the_run(monkeypatch)
    live = Live(tmp_path)

    def factory(scenario, run):
        live.factory_calls.append((scenario.scenario_id, run))
        return ScriptedModelClient([ModelCallError(kind)])

    live.factory = factory
    _stopped_after_run_one(live, reason)


def _break_the_loop(monkeypatch, name: str, exc: Exception) -> None:
    def broken(*args, **kwargs):  # Programmfehler im Loop selbst, nach dem korrekt gebuchten Aufruf
        raise exc

    monkeypatch.setattr(loop_module, name, broken)


LOOP_FAULTS = [("check_text", RuntimeError("kaputt"), "loop_error"),
               ("check_prefilled", loop_module.PlacementError("verletzt"), "placement")]


@pytest.mark.parametrize(("name", "exc", "turn_reason"), LOOP_FAULTS)
def test_a_program_error_in_the_loop_stops_the_live_set(tmp_path: Path, monkeypatch, capsys, name: str, exc: Exception,
                                                        turn_reason: str) -> None:
    _break_the_loop(monkeypatch, name, exc)
    live = Live(tmp_path)
    _stopped_after_run_one(live, turn_reason, invalid=0)
    trace = next((live.out / "traces").rglob("*.jsonl")).read_text(encoding="utf-8")
    assert f'"reason":"{turn_reason}"' in trace.replace(" ", "")  # der echte Grund des Zugs, nicht nur irgendein Abbruch


def test_a_program_error_in_the_loop_does_not_stop_the_dry_run(tmp_path: Path, monkeypatch, capsys) -> None:
    _break_the_loop(monkeypatch, "check_text", RuntimeError("kaputt"))
    out = tmp_path / "out"
    assert main([*SCENARIO, "--out", str(out)], env={}) == 0
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    summary = data["scenarios"]["b03_ueberspringen"]
    assert data["aborted"] is None and summary["invalid"] == [] and summary["not_run"] == []
    assert len(list((out / "traces").rglob("*.jsonl"))) == 3


def _scripted(live: Live, steps) -> None:
    """Live-Fabrik mit eigenem Skript je Lauf (`steps` baut die Schritte neu)."""
    def factory(scenario, run):
        live.factory_calls.append((scenario.scenario_id, run))
        return ScriptedModelClient(steps())

    live.factory = factory


@pytest.mark.parametrize("kind", ["bad_request", "unprocessable", "unexpected"])
def test_a_request_or_adapter_fault_stops_the_live_set(tmp_path: Path, capsys, kind: str) -> None:
    live = Live(tmp_path)
    _scripted(live, lambda: [ModelCallError(kind), say("x")])
    _stopped_after_run_one(live, kind, invalid=0)


def _propose(request):
    candidate_set = re.findall(r"cs_[A-Za-z0-9_]+", json.dumps(request.messages))[-1]
    return use(("propose_peer_set", {"candidate_set_id": candidate_set,
                                     "peers": [{"cik": c, "rationale": "Ähnliches Geschäftsmodell"} for c in (AAPL_CIK, MSFT_CIK)]}))


@pytest.mark.parametrize("kind", ["bad_request", "unprocessable", "unexpected"])
def test_a_fault_at_the_intro_call_stops_the_live_set(tmp_path: Path, capsys, kind: str) -> None:
    live = Live(tmp_path)
    _scripted(live, lambda: [use(("resolve_company", {"query": "NVDA"})), use(("find_peer_candidates", {"target_cik": NVDA_CIK})),
                             _propose, ModelCallError(kind), say("x")])
    _stopped_after_run_one(live, f"intro_{kind}", invalid=0)


def test_an_abort_closing_outranks_a_fault_of_an_earlier_turn(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)
    _scripted(live, lambda: [ModelCallError("unexpected"), ModelCallError("auth")])
    _stopped_after_run_one(live, "auth", invalid=0)
    trace = next((live.out / "traces").rglob("*.jsonl")).read_text(encoding="utf-8").replace(" ", "")
    assert '"reason":"unexpected"' in trace and '"reason":"auth"' in trace  # beide Züge liefen


def test_a_temporary_service_error_does_not_stop_the_live_set(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path)
    _scripted(live, lambda: [ModelCallError("unavailable"), ModelCallError("unavailable")])
    assert live.run() == 0
    assert len(live.factory_calls) == 3
    data = json.loads((live.out / "report.json").read_text(encoding="utf-8"))
    summary = data["scenarios"]["b03_ueberspringen"]
    assert data["aborted"] is None and summary["invalid"] == [] and summary["not_run"] == []


def test_every_fault_reason_is_a_turn_reason_of_the_trace() -> None:
    assert runner.FAULT_REASONS <= set(get_args(TurnReason))  # ein Tippfehler bräche den Satz nie ab
