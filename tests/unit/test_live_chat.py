"""Live-Modus der CLI (Schritt 9b-1b, TA-1b-2), nur mit Skript-Modell und synthetischer Welt: kein Netz, kein echter Key, kein
`anthropic`-Import, Kostenbuch und Projektwurzel in Wegwerf-Ordnern."""

from __future__ import annotations

import ast
import io
import json
import logging
import os
import pty
import re
import select
import signal
import stat
import subprocess
import sys
import termios
import time
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

from scout_research import cli, live_chat, live_guard, scratch
from scout_research.agent import spend
from scout_research.agent.budgets import Price, Usage, cost_usd
from scout_research.agent.loop import AgentLoop, LoopState, TurnResult
from scout_research.agent.model_client import AnthropicAdapter, ModelCallError, ScriptedModelClient
from scout_research.agent.trace import TraceLeakError, TraceWriter, validate_trace_file
from scout_research.tools.commentary import render_table
from tests.unit.loop_harness import COMMENTARY, say, use
from tests.unit.test_eval_live import FAKE_FINNHUB, FAKE_KEY, FAKE_MAIL, FILE_PRICE, _settings, write_local_prices
from tests.unit.tool_world import NVDA_CIK, standard_world

REPO = Path(__file__).resolve().parents[2]
TABLE_HEAD = "| Ticker | Periodenende | revenue |"
STOP_SIGNALS = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}


@pytest.fixture(autouse=True)
def _no_sdk_import():
    before = "anthropic" in sys.modules
    yield
    assert before or "anthropic" not in sys.modules


