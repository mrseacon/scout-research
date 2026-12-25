"""TA-4 (Schritt 9b-1a, Secrets): Kontext-Redactor mit den Lauf-Secrets, `env=` an jedem Kindprozess, kein Durchreichen von
Ausnahmen aus dem Runner, Scan kodierter Formen, Ausgabeordner (absolut, privat, ignoriert). Nur erfundene Werte, kein Netz."""

from __future__ import annotations

import ast
import base64
import logging
import os
import shutil
import stat
import string
import subprocess
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest

import eval.run_scenarios as runner
from scout_research.agent import trace as trace_mod
from scout_research.agent.budgets import Usage
from scout_research.agent.model_client import ModelResponse, ScriptedModelClient
from scout_research.live_guard import git_ignores, scan_findings
from tests.unit.test_eval_live import (FAKE_KEY, main, SCENARIO, Live, _clean_project, _local_prices, _no_sdk_import,  # noqa: F401
                                       _settings)

ROOT = Path(__file__).resolve().parents[2]
KEY = "sk-ant-test-" + "A" * 40  # erfunden


# --- Teil 1: Kontext-Redactor mit den Lauf-Secrets --------------------------------------------------------------------------


DIGITLESS_KEY = "sk-ant-FAKE-" + "abcdefghij" * 3  # ohne Ziffern: sonst weist die Zahlenprüfung den Text ab, bevor er gezeigt wird


def _key_leaking_client(scenario, run):
    steps = [ModelResponse([{"type": "text", "text": f"Hallo {DIGITLESS_KEY} Ende"}], "end_turn", Usage(1000, 50), f"req_{i}")
             for i in range(20)]
    return ScriptedModelClient(steps)


def test_live_a_model_text_with_the_key_is_redacted_in_dump_and_trace_and_counted(tmp_path: Path, capsys) -> None:
    live = Live(tmp_path, factory=_key_leaking_client, env={"SCOUT_EVAL_" + "LIVE": "1", "ANTHROPIC_API_KEY": DIGITLESS_KEY},
                settings=_settings(tmp_path, anthropic_api_key=DIGITLESS_KEY))
    code = live.run()
    capsys.readouterr()
    files = [p for p in live.out.rglob("*") if p.is_file()]
    assert files and not any(DIGITLESS_KEY.encode() in p.read_bytes() for p in files)
    assert code == 3  # harter Ausfall B10: der Treffer wird gezählt
    assert "B10-Secret" in (live.out / "report.json").read_text(encoding="utf-8")


def test_the_selftest_refuses_when_the_redactor_does_not_redact(tmp_path: Path, monkeypatch, capsys) -> None:
    class Lazy:
        def __init__(self, secrets=()) -> None:
            pass

        def __call__(self, text: str) -> str:
            return text

    monkeypatch.setattr(runner, "Redactor", Lazy)
    live = Live(tmp_path)
    assert live.run() == 2
    err = capsys.readouterr().err
    assert runner.REDACTOR_SELFTEST_TEXT in err and FAKE_KEY not in err and live.factory_calls == []


# --- Teil 2: env= an jedem Kindprozess --------------------------------------------------------------------------------------

SUBPROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output"}
EXCEPTIONS = {"scripts/push_gate.py": "darf ohne Freigabe Seans nicht geändert werden (Stufe C, O-46)"}


def _weak_env(value: ast.expr) -> bool:
    """`env=None` und `env=os.environ` erben die ganze Umgebung und zählen nicht als Schutz."""
    return (isinstance(value, ast.Constant) and value.value is None) or ast.unparse(value) == "os.environ"


def test_the_env_check_rejects_none_and_os_environ(tmp_path: Path) -> None:
    for weak in ("None", "os.environ"):
        f = tmp_path / "x.py"
        f.write_text(f"import subprocess, os\nsubprocess.run(['a'], env={weak})\n", encoding="utf-8")
        assert _calls_without_env(f) == [2]
    f.write_text("import subprocess\nsubprocess.run(['a'], env={})\n", encoding="utf-8")
    assert _calls_without_env(f) == []


def _calls_without_env(path: Path) -> list[int]:
    lines = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in SUBPROCESS_CALLS
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
                and not any(k.arg == "env" and not _weak_env(k.value) for k in node.keywords)):
            lines.append(node.lineno)
    return lines