@pytest.fixture(autouse=True)
def flushes(tmp_path: Path, monkeypatch) -> list[str]:
    """Fake-Projektwurzel, sauberes git, Preisdatei, Kostenbuch im Wegwerf-Ordner; `tcflush` als Spion (echt: die pty-Tests)."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(live_chat, "PROJECT_ROOT", root)
    monkeypatch.setattr(live_chat, "GIT_RUNNER", lambda args, cwd, env: (0, ""))
    monkeypatch.setattr(live_chat, "LOCAL_PRICES", write_local_prices(root))
    spend.create_book(spend.ledger_dir() / spend.LEDGER_FILE_NAME)
    order: list[str] = []
    monkeypatch.setattr(live_chat, "termios", SimpleNamespace(TCIFLUSH=termios.TCIFLUSH,
                                                              tcflush=lambda stream, queue: order.append("flush")))
    return order


# --- Skript -----------------------------------------------------------------------------------------------------------


def _find(pattern: str, request) -> str:
    return re.findall(pattern, json.dumps(request.messages))[-1]


def _cancellable(step):
    """Wie der echte Adapter: Strg+C bzw. SIGTERM während des Aufrufs wird `ModelCallError("interrupted")`."""
    def run(request):
        try:
            return step(request)
        except KeyboardInterrupt:
            raise ModelCallError("interrupted") from None

    return run


def _propose(request):
    ciks = [c for c in ("0000320193", "0000789019")]
    return use(("propose_peer_set", {"candidate_set_id": _find(r"cs_[A-Za-z0-9]+", request),
                                     "peers": [{"cik": c, "rationale": "Ähnliches Geschäftsmodell"} for c in ciks]}))


PROPOSAL_STEPS = [use(("resolve_company", {"query": "NVDA"})), use(("find_peer_candidates", {"target_cik": NVDA_CIK})), _propose,
                  say("Hier ist mein Vorschlag.")]
TABLE_STEPS = [lambda r: use(("compute_comps_table", {"peer_set_id": _find(r"ps_[A-Za-z0-9]+", r)})),
               lambda r: use(("submit_commentary", {"comps_table_id": _find(r"ct_[A-Za-z0-9]+", r), "text": COMMENTARY}))]
ASK = "Mach Comps für NVDA"


class Chat:
    """Eine Live-Sitzung mit Attrappen. `lines` sind die Eingaben nach der Freigabe; danach folgt EOF. Ein aufrufbarer
    Eintrag wird beim Lesen ausgeführt, eine Ausnahme geworfen."""

    def __init__(self, tmp_path: Path, *lines, answer="LIVE", steps=(), tty=True, env=None, settings=None) -> None:
        self.queue = [answer, *lines]
        self.client = ScriptedModelClient(list(steps))
        self.tty = tty
        self.env = {"ANTHROPIC_API_KEY": FAKE_KEY} if env is None else env
        self.settings = settings or _settings(tmp_path)
        self.out = tmp_path / "out"
        self.prompts: list[str] = []
        self.clients = self.contexts = 0
        self.ctx = None

    @property
    def left(self) -> int:
        """Nicht verbrauchte Skriptschritte: so viele Aufrufe haben nicht stattgefunden."""
        return len(self.client._steps)

    def isatty(self) -> bool:
        return self.tty() if callable(self.tty) else self.tty

    def input(self, prompt: str) -> str:
        self.prompts.append(prompt)
        item = self.queue.pop(0) if self.queue else EOFError()
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return item

    def make_client(self):
        self.clients += 1
        return self.client

    def make_context(self, settings, secrets, language):
        self.contexts += 1
        self.ctx = standard_world().context(output_language=language, secrets_to_redact=secrets)
        return self.ctx

    def run(self, **over) -> int:
        kwargs = dict(client_factory=self.make_client, context_factory=self.make_context, env=self.env, isatty=self.isatty,
                      input_fn=self.input, settings_loader=lambda: self.settings)
        kwargs.update(over)
        try:
            return live_chat.run_live(self.out, **kwargs)
        except BaseException as exc:  # nichts entweicht aus run_live; Strg+C bräche sonst pytest ab
            pytest.fail(f"entwich aus run_live: {type(exc).__name__}", pytrace=False)

    def trace(self) -> list:
        return validate_trace_file(next(self.out.rglob("*.jsonl")))


def _booked() -> float:
    data = json.loads((spend.ledger_dir() / spend.LEDGER_FILE_NAME).read_text(encoding="utf-8"))
    assert data["open"] == {}
    return sum(data["days"].values())


# --- Vollständiger Ablauf ----------------------------------------------------------------------------------------------


def test_a_full_session_shows_proposal_table_and_commentary_and_reconciles(tmp_path: Path, capsys) -> None:
    before = {s: signal.getsignal(s) for s in STOP_SIGNALS}
    mask = os.umask(0o022)
    try:
        chat = Chat(tmp_path, ASK, "/confirm", "/quit", steps=[*PROPOSAL_STEPS, *TABLE_STEPS])
        assert chat.run() == 0
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(mask)
    shown = capsys.readouterr()
    assert "Vorschlag für das Peer-Set" in shown.out and TABLE_HEAD in shown.out and "Kommentar:" in shown.out
    assert cli.DEMO_NOTICE not in shown.out and FAKE_KEY not in shown.out + shown.err
    events = chat.trace()
    assert events[-1].event == "end" and events[-1].dropped_events == 0 and events[0].run_mode == "interactive"
    charged = sum(e.charged_usd for e in events if e.event == "model_call")
    assert _booked() == pytest.approx(charged) and charged > 0
    assert f"{charged:.4f} $" in shown.out.splitlines()[-1] and ".jsonl" in shown.out.splitlines()[-2]
    assert stat.S_IMODE(chat.out.stat().st_mode) == 0o700
    assert {stat.S_IMODE(p.stat().st_mode) for p in chat.out.rglob("*") if p.is_file()} == {0o600}
    assert (chat.out / "run.log").is_file()
    assert {s: signal.getsignal(s) for s in STOP_SIGNALS} == before
    with spend.LiveLock():  # die Sperre ist wieder frei
        pass


# --- Vor dem ersten Aufruf -----------------------------------------------------------------------------------------------


def _refused(chat: Chat, capsys, text: str, *, asked: int = 0) -> None:
    assert chat.run() == 2
    captured = capsys.readouterr()
    assert captured.err.strip() == text and FAKE_KEY not in captured.out + captured.err
    assert (chat.clients, chat.contexts, len(chat.prompts)) == (0, 0, asked) and not (chat.out / "run.log").exists()


def test_without_a_terminal_nothing_is_read(tmp_path: Path, capsys) -> None:
    chat = Chat(tmp_path, tty=False)
    _refused(chat, capsys, live_chat.NOT_A_TERMINAL_TEXT)
    assert not chat.out.exists()


@pytest.mark.parametrize("stdin_tty, stdout_tty, expected", [(True, False, False), (False, True, False), (True, True, True)])
def test_the_default_terminal_check_needs_stdin_and_stdout(monkeypatch, stdin_tty, stdout_tty, expected) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: stdin_tty))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: stdout_tty))
    assert live_chat._is_terminal() is expected


@pytest.mark.parametrize("encoding", ["ascii", "latin-1"])
def test_stdout_must_be_utf8(tmp_path: Path, monkeypatch, capsys, encoding: str) -> None:
    chat = Chat(tmp_path)
    stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", stream)
        assert chat.run() == 2
    assert capsys.readouterr().err.strip() == live_chat.ENCODING_TEXT and chat.prompts == [] and chat.clients == 0


@pytest.mark.parametrize("case", ["no_key", "unsafe_env", "dirty", "dotenv"])
def test_the_environment_checks_come_first(tmp_path: Path, monkeypatch, capsys, case: str) -> None:
    chat = Chat(tmp_path)
    if case == "no_key":
        chat.env, text = {}, live_guard.NO_KEY_TEXT
    elif case == "unsafe_env":
        chat.env["HTTPS_PROXY"], text = "http://x", live_guard.UNSAFE_ENV_TEXT.format(names="HTTPS_PROXY")
    elif case == "dirty":
        monkeypatch.setattr(live_chat, "GIT_RUNNER", lambda args, cwd, env: (0, " M x\n"))
        text = live_guard.DIRTY_TREE_TEXT
    else:
        (live_chat.PROJECT_ROOT / ".env").write_text(f"ANTHROPIC_API_KEY={FAKE_KEY}\n", encoding="utf-8")
        text = live_guard.DOTENV_KEY_TEXT
    _refused(chat, capsys, text)


def test_a_held_lock_refuses_before_settings_and_client(tmp_path: Path, capsys) -> None:
    chat = Chat(tmp_path)

    def never():
        raise AssertionError("Settings gelesen")

    with spend.LiveLock():
        assert chat.run(settings_loader=never) == 2
    assert capsys.readouterr().err.strip() == live_guard.LOCK_BUSY_TEXT and chat.clients == 0


def test_the_lock_is_held_for_the_whole_session(tmp_path: Path, capsys) -> None:
    seen: list[str] = []

    def probe():
        try:
            with spend.LiveLock():
                seen.append("frei")
        except spend.LiveLockBusy:
            seen.append("belegt")
        return "/quit"

    assert Chat(tmp_path, probe).run() == 0 and seen == ["belegt"]


@pytest.mark.parametrize("case", ["not_empty", "in_repo"])
def test_the_output_folder_is_checked(tmp_path: Path, monkeypatch, capsys, case: str) -> None:
    chat = Chat(tmp_path)
    if case == "not_empty":
        chat.out.mkdir()
        (chat.out / "fremd").write_text("x", encoding="utf-8")
        text = live_guard.OUT_NOT_EMPTY_TEXT
    else:
        chat.out = live_chat.PROJECT_ROOT / "raus"
        monkeypatch.setattr(live_chat, "GIT_RUNNER", lambda args, cwd, env: (1, "") if "check-ignore" in args else (0, ""))
        text = live_guard.OUT_NOT_IGNORED_TEXT
    _refused(chat, capsys, text.replace("--out", "--runs-dir"))


def test_the_default_output_folder_is_under_the_project_and_relative_paths_become_absolute(tmp_path: Path, monkeypatch) -> None:
    chat = Chat(tmp_path, "/quit")
    chat.out = None
    assert chat.run() == 0
    assert len(list((live_chat.PROJECT_ROOT / "runs" / "chat").glob("*/run.log"))) == 1
    monkeypatch.chdir(tmp_path)
    chat = Chat(tmp_path, "/quit")
    chat.out = Path("relativ/../hier")
    assert chat.run() == 0 and (tmp_path / "hier" / "run.log").is_file()


def test_a_relative_folder_from_inside_the_repository_is_still_checked(tmp_path: Path, monkeypatch, capsys) -> None:
    sub = live_chat.PROJECT_ROOT / "src"
    sub.mkdir()
    monkeypatch.chdir(sub)
    monkeypatch.setattr(live_chat, "GIT_RUNNER", lambda args, cwd, env: (1, "") if "check-ignore" in args else (0, ""))
    chat = Chat(tmp_path)
    chat.out = Path("raus")
    assert chat.run() == 2 and chat.clients == 0 and not (sub / "raus").exists()


@pytest.mark.parametrize("case", ["settings", "key_differs", "prices", "ledger"])
def test_settings_key_prices_and_ledger_are_checked(tmp_path: Path, monkeypatch, capsys, case: str) -> None:
    chat = Chat(tmp_path)
    over = {}
    if case == "settings":
        def over_loader():
            raise ValueError(f"enthält {FAKE_KEY}")
        over["settings_loader"], text = over_loader, live_guard.NO_SETTINGS_TEXT
    elif case == "key_differs":
        chat.settings, text = _settings(tmp_path, anthropic_api_key=FAKE_KEY + "x"), live_guard.KEY_SOURCES_DIFFER_TEXT
    elif case == "prices":
        monkeypatch.setattr(live_chat, "LOCAL_PRICES", tmp_path / "fehlt.toml")
        text = live_guard.NO_PRICE_TEXT
    else:
        (spend.ledger_dir() / spend.LEDGER_FILE_NAME).write_text("kein json", encoding="utf-8")
        text = live_guard.LEDGER_UNREADABLE_TEXT
    assert chat.run(**over) == 2
    captured = capsys.readouterr()
    assert captured.err.strip() == text and FAKE_KEY not in captured.err and chat.clients == 0 and chat.prompts == []


@pytest.mark.parametrize("answer", ["live", " LIVE", "LIVE ", "ja", "", EOFError(), KeyboardInterrupt()])
def test_only_the_exact_word_releases(tmp_path: Path, capsys, answer) -> None:
    chat = Chat(tmp_path, answer=answer)
    _refused(chat, capsys, cli.LIVE_NOT_ALLOWED, asked=1)


def test_only_the_line_ending_is_removed_and_the_buffer_is_flushed_before_the_question(tmp_path: Path, flushes) -> None:
    chat = Chat(tmp_path, answer=lambda: flushes.append("frage") or "LIVE\r\n")
    assert chat.run() == 0 and flushes[:2] == ["flush", "frage"]


def test_the_preview_names_everything(tmp_path: Path, capsys) -> None:
    chat = Chat(tmp_path, "/quit")
    assert chat.run() == 0
    out = capsys.readouterr().out
    for part in ("https://api.anthropic.com", "SEC EDGAR", "Marktdaten", "claude-sonnet-5-5", "medium", "Input 1.7",
                 "https://example.test/preise", "2026-01-01", "Obergrenze eines Aufrufs", "1.0 $ je Sitzung",
                 "3.0 $ je Tag (UTC", "Heute bereits gebucht", str(spend.ledger_dir() / spend.LEDGER_FILE_NAME),
                 "Offene Vormerkungen: 0", str(chat.out)):
        assert part in out, part
    assert chat.prompts[0].startswith("Zum Starten exakt 'LIVE'")


def test_a_redactor_that_misses_a_secret_stops_before_logging_and_client(tmp_path: Path, monkeypatch, capsys) -> None:
    class Lazy(live_chat.Redactor):
        def __call__(self, text: str) -> str:
            return text

    monkeypatch.setattr(live_chat, "Redactor", Lazy)
    chat = Chat(tmp_path)
    _refused(chat, capsys, live_guard.REDACTOR_SELFTEST_TEXT, asked=1)


def test_logging_goes_only_redacted_into_run_log(tmp_path: Path, capsys) -> None:
    def leak():
        logging.getLogger("irgendwo").warning("Key %s Mail %s", FAKE_KEY, FAKE_MAIL)
        return "/quit"

    chat = Chat(tmp_path, leak)
    assert chat.run() == 0
    captured = capsys.readouterr()
    assert FAKE_KEY not in captured.err and "Key" not in captured.err
    log = (chat.out / "run.log").read_text(encoding="utf-8")
    assert "Key <redacted> Mail <redacted>" in log
    assert not [h for h in logging.getLogger().handlers if getattr(h, live_guard._HANDLER_MARK, False)]


def test_the_default_client_is_built_after_the_release_with_the_shell_key(tmp_path: Path, monkeypatch) -> None:
    built: list[str] = []
    monkeypatch.setattr(live_chat, "make_sdk_client", lambda key: built.append(key) or "sdk")
    monkeypatch.setattr(live_chat, "AnthropicAdapter", lambda sdk: ScriptedModelClient([]))
    assert Chat(tmp_path, answer="nein").run(client_factory=None) == 2 and built == []
    assert Chat(tmp_path, "/quit").run(client_factory=None) == 0 and built == [FAKE_KEY]


def test_the_real_context_is_built_from_the_settings(tmp_path: Path, monkeypatch) -> None:
    real_cache = scratch.SqliteCache
    monkeypatch.setattr(scratch, "SqliteCache", lambda: real_cache(tmp_path / "cache.sqlite"))
    settings = _settings(tmp_path, edgar_requests_per_second=10, finnhub_requests_per_minute=55)
    ctx = live_chat._real_context(settings, [FAKE_KEY], "en")
    try:
        assert ctx.output_language == "en" and ctx.redact(FAKE_KEY) == "<redacted>"
        assert ctx.edgar._client.headers["User-Agent"] == settings.edgar_user_agent
        assert ctx.demo_session is None and ctx.eval_session is None
        assert ctx.market._primary._api_key == FAKE_FINNHUB and ctx.market._request_log is ctx.request_log
    finally:
        ctx.edgar.close()


# --- Sitzung ------------------------------------------------------------------------------------------------------------


def test_the_buffer_is_flushed_before_every_read(tmp_path: Path, flushes) -> None:
    def line(text):
        return lambda: flushes.append("lies") or text

    assert Chat(tmp_path, line("/x"), line(""), line("/quit"), answer=line("LIVE")).run() == 0
    assert flushes == ["flush", "lies"] * 4


def test_a_too_long_line_starts_no_turn(tmp_path: Path, capsys) -> None:
    chat = Chat(tmp_path, "x" * 4001, "/quit", steps=[say("nie")])
    assert chat.run() == 0 and chat.left == 1 and chat.ctx.user_messages == ()
    assert live_chat.TOO_LONG_TEXT in capsys.readouterr().out
    chat = Chat(tmp_path / "b", "x" * 4000, "/quit", steps=[say("Gut.")])
    chat.out = tmp_path / "out2"
    assert chat.run() == 0 and chat.left == 0


def test_free_text_is_never_a_confirmation(tmp_path: Path, capsys) -> None:
    chat = Chat(tmp_path, ASK, "ja", "passt, bestätigt", "/quit", steps=[*PROPOSAL_STEPS, say("Ich warte."), say("Ich warte.")])
    assert chat.run() == 0 and chat.ctx.user_messages == (ASK, "ja", "passt, bestätigt") and not chat.ctx.peer_sets


@pytest.mark.parametrize("command", ["/confirm", "/reject"])
@pytest.mark.parametrize("failure", [RuntimeError("x"), KeyboardInterrupt()])
def test_only_a_completely_shown_proposal_is_decided(tmp_path: Path, monkeypatch, capsys, command: str, failure) -> None:
    real, calls = cli.render_proposal, []

    def flaky(proposal, ctx):
        calls.append(proposal.id)
        if len(calls) == 1:
            raise failure
        return real(proposal, ctx)

    monkeypatch.setattr(cli, "render_proposal", flaky)
    decided: list[str] = []
    seen = lambda: decided.append("x" if chat.ctx.peer_sets or chat.ctx.open_proposal is None else "-") or command  # noqa: E731
    more = TABLE_STEPS if command == "/confirm" else [say("Verworfen.")]
    chat = Chat(tmp_path, ASK, command, seen, "/quit", steps=[*PROPOSAL_STEPS, *more])
    assert chat.run() == 0
    assert decided == ["-"] and len(calls) == 2  # der erste Befehl zeigt nur neu an
    assert chat.ctx.open_proposal is None and bool(chat.ctx.peer_sets) == (command == "/confirm")


def test_an_unknown_ticker_decides_nothing(tmp_path: Path, capsys) -> None:
    chat = Chat(tmp_path, ASK, "/confirm ZZZZ", "/quit", steps=PROPOSAL_STEPS)
    assert chat.run() == 0 and not chat.ctx.peer_sets and "Unbekannter Ticker" in capsys.readouterr().out


def test_a_decision_needs_the_terminal_again(tmp_path: Path, capsys) -> None:
    state = {"tty": True}

    def pipe():
        state["tty"] = False
        return "/confirm"

    chat = Chat(tmp_path, ASK, pipe, "/quit", steps=[*PROPOSAL_STEPS, *TABLE_STEPS], tty=lambda: state["tty"])
    assert chat.run() == 2 and not chat.ctx.peer_sets and chat.queue == ["/quit"]
    assert live_chat.NOT_A_TERMINAL_TEXT in capsys.readouterr().err


@pytest.mark.parametrize("line, code", [("/quit", 0), ("/exit", 0), (EOFError(), 0), (KeyboardInterrupt(), 130)])
def test_the_ends_by_the_user(tmp_path: Path, capsys, line, code: int) -> None:
    chat = Chat(tmp_path, line, "nie")
    assert chat.run() == code and chat.queue == ["nie"] and chat.trace()[-1].event == "end"


def test_ctrl_c_in_a_turn_keeps_the_session_open(tmp_path: Path, capsys) -> None:
    chat = Chat(tmp_path, ASK, "nochmal", "/quit", steps=[ModelCallError("interrupted"), say("Gut.")])
    assert chat.run() == 0 and chat.left == 0
    assert [e.reason for e in chat.trace() if e.event == "turn_end"] == ["interrupted", None]


@pytest.mark.parametrize("kind", ["unexpected", "bad_request", "unprocessable", "auth", "not_found"])
def test_a_fault_or_closing_ends_the_session_without_another_call(tmp_path: Path, capsys, kind: str) -> None:
    chat = Chat(tmp_path, ASK, "nochmal", steps=[ModelCallError(kind), say("nie")])
    assert chat.run() == 4 and chat.left == 1 and chat.queue == ["nochmal"]


def test_a_temporary_service_error_keeps_the_session_open(tmp_path: Path, capsys) -> None:
    chat = Chat(tmp_path, ASK, "nochmal", "/quit", steps=[ModelCallError("unavailable"), say("Gut.")])
    assert chat.run() == 0 and chat.left == 0


@pytest.mark.parametrize("state", [LoopState.RUNNING, LoopState.CLOSED])
def test_a_hanging_or_closed_loop_ends_the_session(tmp_path: Path, monkeypatch, capsys, state: LoopState) -> None:
    def hang(loop, msg):
        loop.state = state
        return TurnResult("done", state)

    monkeypatch.setattr(AgentLoop, "run_turn", hang)
    chat = Chat(tmp_path, ASK, "nochmal")
    assert chat.run() == 4 and chat.queue == ["nochmal"]


def test_an_exception_from_the_loop_ends_with_8_and_stays_in_run_log(tmp_path: Path, monkeypatch, capsys) -> None:
    def broken(loop, msg):
        raise RuntimeError(f"geheim {FAKE_KEY}")

    flushed: list[int] = []
    real = TraceWriter.flush
    monkeypatch.setattr(TraceWriter, "flush", lambda self: flushed.append(1) or real(self))
    monkeypatch.setattr(AgentLoop, "run_turn", broken)
    chat = Chat(tmp_path, ASK, "nochmal")
    assert chat.run() == 8 and chat.queue == ["nochmal"] and len(flushed) >= 2  # nach dem Zug und beim Schließen
    shown = capsys.readouterr()
    assert "geheim" not in shown.out + shown.err and "Traceback" not in shown.out + shown.err
    log = (chat.out / "run.log").read_text(encoding="utf-8")
    assert "RuntimeError" in log and "geheim <redacted>" in log
    assert chat.trace()[-1].reason == "host_exception"


def test_an_exception_before_the_session_is_a_fixed_text(tmp_path: Path, capsys) -> None:
    def broken(*args):
        raise RuntimeError(f"geheim {FAKE_KEY}")

    chat = Chat(tmp_path)
    assert chat.run(context_factory=broken) == 8
    shown = capsys.readouterr()
    assert "geheim" not in shown.out + shown.err and "Traceback" not in shown.err


def test_a_failing_flush_ends_the_session(tmp_path: Path, monkeypatch, capsys) -> None:
    real = TraceWriter.flush

    def broken(self):
        real(self)
        raise TraceLeakError("x")

    monkeypatch.setattr(TraceWriter, "flush", broken)
    chat = Chat(tmp_path, ASK, "nochmal", steps=[say("Gut."), say("nie")])
    assert chat.run() == 5 and chat.queue == ["nochmal"] and chat.left == 1


def test_dropped_trace_events_give_5(tmp_path: Path, monkeypatch, capsys) -> None:
    real = TraceWriter._write_loop_event

    def drop(self, event):
        if event["event"] == "turn_end":
            raise ValueError("x")
        real(self, event)

    monkeypatch.setattr(TraceWriter, "_write_loop_event", drop)
    assert Chat(tmp_path, ASK, steps=[say("Gut.")]).run() == 5


def test_a_trace_that_reports_dropped_events_gives_5_at_the_end(tmp_path: Path, monkeypatch, capsys) -> None:
    real = live_chat.validate_trace_file

    def dropped(path):
        events = real(path)
        events[-1].dropped_events = 1
        return events

    monkeypatch.setattr(live_chat, "validate_trace_file", dropped)
    assert Chat(tmp_path, "/quit").run() == 5


def test_stop_signals_are_blocked_during_flush_and_close(tmp_path: Path, monkeypatch) -> None:
    seen: list[tuple[str, bool]] = []
    for name in ("flush", "close"):
        real = getattr(TraceWriter, name)

        def spy(self, *args, _name=name, _real=real):
            seen.append((_name, STOP_SIGNALS <= signal.pthread_sigmask(signal.SIG_BLOCK, [])))
            return _real(self, *args)

        monkeypatch.setattr(TraceWriter, name, spy)
    assert Chat(tmp_path, ASK, "/quit", steps=[say("Gut.")]).run() == 0
    assert {n for n, _ in seen} == {"flush", "close"} and all(blocked for _, blocked in seen)
    assert not STOP_SIGNALS & signal.pthread_sigmask(signal.SIG_BLOCK, [])


@pytest.fixture
def sentinel():
    """Fängt ein Signal, das `run_live` nicht selbst behandelt, statt pytest zu beenden."""
    hits: list[int] = []
    old = {s: signal.signal(s, lambda num, frame: hits.append(num)) for s in (signal.SIGTERM, signal.SIGHUP)}
    yield hits
    for s, handler in old.items():
        signal.signal(s, handler)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("where", ["turn", "prompt", "flush"])
def test_sigterm_and_sighup_end_the_session_orderly(tmp_path: Path, monkeypatch, capsys, sentinel, number, where: str) -> None:
    def kill():
        os.kill(os.getpid(), number)
        time.sleep(0.05)

    def step(request):
        if where == "turn":
            kill()
        return say("Gut.")

    lines = [ASK, "nochmal"]
    if where == "prompt":
        lines = [ASK, lambda: kill() or "nie", "nochmal"]
    if where == "flush":
        real, done = TraceWriter.flush, []

        def flush(self):
            if not done:
                done.append(1)
                kill()
            real(self)

        monkeypatch.setattr(TraceWriter, "flush", flush)
    chat = Chat(tmp_path, *lines, steps=[_cancellable(step), say("nie")])
    assert chat.run() == 4 and chat.queue == ["nochmal"] and sentinel == []
    assert chat.trace()[-1].event == "end" and _booked() >= 0


# --- Abschluss ------------------------------------------------------------------------------------------------------------


def test_ctrl_c_during_the_close_never_skips_the_scan(tmp_path: Path, monkeypatch, capsys) -> None:
    real, scanned = live_chat.scan_findings, []

    def interrupted(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.05)
        scanned.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(live_chat, "scan_findings", interrupted)
    assert Chat(tmp_path, "/quit").run() == 0
    assert scanned == [{"fragment_secrets": [FAKE_KEY, FAKE_FINNHUB], "mark": True}]


@pytest.mark.parametrize("target", ["TraceWriter.close", "cost_reconciliation", "teardown_logging"])
def test_an_error_in_the_close_never_skips_the_scan(tmp_path: Path, monkeypatch, capsys, target: str) -> None:
    real, scanned = live_chat.scan_findings, []
    monkeypatch.setattr(live_chat, "scan_findings", lambda *a, **k: scanned.append(1) or real(*a, **k))

    def broken(*args, **kwargs):
        raise KeyboardInterrupt

    if target == "TraceWriter.close":
        monkeypatch.setattr(TraceWriter, "close", broken)
    else:
        monkeypatch.setattr(live_chat, target, broken)
    code = Chat(tmp_path, "/quit").run()
    live_guard.teardown_logging()
    assert scanned == [1] and code == {"TraceWriter.close": 5, "cost_reconciliation": 7, "teardown_logging": 0}[target]


def test_a_scan_that_did_not_run_counts_as_a_finding(tmp_path: Path, monkeypatch, capsys) -> None:
    def broken(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(live_chat, "scan_findings", broken)
    assert Chat(tmp_path, "/quit").run() == 6
    assert live_guard.SCAN_FAILED_TEXT in capsys.readouterr().err


def test_a_secret_in_the_output_gives_6_and_marks_the_file(tmp_path: Path, capsys) -> None:
    def leak():
        (chat.out / "fund.txt").write_text(f"x {FAKE_KEY[-12:]}", encoding="utf-8")
        spend.SpendLedger(spend.ledger_dir() / spend.LEDGER_FILE_NAME).add(0.5)  # zugleich Kostenbefund: 6 vor 7
        return "/quit"

    chat = Chat(tmp_path, leak)
    assert chat.run() == 6
    err = capsys.readouterr().err
    assert "fund.txt.LEAK" in err and FAKE_KEY[-12:] not in err and (chat.out / "fund.txt.LEAK").is_file()


def test_a_book_that_disagrees_with_the_trace_gives_7(tmp_path: Path, capsys) -> None:
    def tamper():
        spend.SpendLedger(spend.ledger_dir() / spend.LEDGER_FILE_NAME).add(0.5)
        return "/quit"

    assert Chat(tmp_path, ASK, tamper, steps=[say("Gut.")]).run() == 7
    assert "Kostenabgleich:" in capsys.readouterr().err


def test_without_a_readable_trace_the_book_is_still_checked(tmp_path: Path, monkeypatch, capsys) -> None:
    def broken(self, *args):
        raise OSError("x")

    def tamper():
        spend.SpendLedger(spend.ledger_dir() / spend.LEDGER_FILE_NAME).add(0.5)
        return "/quit"

    monkeypatch.setattr(live_chat, "validate_trace_file", broken)
    assert Chat(tmp_path, tamper).run() == 7


# --- Review 1b-2 -----------------------------------------------------------------------------------------------------------


@pytest.fixture
def mask_guard():
    """Stellt die Signalmaske des Testprozesses auch nach einem roten Test wieder her."""
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    yield mask
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _interrupting_block(monkeypatch, nth: int) -> None:
    """Das n-te Blockieren setzt die Maske und wirft dann, wie CPython bei einem Signal unmittelbar davor."""
    real, count = signal.pthread_sigmask, []

    def fake(how, mask):
        result = real(how, mask)
        if how == signal.SIG_BLOCK and mask:
            count.append(1)
            if len(count) == nth:
                raise KeyboardInterrupt
        return result

    monkeypatch.setattr(signal, "pthread_sigmask", fake)


def test_ctrl_c_while_blocking_for_the_flush_ends_like_a_failed_flush(tmp_path: Path, monkeypatch, capsys, mask_guard) -> None:
    _interrupting_block(monkeypatch, 1)
    chat = Chat(tmp_path, ASK, "nochmal", steps=[say("Gut."), say("nie")])
    assert chat.run() == 5 and chat.queue == ["nochmal"] and chat.trace()[-1].event == "end"
    assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == mask_guard


def test_a_block_that_raises_leaves_the_mask_as_it_was(monkeypatch, mask_guard) -> None:
    _interrupting_block(monkeypatch, 1)
    with pytest.raises(KeyboardInterrupt), live_chat._blocked():
        pytest.fail("Rumpf ohne Blockade ausgeführt")
    assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == mask_guard


def test_ctrl_c_while_blocking_for_the_close_still_closes(tmp_path: Path, monkeypatch, capsys, mask_guard) -> None:
    _interrupting_block(monkeypatch, 2)
    chat = Chat(tmp_path, ASK, "/quit", steps=[say("Gut.")])
    assert chat.run() == 130 and chat.trace()[-1].event == "end"
    assert "In dieser Sitzung gebucht" in capsys.readouterr().out
    assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == mask_guard


def test_the_english_session_shows_the_table_in_the_english_format(tmp_path: Path, capsys) -> None:
    chat = Chat(tmp_path, ASK, "/confirm", "/quit", steps=[*PROPOSAL_STEPS, TABLE_STEPS[0], say("Done.")],
                settings=_settings(tmp_path, output_language="en"))
    assert chat.run() == 0
    out = capsys.readouterr().out
    compact = next(iter(chat.ctx.tables.values())).compact
    assert render_table(compact, "en") != render_table(compact, "de")
    assert render_table(compact, "en") in out and render_table(compact, "de") not in out
    period = chat.ctx.candidate_sets[next(iter(chat.ctx.candidate_sets))].period_end
    assert f"Periodenende des Ziels: {cli.fmt_date(period, 'en')}" in out


def test_line_separators_inside_a_trace_line_do_not_break_the_trace(tmp_path: Path, capsys) -> None:
    query = "NVDA\N{LINE SEPARATOR}a\N{PARAGRAPH SEPARATOR}b\x85c"
    chat = Chat(tmp_path, ASK, "/quit", steps=[use(("resolve_company", {"query": query})), say("Gut.")])
    assert chat.run() == 0
    raw = next(chat.out.rglob("*.jsonl")).read_text(encoding="utf-8")
    assert "\N{LINE SEPARATOR}" in raw and [e.input["query"] for e in chat.trace() if e.event == "tool"] == [query]
    path = next(chat.out.rglob("*.jsonl"))
    path.write_text(raw.rstrip("\n"), encoding="utf-8")  # ohne Zeilenende am Schluss wie bisher gültig
    assert validate_trace_file(path)[-1].event == "end"


def test_a_second_sigterm_breaks_through_a_swallowed_first(tmp_path: Path, capsys, sentinel) -> None:
    survived: list[int] = []

    def stubborn(request):
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
        except KeyboardInterrupt:
            pass
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
        except KeyboardInterrupt:
            raise ModelCallError("interrupted") from None
        survived.append(1)
        return say("Gut.")

    assert Chat(tmp_path, ASK, steps=[stubborn]).run() == 4 and survived == []


def test_a_failing_run_log_prints_no_traceback(tmp_path: Path, capsys) -> None:
    class Broken(io.StringIO):
        def write(self, text):
            raise OSError("Platte voll")

    def log():
        handler = next(h for h in logging.getLogger().handlers if getattr(h, live_guard._HANDLER_MARK, False))
        handler.stream.close()
        handler.stream = Broken()
        logging.getLogger("x").warning("Meldung")
        return "/quit"

    before = logging.raiseExceptions
    assert Chat(tmp_path, log).run() == 0 and logging.raiseExceptions is before
    err = capsys.readouterr().err
    assert "Traceback" not in err and "Logging error" not in err


def test_undecodable_input_is_refused_and_reading_goes_on(tmp_path: Path, capsys) -> None:
    broken = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "x")
    chat = Chat(tmp_path, broken, "/quit", steps=[say("nie")])
    assert chat.run() == 0 and chat.queue == [] and chat.left == 1
    assert live_chat.UNREADABLE_INPUT_TEXT in capsys.readouterr().out


def test_ctrl_c_at_the_prompt_with_a_lost_terminal_is_still_130(tmp_path: Path, monkeypatch, capsys) -> None:
    real = cli._out

    def lost(text: str = "", end: str = "\n") -> None:
        if not text:
            raise OSError("Terminal weg")
        real(text, end)

    def interrupt():
        monkeypatch.setattr(cli, "_out", lost)
        return KeyboardInterrupt()

    def read():
        raise interrupt()

    assert Chat(tmp_path, read).run() == 130


def test_sigterm_in_the_stream_of_the_real_adapter_books_the_call(tmp_path: Path, capsys, sentinel) -> None:
    usage = SimpleNamespace(input_tokens=1200, output_tokens=1, cache_read_input_tokens=300, cache_creation_input_tokens=50)

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def __iter__(self):
            yield SimpleNamespace(type="message_start", message=SimpleNamespace(usage=usage, model="claude-sonnet-5-5"))
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
            pytest.fail("Signal nicht zugestellt")

    sdk = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kwargs: Stream()))
    chat = Chat(tmp_path, ASK, "nochmal")
    assert chat.run(client_factory=lambda: AnthropicAdapter(sdk)) == 4 and chat.queue == ["nochmal"]
    expected = cost_usd(Usage(1200, 8000, 300, 50), Price(**FILE_PRICE))
    assert expected > 0 and _booked() == pytest.approx(expected)
    assert f"{expected:.4f} $" in capsys.readouterr().out


@pytest.mark.parametrize("finding, code", [("book", 7), ("dropped", 8)])
def test_the_rank_of_cost_exception_and_trace(tmp_path: Path, monkeypatch, capsys, finding: str, code: int) -> None:
    def broken(loop, msg):
        if finding == "book":
            spend.SpendLedger(spend.ledger_dir() / spend.LEDGER_FILE_NAME).add(0.5)
        raise RuntimeError("x")

    real = live_chat.validate_trace_file

    def dropped(path):
        events = real(path)
        events[-1].dropped_events = 1
        return events

    monkeypatch.setattr(AgentLoop, "run_turn", broken)
    monkeypatch.setattr(live_chat, "validate_trace_file", dropped)
    assert Chat(tmp_path, ASK).run() == code


# --- Ausgabe, Aufbau, Einstieg ---------------------------------------------------------------------------------------------


def test_out_replaces_control_and_format_characters(capsys) -> None:
    cli._out("a\x1b[A\x07\u202e\u200b\xad\ud800b \tc\r\nd\re\vf\fg\x85h\N{LINE SEPARATOR}i\N{PARAGRAPH SEPARATOR}j −≥ ü")
    assert capsys.readouterr().out == "a [A     b  c\nd\ne\nf\ng\nh\ni\nj −≥ ü\n"


def test_no_removed_character_ever_joins_two_digits() -> None:
    """Eigenschaft über jedes Zeichen aus Cc, Cf, Cs, Co und U+2028/2029 (auch zusammen mit seinesgleichen)."""
    chars = [chr(i) for i in range(sys.maxunicode + 1) if unicodedata.category(chr(i)) in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp")]
    assert len(chars) > 100_000
    joined = [f"U+{ord(c):04X}" for c in chars if "44" in cli._printable(f"4{c}4") or "44" in cli._printable(f"4{c}{c}4")]
    assert joined == []


def test_err_is_filtered_too(capsys) -> None:
    cli._err("a\x1b\u202eb")
    assert capsys.readouterr().err == "a  b\n"


@pytest.mark.parametrize("text, glued, apart", [
    ("1.\t[[co:NVDA:ev_ebitda]] liegt über dem Median [[stat:ev_ebitda:median]] ([[warn:W1]]).", r"\b1\.\d", r"\b1\. \d+,\d"),
    ("Median: [[stat:ev_ebitda:median]]\N{LINE SEPARATOR}[[co:NVDA:ev_ebitda]] ([[warn:W1]]).", r"‡\d", r"‡\n\d+,\d"),
], ids=["list_number_tab", "two_slots_line_separator"])
def test_two_checked_parts_never_become_one_number_on_the_terminal(tmp_path: Path, capsys, text: str, glued: str,
                                                                   apart: str) -> None:
    steps = [*PROPOSAL_STEPS, TABLE_STEPS[0], lambda r: use(("submit_commentary", {
        "comps_table_id": _find(r"ct_[A-Za-z0-9]+", r), "text": text}))]
    chat = Chat(tmp_path, ASK, "/confirm", "/quit", steps=steps)
    assert chat.run() == 0
    shown = capsys.readouterr().out.split("Kommentar:\n")[1]
    assert re.search(apart, shown) and not re.search(glued, shown), shown


def _calls(name: str) -> list[ast.Call]:
    tree = ast.parse(Path(live_chat.__file__).read_text(encoding="utf-8"))
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and getattr(n.func, "id", getattr(n.func, "attr", None)) == name]


def test_human_input_is_built_in_exactly_one_place() -> None:
    assert len(_calls("HumanInput")) == 1


def test_live_chat_writes_only_through_out_and_err() -> None:
    assert _calls("print") == [] and _calls("write") == [] and all(not c.args for c in _calls("input"))
    tree = ast.parse(Path(live_chat.__file__).read_text(encoding="utf-8"))
    names = [n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and getattr(n.value, "id", None) == "sys"]
    assert "stderr" not in names


def test_the_live_option_reaches_run_live_with_the_folder(tmp_path: Path, monkeypatch) -> None:
    seen: list = []
    monkeypatch.setattr(live_chat, "run_live", lambda runs_dir: seen.append(runs_dir) or 0)
    assert cli.main(["chat", "--live", "--runs-dir", str(tmp_path)]) == 0 and seen == [tmp_path]
    assert cli.main(["chat", "--live"]) == 0 and seen == [tmp_path, None]


@pytest.mark.parametrize("argv", [["chat", "--live", "--scripted"], ["chat", "--liv"], ["chat", "--script"], ["chat", "--live=1"]])
def test_no_abbreviation_and_no_combination(monkeypatch, capsys, argv: list[str]) -> None:
    monkeypatch.setattr(live_chat, "run_live", lambda runs_dir: pytest.fail("Live-Modus gestartet"))
    monkeypatch.setattr(cli, "run_scripted", lambda runs_dir: pytest.fail("Demo gestartet"))
    assert cli.main(argv) == 2


# --- Echtes Pseudo-Terminal ---------------------------------------------------------------------------------------------------


def _pty_child(base: str) -> None:
    """Läuft im Kindprozess am Pseudo-Terminal: echtes `isatty`, `tcflush`, `input` und echte Signale; alles andere Attrappen."""
    tmp = Path(base)
    spend.ledger_dir = lambda: tmp / "ledger"
    live_chat.PROJECT_ROOT = tmp / "project"
    live_chat.GIT_RUNNER = lambda args, cwd, env: (0, "")
    live_chat.LOCAL_PRICES = write_local_prices(tmp / "project")

    def slow(request):
        cli._out("MODELL-RECHNET")
        time.sleep(1.0)
        return _propose(request)

    steps = [*PROPOSAL_STEPS[:2], _cancellable(slow), PROPOSAL_STEPS[3], *TABLE_STEPS]
    contexts = []

    def context(s, secrets, lang):
        contexts.append(standard_world().context(secrets_to_redact=secrets))
        return contexts[-1]

    modes = [termios.tcgetattr(0)[:4]]
    code = live_chat.run_live(tmp / "out", client_factory=lambda: ScriptedModelClient(steps), context_factory=context,
                              env={"ANTHROPIC_API_KEY": FAKE_KEY}, settings_loader=lambda: _settings(tmp))
    try:
        modes.append(termios.tcgetattr(0)[:4])
    except termios.error:  # Terminal weg
        pass
    (tmp / "modes.json").write_text(json.dumps(modes, default=repr), encoding="utf-8")
    (tmp / "messages.json").write_text(json.dumps([list(c.user_messages) for c in contexts]), encoding="utf-8")
    raise SystemExit(code)


class Terminal:
    def __init__(self, tmp_path: Path, controlling: bool = False) -> None:
        (tmp_path / "project").mkdir(exist_ok=True)
        (tmp_path / "project" / "pyproject.toml").write_text("", encoding="utf-8")
        (tmp_path / "ledger").mkdir(mode=0o700)
        spend.create_book(tmp_path / "ledger" / spend.LEDGER_FILE_NAME)
        self.master, slave = pty.openpty()
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PYTHONIOENCODING": "utf-8",
               "PYTHONPATH": f"{REPO / 'src'}{os.pathsep}{REPO}"}
        code = "import sys; from tests.unit.test_live_chat import _pty_child; _pty_child(sys.argv[1])"
        if controlling:  # erst mit steuerndem Terminal gibt es Strg+C als Signal und SIGHUP beim Auflegen
            # SIGINT zurücksetzen: läuft pytest als Hintergrundjob, erbt das Kind `SIG_IGN`, und Strg+C täte nichts
            code = ("import fcntl, signal, termios; signal.signal(signal.SIGINT, signal.default_int_handler); "
                    "fcntl.ioctl(0, termios.TIOCSCTTY, 0); " + code)
        self.process = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], stdin=slave, stdout=slave, stderr=slave,
                                        env=env, cwd=REPO, start_new_session=True)
        os.close(slave)
        self.seen = b""
        self.position = 0

    def wait_for(self, text: str) -> None:
        """Wartet auf `text` hinter der zuletzt gefundenen Stelle."""
        deadline = time.monotonic() + 60
        while (found := self.seen.find(text.encode("utf-8"), self.position)) < 0:
            assert time.monotonic() < deadline and self._read(), (text, self.seen.decode("utf-8", "replace"))
        self.position = found + len(text.encode("utf-8"))

    def _read(self) -> bool:
        if not select.select([self.master], [], [], 0.1)[0]:
            return self.process.poll() is None
        try:
            chunk = os.read(self.master, 4096)
        except OSError:
            return False
        self.seen += chunk
        return bool(chunk)

    def type(self, line: str) -> None:
        os.write(self.master, (line + "\n").encode("utf-8"))

    def paste(self, data: str, pause: float = 0.0) -> None:
        """Wie eingefügt: in Stücken, nie blockierend schreiben und dabei lesen; sonst wartet das Kind auf den Leser und der
        Test auf das Kind."""
        raw = data.encode("utf-8")
        deadline = time.monotonic() + 60
        os.set_blocking(self.master, False)
        try:
            while raw and self.process.poll() is None:
                assert time.monotonic() < deadline, "Einfügen hängt"
                readable, writable, _ = select.select([self.master], [self.master], [], 0.1)
                if readable:
                    self._read()
                if writable:
                    try:
                        raw = raw[os.write(self.master, raw[:256]):]
                    except BlockingIOError:
                        pass
                    time.sleep(pause)
        finally:
            os.set_blocking(self.master, True)

    def ready(self) -> None:
        """Wartet auf den Prompt (das Terminal ist dann schon ohne `ICANON`) und kurz darauf, dass der Prozess auf Eingabe
        wartet."""
        self.wait_for("> ")
        time.sleep(0.3)

    def finish(self) -> int:
        deadline = time.monotonic() + 60
        while self._read() and time.monotonic() < deadline:
            pass
        return self.process.wait(timeout=30)

    def hang_up(self) -> None:
        os.close(self.master)
        self.master = -1

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        if self.master >= 0:
            os.close(self.master)


@pytest.fixture
def terminal(tmp_path: Path):
    term = Terminal(tmp_path)
    yield term
    term.close()


def test_pty_type_ahead_during_a_model_call_decides_nothing(tmp_path: Path, terminal: Terminal) -> None:
    terminal.wait_for("eingeben: ")
    terminal.type("LIVE")
    terminal.wait_for("> ")
    terminal.type(ASK)
    terminal.wait_for("MODELL-RECHNET")
    terminal.type("/confirm")  # vorausgetippt: der Vorschlag ist noch nicht angezeigt
    terminal.wait_for("Entscheide mit")
    terminal.wait_for("> ")
    terminal.type("/quit")
    assert terminal.finish() == 0
    events = validate_trace_file(next((tmp_path / "out").rglob("*.jsonl")))
    assert [e.decision for e in events if e.event == "gate"] == ["proposed"]
    assert TABLE_HEAD.encode() not in terminal.seen


@pytest.mark.parametrize("where", ["prompt", "call"])
def test_pty_sigterm_leaves_a_complete_trace_and_a_free_lock(tmp_path: Path, terminal: Terminal, where: str) -> None:
    terminal.wait_for("eingeben: ")
    terminal.type("LIVE")
    terminal.wait_for("> ")
    if where == "call":
        terminal.type(ASK)
        terminal.wait_for("MODELL-RECHNET")
    terminal.process.send_signal(signal.SIGTERM)
    assert terminal.finish() == 4
    events = validate_trace_file(next((tmp_path / "out").rglob("*.jsonl")))
    assert events[-1].event == "end" and b"Traceback" not in terminal.seen
    with spend.LiveLock(tmp_path / "ledger"):
        pass


@pytest.fixture
def controlled(tmp_path: Path):
    term = Terminal(tmp_path, controlling=True)
    yield term
    term.close()


def _mode_is_restored(tmp_path: Path) -> bool:
    before, after = json.loads((tmp_path / "modes.json").read_text(encoding="utf-8"))
    after[3] &= ~termios.PENDIN  # Zustandsbit des Kernels beim Zurückschalten auf ICANON, keine Einstellung
    return before == after


def test_pty_hang_up_with_half_a_line_ends_the_session(tmp_path: Path, controlled: Terminal) -> None:
    _released(controlled)
    os.write(controlled.master, b"Mach Co")
    time.sleep(0.3)
    controlled.hang_up()
    controlled.process.wait(timeout=10)  # der Exit-Code hängt daran, ob Python stdout noch leeren kann
    events = validate_trace_file(next((tmp_path / "out").rglob("*.jsonl")))
    assert events[-1].event == "end"
    with spend.LiveLock(tmp_path / "ledger"):
        pass


@pytest.mark.parametrize("key, code", [(b"\x03", 130), (b"\x04", 0)], ids=["ctrl-c", "ctrl-d"])
def test_pty_control_keys_at_the_prompt_restore_the_terminal(tmp_path: Path, controlled: Terminal, key: bytes,
                                                            code: int) -> None:
    _released(controlled)
    os.write(controlled.master, key)
    assert controlled.finish() == code
    assert _mode_is_restored(tmp_path)


def test_pty_ctrl_c_at_the_release_question_is_no_release(tmp_path: Path, controlled: Terminal) -> None:
    controlled.wait_for("eingeben: ")
    time.sleep(0.3)
    os.write(controlled.master, b"\x03")
    assert controlled.finish() == 2
    assert not (tmp_path / "out" / "run.log").exists() and (tmp_path / "messages.json").read_text() == "[]"
    assert _mode_is_restored(tmp_path)


def test_a_failing_restore_of_a_lost_terminal_hides_nothing(monkeypatch) -> None:
    calls: list = []

    def set_mode(stream, when, mode) -> None:
        calls.append(mode)
        if len(calls) > 1:
            raise termios.error(5, "Terminal weg")

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(live_chat, "tcgetattr", lambda stream: [0, 0, 0, 0])
    monkeypatch.setattr(live_chat, "tcsetattr", set_mode)
    with pytest.raises(KeyboardInterrupt):
        with live_chat._noncanonical():
            raise KeyboardInterrupt
    assert len(calls) == 2


def _sent(tmp_path: Path) -> tuple[list[str], int]:
    """Was beim Modell ankam: die Nutzereingaben der Sitzung und die Zahl der Modellaufrufe."""
    events = validate_trace_file(next((tmp_path / "out").rglob("*.jsonl")))
    (messages,) = json.loads((tmp_path / "messages.json").read_text(encoding="utf-8"))
    return messages, len([e for e in events if e.event == "model_call"])


def _released(terminal: Terminal) -> None:
    terminal.wait_for("eingeben: ")
    time.sleep(0.3)
    terminal.type("LIVE")
    terminal.ready()


def test_pty_a_long_line_with_umlauts_arrives_complete(tmp_path: Path, terminal: Terminal) -> None:
    line = f"Anfang: {ASK}. " + "Überprüfe die Maße. " * 150 + "Ende"
    assert 3000 < len(line) <= live_chat.MAX_INPUT_CHARS
    _released(terminal)
    terminal.paste(line + "\n")
    terminal.wait_for("Entscheide mit")
    terminal.ready()
    terminal.type("/quit")
    assert terminal.finish() == 0
    assert _sent(tmp_path)[0] == [line]


def test_pty_a_line_over_the_limit_is_refused_as_a_whole(tmp_path: Path, terminal: Terminal) -> None:
    _released(terminal)
    terminal.paste("Ü" * 4500 + "\n")
    terminal.wait_for(live_chat.TOO_LONG_TEXT)
    terminal.ready()
    terminal.type("/quit")
    assert terminal.finish() == 0
    assert _sent(tmp_path) == ([], 0)


@pytest.mark.parametrize("pasted, pause", [
    ("kurz\n" + "lang " * 600 + "\n", 0.0),
    ("erste\nzweite ohne Enter", 0.0),
    ("erste\n" + "tröpfelt " * 600 + "\n", 0.05),
    ("/confirm\nnoch etwas\n", 0.0),
], ids=["second-long", "no-final-newline", "trickling", "command"])
def test_pty_a_multiline_paste_sends_nothing(tmp_path: Path, terminal: Terminal, pasted: str, pause: float) -> None:
    _released(terminal)
    terminal.paste(pasted, pause)
    terminal.wait_for(live_chat.MULTILINE_TEXT)
    terminal.ready()
    terminal.type(ASK)
    terminal.wait_for("Entscheide mit")
    terminal.ready()
    terminal.type("/quit")
    assert terminal.finish() == 0
    assert _sent(tmp_path)[0] == [ASK]


@pytest.mark.parametrize("pasted", ["LIVE\nweiter\n", "LIVE\nweiter"])
def test_pty_a_multiline_release_is_no_release(tmp_path: Path, terminal: Terminal, pasted: str) -> None:
    terminal.wait_for("eingeben: ")
    time.sleep(0.3)
    terminal.paste(pasted)
    assert terminal.finish() == 2
    assert live_chat.MULTILINE_TEXT.encode() in terminal.seen
    assert not (tmp_path / "out" / "run.log").exists() and (tmp_path / "messages.json").read_text() == "[]"


def test_pty_input_is_shown_exactly_once(terminal: Terminal) -> None:
    _released(terminal)
    terminal.type("/quit")  # ohne abgeschaltetes Echo zeigte erst das Terminal und dann editline die Zeile
    assert terminal.finish() == 0
    assert terminal.seen.split("beendet.".encode())[1].count(b"/quit") == 1


def test_the_buffer_is_flushed_until_quiet(monkeypatch, flushes) -> None:
    pending = iter([True, True, False])
    monkeypatch.setattr(live_chat, "_input_pending", lambda: next(pending))
    live_chat._flush_input()
    assert flushes == ["flush"] * 3


def test_an_endless_stream_fails_closed(monkeypatch, flushes) -> None:
    end = time.monotonic() + 2

    def pending() -> bool:
        assert time.monotonic() < end, "das Leeren hat keine Obergrenze"
        return True

    monkeypatch.setattr(live_chat, "_input_pending", pending)
    monkeypatch.setattr(live_chat, "FLUSH_LIMIT_SECONDS", 0.05)
    with pytest.raises(OSError):
        live_chat._flush_input()