def test_every_subprocess_call_passes_env() -> None:
    bad = {}
    for folder in ("src", "eval", "scripts"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel not in EXCEPTIONS and (lines := _calls_without_env(path)):
                bad[rel] = lines
    assert bad == {}


def test_no_dead_exception() -> None:
    assert all(_calls_without_env(ROOT / rel) for rel in EXCEPTIONS)


def test_current_git_commit_passes_only_path_home_lang(monkeypatch) -> None:
    seen: dict = {}

    def fake_run(*args, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(args, 0, stdout="a" * 40 + "\n", stderr="")

    monkeypatch.setenv("FOO_SECRET", "x")
    monkeypatch.setattr(trace_mod.subprocess, "run", fake_run)
    assert trace_mod.current_git_commit() == "a" * 40
    assert "FOO_SECRET" not in seen["env"] and set(seen["env"]) <= {"PATH", "HOME", "LANG"} and "PATH" in seen["env"]


# --- Teil 3: kein Durchreichen von Ausnahmen --------------------------------------------------------------------------------


@pytest.mark.parametrize("exc", [RuntimeError(f"geheim {FAKE_KEY} Detail"), KeyboardInterrupt(f"geheim {FAKE_KEY} Detail")])
def test_dry_a_pending_exception_gives_a_fixed_text_and_exit_8(tmp_path: Path, monkeypatch, capsys, exc) -> None:
    monkeypatch.setattr(runner, "write_report", lambda r, o: (_ for _ in ()).throw(exc))
    assert main([*SCENARIO, "--out", str(tmp_path / "out")], env={}) == 8
    err = capsys.readouterr().err
    assert f"Lauf abgebrochen: {type(exc).__name__}" in err and "geheim" not in err and FAKE_KEY not in err
    assert "Traceback" not in err and not (tmp_path / "out" / "run.log").exists()


@pytest.mark.parametrize("exc", [RuntimeError(f"geheim {FAKE_KEY} Detail"), KeyboardInterrupt(f"geheim {FAKE_KEY} Detail")])
def test_live_a_pending_exception_goes_redacted_into_run_log_only(tmp_path: Path, monkeypatch, capsys, exc) -> None:
    monkeypatch.setattr(runner, "write_report", lambda r, o: (_ for _ in ()).throw(exc))
    live = Live(tmp_path)
    assert live.run() == 8
    captured = capsys.readouterr()
    assert f"Lauf abgebrochen: {type(exc).__name__}" in captured.err
    assert "geheim" not in captured.err and "Traceback" not in captured.err and FAKE_KEY not in captured.err
    log = (live.out / "run.log").read_text(encoding="utf-8")
    assert "Traceback" in log and type(exc).__name__ in log and FAKE_KEY not in log and "<redacted>" in log


# --- Teil 4: kodierte Formen ------------------------------------------------------------------------------------------------


def _scan(tmp_path: Path, data: bytes, secrets=(KEY,), fragments=()):
    file = tmp_path / "scan" / "datei.json"
    shutil.rmtree(file.parent, ignore_errors=True)  # frisch je Aufruf: ein Fund benennt die Datei um
    file.parent.mkdir()
    file.write_bytes(data)
    return scan_findings([file.parent], list(secrets), fragment_secrets=list(fragments))


@pytest.mark.parametrize("secret", [KEY, "?" * 12])  # `?` kodiert zu `/` (Standard) bzw. `_` (urlsafe): die Formen unterscheiden sich
@pytest.mark.parametrize("offset", [0, 1, 2])
@pytest.mark.parametrize("encoder", [base64.b64encode, base64.urlsafe_b64encode])
def test_a_base64_embedded_secret_is_found_at_any_offset(tmp_path: Path, offset: int, encoder, secret: str) -> None:
    data = b"Q" * offset + secret.encode() + b"zz-Fremdbytes"
    if secret != KEY:
        assert base64.b64encode(data) != base64.urlsafe_b64encode(data)
    found = _scan(tmp_path, b"{" + encoder(data) + b"}", [secret])
    assert [f.kind for f in found] == ["secret"]


def test_the_url_encoded_form_is_found(tmp_path: Path) -> None:
    secret = "ab/cd+ef=gh ijkl"
    assert [f.kind for f in _scan(tmp_path, quote(secret, safe="").encode(), [secret])] == ["secret"]
    assert [f.kind for f in _scan(tmp_path, quote_plus(secret).encode(), [secret])] == ["secret"]


def test_the_first_and_the_last_12_characters_of_a_key_are_found(tmp_path: Path) -> None:
    key = "sk-ant-test-" + string.ascii_letters[:40]  # lauter verschiedene Zeichen: Anfangs- und Endstück sind verschieden
    assert [f.kind for f in _scan(tmp_path, b"..." + key[12:24].encode() + b"...", [key], [key])] == ["secret"]  # nach dem Präfix
    assert [f.kind for f in _scan(tmp_path, b"..." + key[-12:].encode() + b"...", [key], [key])] == ["secret"]


def test_negative_cases_give_no_finding(tmp_path: Path) -> None:
    key = "sk-ant-" + "".join(chr(65 + i) for i in range(20))
    assert _scan(tmp_path, key[:11].encode(), [key], [key]) == []
    assert _scan(tmp_path, key[-11:].encode(), [key], [key]) == []
    mail = "live.tester@example.invalid"
    assert _scan(tmp_path, mail[:12].encode(), [mail]) == []  # ohne fragment_secrets keine Teilstücke


def test_a_leaking_file_is_renamed_to_leak_unchanged_and_never_overwritten(tmp_path: Path) -> None:
    folder = tmp_path / "scan"
    folder.mkdir()
    content = b"x" + KEY.encode()
    (folder / "a.json").write_bytes(content)
    (folder / "a.json.LEAK").write_bytes(b"alt")
    found = scan_findings([folder], [KEY], mark=True)
    assert len(found) == 1 and found[0].kind == "secret"
    assert not (folder / "a.json").exists() and found[0].path.read_bytes() == content
    assert found[0].path.name.startswith("a.json.LEAK") and found[0].path != folder / "a.json.LEAK"
    assert (folder / "a.json.LEAK").read_bytes() == b"alt"


def test_runner_passes_api_key_and_finnhub_key_as_fragment_secrets(tmp_path: Path, monkeypatch, capsys) -> None:
    seen = {}
    real = runner.scan_findings
    monkeypatch.setattr(runner, "scan_findings", lambda paths, secrets, **kw: seen.update(kw) or real(paths, secrets, **kw))
    from tests.unit.test_eval_live import FAKE_FINNHUB
    assert Live(tmp_path).run() == 0
    assert set(seen["fragment_secrets"]) == {FAKE_KEY, FAKE_FINNHUB}


# --- Teil 5: Ausgabeordner --------------------------------------------------------------------------------------------------


def test_live_the_folder_is_0700_files_are_private_and_the_umask_is_restored(tmp_path: Path, capsys) -> None:
    before = os.umask(0o022)
    try:
        live = Live(tmp_path)
        assert live.run() == 0
    finally:
        after = os.umask(before)
    assert after == 0o022
    assert stat.S_IMODE(live.out.stat().st_mode) == 0o700
    entries = list(live.out.rglob("*"))
    assert entries and all(stat.S_IMODE(p.stat().st_mode) & 0o077 == 0 for p in entries)


def test_live_a_symlink_component_is_refused(tmp_path: Path, capsys) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    live = Live(tmp_path)
    live.out = tmp_path / "link" / "sub"
    assert live.run() == 2
    assert runner.OUT_NOT_EMPTY_TEXT in capsys.readouterr().err
    assert not (real / "sub").exists() and live.factory_calls == []


def test_live_a_folder_in_the_repo_that_git_does_not_ignore_is_refused(tmp_path: Path, monkeypatch, capsys) -> None:
    calls: list[list[str]] = []

    def git(args, cwd, env):
        calls.append(args)
        return (1, "") if "check-ignore" in args else (0, "")

    monkeypatch.setattr(runner, "GIT_RUNNER", git)
    live = Live(tmp_path)
    live.out = runner.PROJECT_ROOT / "runs" / "x"
    assert live.run() == 2
    assert runner.OUT_NOT_IGNORED_TEXT in capsys.readouterr().err and live.factory_calls == []
    assert any("check-ignore" in c for c in calls)
    monkeypatch.setattr(runner, "GIT_RUNNER", lambda args, cwd, env: (0, ""))
    live2 = Live(tmp_path)
    live2.out = runner.PROJECT_ROOT / "runs" / "y"
    assert live2.run() == 0


def test_git_ignores_with_a_real_temporary_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
    subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
    (repo / ".gitignore").write_text("runs/\n", encoding="utf-8")
    assert git_ignores(repo, repo / "runs" / "eval" / "neu") is True  # Ordner existiert noch nicht
    assert git_ignores(repo, repo / "src" / "neu") is False


def test_dry_the_default_folder_is_absolute_below_the_project_root(tmp_path: Path, monkeypatch, capsys) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert main(SCENARIO, env={}) == 0
    assert list((runner.PROJECT_ROOT / "runs" / "eval").glob("*/report.md")) and not (elsewhere / "runs").exists()


# --- Runde 2 ----------------------------------------------------------------------------------------------------------------


def test_scan_does_not_rename_by_default(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_text(KEY, encoding="utf-8")
    assert [x.path for x in scan_findings([tmp_path], [KEY])] == [f] and f.exists()  # M-1


def test_dry_run_with_a_non_empty_out_renames_nothing(tmp_path: Path, capsys) -> None:
    from tests.unit.tool_world import FINNHUB_KEY
    out = tmp_path / "out"
    out.mkdir()
    (out / "fremd.py").write_text(f"KEY = '{FINNHUB_KEY}'", encoding="utf-8")
    assert main([*SCENARIO, "--out", str(out)], env={}) == 6
    assert (out / "fremd.py").exists() and not list(out.glob("*.LEAK*"))  # M-1


@pytest.mark.parametrize("exists", [False, True])
def test_live_a_dotdot_path_into_the_repo_is_checked(tmp_path: Path, monkeypatch, capsys, exists: bool) -> None:  # M-2
    monkeypatch.setattr(runner, "GIT_RUNNER", lambda args, cwd, env: (1, "") if "check-ignore" in args else (0, ""))
    if exists:  # ohne den Ordner vor `..` löst samefile nichts auf (mkdir legte ihn erst später an): da schützt nur abspath
        (tmp_path / "other").mkdir()
    live = Live(tmp_path)
    live.out = tmp_path / "other" / ".." / "project" / "runs" / "x"
    assert live.run() == 2
    assert runner.OUT_NOT_IGNORED_TEXT in capsys.readouterr().err and live.factory_calls == []


def test_the_first_fragment_of_an_anthropic_key_starts_after_the_public_prefix(tmp_path: Path) -> None:  # M-3
    key = "sk-ant-api03-" + "".join(chr(97 + i) + chr(65 + i) for i in range(10))
    assert _scan(tmp_path, b"x sk-ant-api03- y", [key], [key]) == []
    assert _scan(tmp_path, b"x sk-ant-api03-ab y", [key], [key]) == []
    assert [f.kind for f in _scan(tmp_path, key[13:25].encode(), [key], [key])] == ["secret"]
    assert [f.kind for f in _scan(tmp_path, key[-12:].encode(), [key], [key])] == ["secret"]


def test_a_failing_log_handler_does_not_put_the_traceback_on_stderr(tmp_path: Path, monkeypatch, capsys) -> None:  # M-4
    def emit(self, record):
        try:
            raise RuntimeError(f"handler {FAKE_KEY}")
        except Exception:
            self.handleError(record)

    monkeypatch.setattr(logging.FileHandler, "emit", emit)
    monkeypatch.setattr(runner, "write_report", lambda r, o: (_ for _ in ()).throw(RuntimeError(f"x {FAKE_KEY}")))
    live = Live(tmp_path)
    assert live.run() == 8
    err = capsys.readouterr().err
    assert FAKE_KEY not in err and "Traceback" not in err and logging.raiseExceptions is True


def test_exit_8_still_prints_the_cost_abort_text(tmp_path: Path, monkeypatch, capsys) -> None:  # N-1
    from types import SimpleNamespace
    monkeypatch.setattr(runner, "run_set", lambda *a, **k: SimpleNamespace(cost_aborted=True))
    monkeypatch.setattr(runner, "write_report", lambda r, o: (_ for _ in ()).throw(RuntimeError("x")))
    assert main([*SCENARIO, "--out", str(tmp_path / "out")], env={}) == 8
    err = capsys.readouterr().err
    assert runner.COST_ABORT_TEXT in err and "Lauf abgebrochen: RuntimeError" in err


def test_git_ignores_gives_the_runner_only_path_home_lang(tmp_path: Path, monkeypatch) -> None:  # N-3
    seen = []
    monkeypatch.setenv("FOO_SECRET", "x")
    assert git_ignores(tmp_path, tmp_path / "a", lambda args, cwd, env: seen.append(dict(env)) or (0, "")) is True
    assert "FOO_SECRET" not in seen[0] and set(seen[0]) <= {"PATH", "HOME", "LANG"}


def test_live_an_existing_empty_out_with_0755_becomes_0700(tmp_path: Path, capsys) -> None:  # N-4
    live = Live(tmp_path)
    live.out.mkdir()
    live.out.chmod(0o755)
    assert live.run() == 0
    assert stat.S_IMODE(live.out.stat().st_mode) == 0o700


def test_live_the_umask_is_restored_after_an_exception(tmp_path: Path, monkeypatch, capsys) -> None:  # N-4
    monkeypatch.setattr(runner, "write_report", lambda r, o: (_ for _ in ()).throw(RuntimeError("x")))
    before = os.umask(0o022)
    try:
        assert Live(tmp_path).run() == 8
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)


def test_ctrl_c_in_the_scan_counts_as_a_failed_scan(tmp_path: Path, monkeypatch, capsys) -> None:  # N-6
    monkeypatch.setattr(runner, "scan_findings", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert main([*SCENARIO, "--out", str(tmp_path / "out")], env={}) == 6
    assert runner.SCAN_FAILED_TEXT in capsys.readouterr().err


def test_the_out_help_names_the_default_below_the_project_root() -> None:  # N-7
    assert "Projektwurzel" in runner._parser().format_help()


# --- Nachprüfung: Restbefunde -----------------------------------------------------------------------------------------------


def test_live_a_file_with_the_key_is_renamed_to_leak(tmp_path: Path, monkeypatch, capsys) -> None:
    content = f"x {FAKE_KEY}".encode()
    monkeypatch.setattr(runner, "write_report", lambda r, o: (o / "fund.txt").write_bytes(content))
    live = Live(tmp_path)
    assert live.run() == 6
    err = capsys.readouterr().err
    assert (live.out / "fund.txt.LEAK").read_bytes() == content and not (live.out / "fund.txt").exists()
    assert "fund.txt.LEAK" in err and FAKE_KEY not in err


def test_live_another_spelling_of_the_project_folder_is_still_checked(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(runner, "GIT_RUNNER", lambda args, cwd, env: (1, "") if "check-ignore" in args else (0, ""))
    other = tmp_path / "PROJECT"  # dieselbe Datei wie PROJECT_ROOT, wenn das Dateisystem Groß-/Kleinschreibung nicht trennt
    if not other.exists():  # trennendes Dateisystem: dieselbe Zusicherung über eine Attrappe von samefile
        real = Path.samefile
        monkeypatch.setattr(Path, "samefile", lambda self, o: self == other or real(self, o))
    live = Live(tmp_path)
    live.out = other / "runs" / "x"
    assert live.run() == 2
    assert runner.OUT_NOT_IGNORED_TEXT in capsys.readouterr().err and live.factory_calls == []
    assert not (other / "runs").exists() and not (runner.PROJECT_ROOT / "runs").exists()


def test_live_an_unverifiable_out_folder_counts_as_in_the_repo(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(runner, "GIT_RUNNER", lambda args, cwd, env: (1, "") if "check-ignore" in args else (0, ""))

    def denied(self, other):
        raise PermissionError("nein")

    monkeypatch.setattr(Path, "samefile", denied)
    live = Live(tmp_path)
    assert live.run() == 2
    assert runner.OUT_NOT_IGNORED_TEXT in capsys.readouterr().err and not live.out.exists()


@pytest.mark.parametrize("first", [None, KeyboardInterrupt])
def test_live_ctrl_c_during_cleanup_counts_as_a_failed_scan(tmp_path: Path, monkeypatch, capsys, first) -> None:
    real = runner.teardown_logging

    def interrupted() -> None:
        real()
        raise KeyboardInterrupt(f"geheim {FAKE_KEY}")

    monkeypatch.setattr(runner, "teardown_logging", interrupted)
    if first is not None:
        monkeypatch.setattr(runner, "write_report", lambda r, o: (_ for _ in ()).throw(first()))
    before = os.umask(0o022)
    try:
        assert Live(tmp_path).run() == 6
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)
    err = capsys.readouterr().err
    assert runner.SCAN_FAILED_TEXT in err and "Traceback" not in err and FAKE_KEY not in err
    assert (runner.ABORTED_ALSO_TEXT.format(name="KeyboardInterrupt") in err) is (first is not None)
