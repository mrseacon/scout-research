"""Live-Gespräch der CLI (Schritt 9b-1b, TA-1b-2; Plan 12.10, 14.1): echtes Modell und echte Daten, nur am Terminal.

Reihenfolge vor dem ersten Aufruf: Terminal und UTF-8 (L-31, L-45), Umgebung (`environment_refusal`), Prozesssperre (L-24),
Ausgabeordner, Settings, Preise und Kostenbuch, Vorschau mit getippter Freigabe, Selbstprobe des Redactors. Jede Verfehlung:
fester Text ohne Wert, Exit 2, kein Client, kein `anthropic`-Import. Nach der Freigabe führt jedes Ende durch denselben
Abschluss (L-64): Trace schließen, Kostenabgleich, Logging und umask zurück, Scan, Sperre lösen.

Gelesen wird hier nur vom Terminal (eigene Funktion, kein Schalter in `cli._read_line`); gezeigt wird nur über `cli._out` und
`cli._err` mit der Darstellung der Demo, ohne ihren Demo-Hinweis.

Exit-Codes: 0 Ende durch Nutzer oder EOF, 2 Bedienfehler/Vorbedingung, 4 Sitzung abgebrochen (Schließgrund, Fault, Signal),
5 Trace unvollständig, 6 Secret gefunden oder Scan nicht gelaufen, 7 Kostenabgleich, 8 Ausnahme, 130 Strg+C an der Eingabe.
Rang: 6, 7, 8, 5, 4, (2,) 130, 0. Nie ein Traceback, nie `str(exc)`.
"""

from __future__ import annotations

import codecs
import logging
import os
import readline  # noqa: F401 — Zeileneditor für `input()` ohne `ICANON`; ohne ihn wären Rücktaste und Pfeile bloße Zeichen
import select
import signal
import sys
import termios
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from termios import ECHO, ICANON, TCSANOW, tcgetattr, tcsetattr
from termios import error as TermiosError
from typing import Any

from scout_research import cli
from scout_research.agent.budgets import LoopConfig, upper_call_usd
from scout_research.agent.loop import AgentLoop, LoopState, TurnResult
from scout_research.agent.model_client import API_BASE_URL, AnthropicAdapter, ModelClient, make_sdk_client
from scout_research.agent.prompt_loader import load_system_prompt
from scout_research.agent.spend import SpendBudget
from scout_research.agent.trace import TraceWriter, current_git_commit, validate_trace_file
from scout_research.config import PROJECT_ROOT, get_settings, secret_value
from scout_research.cost_check import book_numbers, book_only_reconciliation, cost_reconciliation
from scout_research.data.edgar_client import EdgarClient
from scout_research.data.http_util import RequestLog
from scout_research.data.rate_limiter import RateLimiter
from scout_research.live_guard import (FAULT_REASONS, KEY_ENV, KEY_SOURCES_DIFFER_TEXT, LEDGER_UNREADABLE_TEXT, LINK_TEXT,
                                       NO_PRICE_TEXT, NO_SETTINGS_TEXT, REDACTOR_SELFTEST_TEXT, SCAN_FAILED_TEXT, SECRET_FOUND_TEXT,
                                       UNCHECKABLE_TEXT, GitRunner, acquire_live_lock, environment_refusal, key_sources_differ,
                                       live_config, log_abort, output_dir_refusal, redactor_selftest, scan_findings, secrets_of,
                                       setup_logging, teardown_logging, typed_confirmation)
from scout_research.prices import LOCAL_PRICES, PREVIEW_INPUT_TOKENS, PricesError, load_prices, price_values
from scout_research.scratch import _market_provider
from scout_research.tools.sanitize import Redactor
from scout_research.tools.session import ConfirmationError, HumanInput, ToolContext

EXIT_OK, EXIT_USAGE, EXIT_ABORTED, EXIT_TRACE, EXIT_SECRET, EXIT_COST, EXIT_EXCEPTION = 0, 2, 4, 5, 6, 7, 8
EXIT_RANK = (EXIT_SECRET, EXIT_COST, EXIT_EXCEPTION, EXIT_TRACE, EXIT_ABORTED, EXIT_USAGE, cli.EXIT_INTERRUPT, EXIT_OK)
MAX_INPUT_CHARS = 4000
"""L-25: Ein längerer (eingefügter) Text würde einmal voll bezahlt."""
RELEASE_WORD = "LIVE"
QUIET_SECONDS = 0.3
"""So lange muss nach dem Leeren oder nach einer Zeile Ruhe sein."""
FLUSH_LIMIT_SECONDS = 5.0
"""Obergrenze für das Leeren: ein endloser Strom hängt nicht ewig, sondern beendet die Sitzung."""
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
GIT_RUNNER: GitRunner | None = None
"""Ersatz für den git-Aufruf des Arbeitsstands (nur Tests)."""

NOT_A_TERMINAL_TEXT = "Live-Modus: Eingabe und Ausgabe müssen ein Terminal sein."
ENCODING_TEXT = "Live-Modus: Die Ausgabe des Terminals ist nicht UTF-8 (Locale prüfen)."
BANNER = "Scout Research, Live-Gespräch. Befehle: /confirm [TICKER ...], /reject, /export, /quit. Strg+D beendet."
TOO_LONG_TEXT = "Die Eingabe ist zu lang; sie wurde nicht gesendet."
MULTILINE_TEXT = "Die Eingabe hat mehrere Zeilen; sie wurde nicht gesendet. Bitte als eine Zeile einfügen."
UNREADABLE_INPUT_TEXT = "Die Eingabe ist nicht lesbar (kein UTF-8); sie wurde nicht gesendet."
NOT_DECIDED_TEXT = "Noch nichts entschieden: bitte den Vorschlag prüfen und den Befehl erneut eingeben."
NOT_SHOWN_TEXT = "Hinweis: Der Vorschlag konnte nicht vollständig angezeigt werden."
TURN_CANCELLED_TEXT = "Zug abgebrochen (Strg+C)."
SHOW_CANCELLED_TEXT = "Anzeige abgebrochen (Strg+C)."
CLOSED_TEXT = "Die Sitzung ist geschlossen; sie nimmt keine Eingabe mehr an."
FAULT_TEXT = "Die Sitzung endet wegen eines Fehlers; es folgt kein weiterer Aufruf."
EXCEPTION_TEXT = "Interner Fehler; die Sitzung ist beendet. Details geschwärzt in run.log, falls vorhanden."
SIGNAL_TEXT = "Die Sitzung wurde durch ein Signal beendet."
FLUSH_TEXT = "Der Trace konnte nicht vollständig geschrieben werden; die Sitzung endet."
INCOMPLETE_TEXT = "Der Trace ist unvollständig."
COST_TEXT = "Kostenbuch und Trace weichen ab."

ContextFactory = Callable[[Any, list[str], str], ToolContext]


def _is_terminal() -> bool:
    return all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout))


def _is_utf8(stream: Any) -> bool:
    try:
        return codecs.lookup(stream.encoding).name == "utf-8"
    except (AttributeError, TypeError, LookupError):
        return False


class _MultilineInput(Exception):
    """Hinter der gelesenen Zeile lag noch Eingabe: Die Zeile wäre nur der Anfang des Eingefügten."""


@contextmanager
def _noncanonical() -> Iterator[None]:
    """Terminal ohne `ICANON` (ein Rest ohne Enter ist per `select` sichtbar, keine Grenze je Zeile) und ohne Echo (sonst doppelt)."""
    if not sys.stdin.isatty():  # nur ersetztes stdin in Tests; der Live-Modus verlangt ein Terminal
        yield
        return
    mode = tcgetattr(sys.stdin)
    raw = [*mode]
    raw[3] &= ~(ICANON | ECHO)
    try:
        tcsetattr(sys.stdin, TCSANOW, raw)  # TCSANOW: TCSAFLUSH verwürfe, was geprüft werden soll
        yield
    finally:
        try:
            tcsetattr(sys.stdin, TCSANOW, mode)
        except TermiosError:  # Terminal weg: die laufende Ausnahme (Strg+C aus SIGHUP) bleibt sichtbar
            pass


def _terminal_line(prompt: str) -> str:
    """Die Lesefunktion des Live-Modus: eine Zeile vom Terminal; `EOFError` bei Strg+D."""
    with _noncanonical():
        cli._out(prompt, end="")
        sys.stdout.flush()
        # Erst beim ersten Byte liest editline: ein Signal während seiner Einrichtung bliebe bis zur nächsten Taste liegen
        select.select([sys.stdin], [], [])
        line = input()
    if _input_pending():
        _flush_input()
        raise _MultilineInput
    return line


def _input_pending() -> bool:
    """Kommt innerhalb von `QUIET_SECONDS` noch Eingabe?"""
    if not sys.stdin.isatty():
        return False
    with _noncanonical():
        return bool(select.select([sys.stdin], [], [], QUIET_SECONDS)[0])


def _flush_input() -> None:
    """L-32: Vorausgetipptes und Eingefügtes entscheidet nichts und startet keinen bezahlten Zug. Geleert wird, bis Ruhe ist.
    Scheitert das Leeren oder endet der Strom nicht, steigt der Fehler auf (fail closed)."""
    deadline = time.monotonic() + FLUSH_LIMIT_SECONDS
    while True:
        termios.tcflush(sys.stdin, termios.TCIFLUSH)
        if not _input_pending():
            return
        if time.monotonic() > deadline:
            raise OSError("Die Eingabe kommt nicht zur Ruhe.")


def _real_context(settings: Any, secrets: list[str], language: str) -> ToolContext:
    """EDGAR und Marktdaten aus den Settings, gebaut wie in `scratch.py`, mit Request-Log für den Trace."""
    request_log = RequestLog()
    edgar = EdgarClient(user_agent=settings.edgar_user_agent,
                        rate_limiter=RateLimiter(max_requests=settings.edgar_requests_per_second), request_log=request_log)
    market, _cache = _market_provider(settings, request_log)  # shortcut: der Cache schließt mit dem Prozess; eine Sitzung je Start
    return ToolContext(edgar, market, output_language=language, secrets_to_redact=secrets, request_log=request_log)


@contextmanager
def _blocked() -> Iterator[None]:
    """SIGINT, SIGTERM und SIGHUP aufgeschoben (L-52); zugestellt werden sie beim Verlassen."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, [])  # erst lesen: das Blockieren kann nach dem Setzen der Maske werfen
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _quietly(show: Callable[[str], None], text: str) -> None:
    """Ausgabe im Abschluss: Ein verlorenes Terminal darf ihn nicht abbrechen."""
    try:
        show(text)
    except (OSError, ValueError):
        pass


def run_live(runs_dir: Path | None, *, client_factory: Callable[[], ModelClient] | None = None,
             context_factory: ContextFactory | None = None, env: Mapping[str, str] | None = None,
             isatty: Callable[[], bool] | None = None, input_fn: Callable[[str], str] | None = None,
             settings_loader: Callable[[], Any] | None = None) -> int:
    """Eine Live-Sitzung. Die Parameter außer `runs_dir` ersetzen in Tests Modell, Daten, Umgebung und Terminal."""
    env = os.environ if env is None else env
    isatty = isatty or _is_terminal
    try:
        if not isatty():
            cli._err(NOT_A_TERMINAL_TEXT)
            return EXIT_USAGE
        if not _is_utf8(sys.stdout):
            cli._err(ENCODING_TEXT)
            return EXIT_USAGE
        refusal = environment_refusal(env, PROJECT_ROOT, GIT_RUNNER)  # vor Sperre, Settings und Client
        if refusal is not None:
            cli._err(refusal)
            return EXIT_USAGE
        lock, busy = acquire_live_lock()
        if lock is None:
            cli._err(busy)
            return EXIT_USAGE
        try:
            session = _prepare(runs_dir, env, input_fn or _terminal_line, settings_loader or get_settings,
                               client_factory, context_factory or _real_context)
            if session is None:
                return EXIT_USAGE
            session.isatty = isatty
            return session.run()
        finally:
            lock.__exit__(None, None, None)
    except KeyboardInterrupt:
        return cli.EXIT_INTERRUPT
    except Exception:  # noqa: BLE001 — nie ein Traceback, nie `str(exc)`
        _quietly(cli._err, EXCEPTION_TEXT)
        return EXIT_EXCEPTION


def _prepare(runs_dir: Path | None, env: Mapping[str, str], input_fn: Callable[[str], str], settings_loader: Callable[[], Any],
             client_factory: Callable[[], ModelClient] | None, context_factory: ContextFactory) -> _Session | None:
    """Ausgabeordner, Settings, Preise, Kostenbuch, Vorschau, Freigabe und Redactor-Probe. `None`: abgewiesen, Text ist gezeigt."""
    out = runs_dir or PROJECT_ROOT / "runs" / "chat" / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out = Path(os.path.abspath(out))  # `..` lexikalisch auflösen, sonst umginge es den Repo-Schutz
    refusal = output_dir_refusal(out, PROJECT_ROOT, GIT_RUNNER)
    if refusal is not None:
        cli._err(refusal.replace("--out", "--runs-dir"))  # derselbe Text wie im Runner, mit dem Optionsnamen der CLI
        return None
    try:
        settings = settings_loader()
    except Exception:  # noqa: BLE001 — Validierungsfehler können Werte enthalten
        cli._err(NO_SETTINGS_TEXT)
        return None
    api_key = env[KEY_ENV]  # nur aus der Shell-Umgebung
    if key_sources_differ(settings, api_key):
        cli._err(KEY_SOURCES_DIFFER_TEXT)
        return None
    try:
        prices = load_prices(LOCAL_PRICES, settings.anthropic_model)
    except PricesError:
        cli._err(NO_PRICE_TEXT)
        return None
    config = live_config(settings, prices)
    budget = cli.make_budget(scripted=False, settings=settings)
    spent = budget.day_total()
    if spent is None:
        cli._err(LEDGER_UNREADABLE_TEXT)
        return None
    _preview(config, prices, budget, spent, out)
    _flush_input()
    try:
        released = typed_confirmation(input_fn, f"Zum Starten exakt '{RELEASE_WORD}' eingeben: ", RELEASE_WORD)
    except _MultilineInput:
        cli._err(MULTILINE_TEXT)
        return None
    if not released:
        cli._err(cli.LIVE_NOT_ALLOWED)
        return None
    secrets = list(dict.fromkeys([*secrets_of(settings), api_key]))
    if not redactor_selftest(secrets, Redactor):  # vor Logging und Client
        cli._err(REDACTOR_SELFTEST_TEXT)
        return None
    keys = [k for k in (api_key, secret_value(settings.finnhub_api_key)) if k]  # Teilstücke sucht der Scan nur für Keys
    return _Session(out, env, settings, config, budget, secrets, keys, input_fn,
                    client_factory or (lambda: AnthropicAdapter(make_sdk_client(api_key))), context_factory)


def _preview(config: LoopConfig, prices: dict, budget: SpendBudget, spent: float, out: Path) -> None:
    opened = budget.open_in_book()
    cli._out(f"Live-Gespräch: echtes Modell, es entstehen Kosten.\n"
             f"Ziel des Aufrufs: {API_BASE_URL}\n"
             f"Datenquellen: SEC EDGAR, Marktdaten über Finnhub (ohne Finnhub-Key keine Kurse)\n"
             f"Modell: {config.model}, Effort: {config.effort}\n"
             f"Preise (config/prices.local.toml; $ je Million Token): {price_values(prices)}\n"
             f"Preise: Quelle {prices['source']}, geprüft {prices['checked']}\n"
             f"Obergrenze eines Aufrufs bei {config.max_tokens} Output-Token und {PREVIEW_INPUT_TOKENS} Input-Token: "
             f"{upper_call_usd(config.price, PREVIEW_INPUT_TOKENS, config.max_tokens):.4f} $\n"
             f"Deckel: {budget.run_limit_usd} $ je Sitzung, {budget.day_limit_usd} $ je Tag (UTC-Tag)\n"
             f"Heute bereits gebucht oder vorgemerkt (UTC-Tag): {spent} $\n"
             f"Kostenbuch: {budget.ledger.path}\n"
             f"Offene Vormerkungen: {'nicht lesbar' if opened is None else opened}\n"
             f"Ausgabeordner: {out}")


class _Session:
    """Die freigegebene Sitzung: Aufbau, Eingabeschleife und der eine Abschlusspfad."""

    def __init__(self, out: Path, env: Mapping[str, str], settings: Any, config: LoopConfig, budget: SpendBudget,
                 secrets: list[str], keys: list[str], input_fn: Callable[[str], str],
                 client_factory: Callable[[], ModelClient], context_factory: ContextFactory) -> None:
        self.out, self.env, self.settings, self.config, self.budget = out, env, settings, config, budget
        self.secrets, self.keys, self.input_fn = secrets, keys, input_fn
        self.client_factory, self.context_factory = client_factory, context_factory
        self.isatty: Callable[[], bool] = _is_terminal
        self.signalled = False
        self.shown_id: str | None = None
        """L-33: ID des zuletzt vollständig angezeigten Vorschlags; nur dieser wird entschieden."""
        self.pending: BaseException | None = None
        self.handlers: list[Any] = []
        self.loop: AgentLoop | None = None
        self.writer: TraceWriter | None = None

    def _on_signal(self, signum: int, frame: Any) -> None:
        """L-72: Kennzeichen setzen und abbrechen, jedes Mal; den Abschluss schützt die Signalmaske."""
        self.signalled = True
        raise KeyboardInterrupt

    def run(self) -> int:
        codes: set[int] = set()
        before = (len(self.budget.bookings), len(self.budget.tokens), self.budget.book_state())
        old_umask: int | None = None
        old_handlers: dict[int, Any] = {}
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        raise_log_errors = logging.raiseExceptions
        try:
            try:
                for number in (signal.SIGTERM, signal.SIGHUP):
                    old_handlers[number] = signal.signal(number, self._on_signal)
                logging.raiseExceptions = False  # sonst schriebe ein Fehler im run.log einen Traceback auf stderr
                old_umask = os.umask(0o077)
                self.out.mkdir(parents=True, exist_ok=True)
                self.out.chmod(0o700)
                self.handlers = setup_logging(Redactor(self.secrets), log_path=self.out / "run.log", env=self.env, stderr=False)
                prompt = load_system_prompt(self.settings.output_language)
                ctx = self.context_factory(self.settings, self.secrets, self.settings.output_language)
                self.loop = AgentLoop(ctx, self.client_factory(), prompt.text, self.config, budget=self.budget)
                self.writer = TraceWriter(self.loop, prompt, base_dir=self.out, git_commit=current_git_commit(PROJECT_ROOT))
                codes.add(self._talk())
            except KeyboardInterrupt:
                codes.add(cli.EXIT_INTERRUPT)
            except BaseException as exc:  # noqa: BLE001 — der Abschluss läuft, die Ausnahme steht nur im run.log
                self.pending = exc
        finally:
            while True:
                try:
                    signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)  # nichts unterbricht den Abschluss
                    break
                except KeyboardInterrupt:  # unmittelbar davor gedrückt: der Abschluss läuft trotzdem
                    codes.add(cli.EXIT_INTERRUPT)
            try:
                code = self._close(codes, before, old_umask)
            finally:
                logging.raiseExceptions = raise_log_errors
                for number in STOP_SIGNALS:  # Ignorieren verwirft ein aufgeschobenes Signal, erst danach die alten Handler
                    handler = signal.signal(number, signal.SIG_IGN)
                    old_handlers.setdefault(number, handler)
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                for number, handler in old_handlers.items():
                    signal.signal(number, signal.SIG_DFL if handler is None else handler)
        return code

    # --- Gespräch ----------------------------------------------------------------------------------------------------

    def _talk(self) -> int:
        loop = self.loop
        cli._out(BANNER)
        while not self.signalled:
            try:
                _flush_input()
                line = self.input_fn("> ")
            except EOFError:  # keine Entscheidung (L-36)
                cli._out()
                return EXIT_OK
            except _MultilineInput:
                cli._out(MULTILINE_TEXT)
                continue
            except UnicodeDecodeError:
                cli._out(UNREADABLE_INPUT_TEXT)
                continue
            except KeyboardInterrupt:
                _quietly(cli._out, "")
                return cli.EXIT_INTERRUPT
            if len(line) > MAX_INPUT_CHARS:
                cli._out(TOO_LONG_TEXT)
                continue
            text = line.strip()
            if not text:
                continue
            words = text.split()
            if words[0] in ("/quit", "/exit"):
                return EXIT_OK
            if words[0] in ("/confirm", "/reject"):
                if not self.isatty():  # L-31: vor jeder Entscheidung erneut
                    cli._err(NOT_A_TERMINAL_TEXT)
                    return EXIT_USAGE
                end = self._decide(words[0], words[1:])
            elif words[0] == "/export":
                try:
                    cli._export(loop.ctx)
                except KeyboardInterrupt:
                    cli._out(SHOW_CANCELLED_TEXT)
                continue
            elif text.startswith("/"):
                cli._out("Unbekannter Befehl.")
                continue
            else:
                end = self._play(lambda: loop.run_turn(HumanInput(text)))
            if end is not None:
                return end
        return EXIT_ABORTED

    def _decide(self, command: str, words: list[str]) -> int | None:
        loop = self.loop
        proposal = loop.ctx.open_proposal
        if proposal is None:
            cli._out("Es liegt kein Vorschlag zur Entscheidung vor.")
            return None
        if proposal.id != self.shown_id:  # nie angezeigt oder Anzeige abgebrochen: zeigen, nichts entscheiden
            try:
                self._present()
                cli._out(NOT_DECIDED_TEXT)
            except KeyboardInterrupt:
                cli._out(SHOW_CANCELLED_TEXT)
            return None
        if command == "/reject":
            return self._play(lambda: loop.reject(proposal.id))
        keep = cli._keep_ciks(proposal, words)
        if keep is None:
            return None
        return self._play(lambda: loop.confirm(proposal.id, keep))

    def _present(self) -> None:
        proposal = self.loop.ctx.open_proposal
        try:
            cli._out(cli.render_proposal(proposal, self.loop.ctx))
        except Exception:  # noqa: BLE001
            cli._out(NOT_SHOWN_TEXT)
            return
        self.shown_id = proposal.id  # erst nach fehlerfreier Anzeige

    def _play(self, call: Callable[[], TurnResult]) -> int | None:
        """Ein Host-Aufruf, Anzeige und `flush`. `None`: die Sitzung läuft weiter, sonst der Exit-Code des Endes."""
        loop = self.loop
        tables_before = set(loop.ctx.tables)
        result: TurnResult | None = None
        try:
            result = call()
        except KeyboardInterrupt:
            cli._out(TURN_CANCELLED_TEXT)
        except ConfirmationError:
            cli._out("Die Entscheidung wurde abgelehnt; es hat sich nichts geändert.")
        except Exception as exc:  # noqa: BLE001
            self.pending = exc
        try:
            try:
                cli._show(loop, result, tables_before, notice=None, proposal_too=False)
                if loop.state is LoopState.AWAITING_PEER_CONFIRMATION and loop.ctx.open_proposal is not None:
                    self._present()
            except KeyboardInterrupt:
                cli._out(SHOW_CANCELLED_TEXT)
        finally:
            written = self._flush()  # L-51: nach jedem Zug, auch nach einer Ausnahme
        if self.pending is not None:
            return EXIT_EXCEPTION
        if not written:
            cli._out(FLUSH_TEXT)
            return EXIT_TRACE
        if (result is not None and result.reason in FAULT_REASONS) or loop.state is LoopState.RUNNING:
            cli._out(FAULT_TEXT)
            return EXIT_ABORTED
        if loop.state is LoopState.CLOSED:
            cli._out(CLOSED_TEXT)
            return EXIT_ABORTED
        return None

    def _flush(self) -> bool:
        written = False  # erst nach dem Schreiben wahr: ein Abbruch davor beendet die Sitzung wie ein gescheiterter `flush`
        try:
            with _blocked():
                try:
                    self.writer.flush()
                    written = True
                except Exception as exc:  # noqa: BLE001
                    log_abort(exc, self.handlers)
        except KeyboardInterrupt:  # während des Schreibens gedrückt: erst jetzt zugestellt
            cli._out(SHOW_CANCELLED_TEXT)
        return written

    # --- Abschluss -----------------------------------------------------------------------------------------------------

    def _close(self, codes: set[int], before: tuple[int, int, Any], old_umask: int | None) -> int:
        """Der eine Abschlusspfad (L-64). Jeder Schritt für sich abgesichert: Keiner überspringt den Scan."""
        events: list[Any] | None = None
        trace = self.writer.path if self.writer is not None else None
        if self.writer is not None:
            try:
                self.writer.close(self.pending)
            except BaseException as exc:  # noqa: BLE001
                codes.add(EXIT_TRACE)
                log_abort(exc, self.handlers)
            try:
                events = validate_trace_file(trace)
                if events[-1].dropped_events:
                    codes.add(EXIT_TRACE)
            except BaseException:  # noqa: BLE001 — nicht lesbar oder ohne `end`
                codes.add(EXIT_TRACE)
        try:
            cost = self._reconcile(events, before)
        except BaseException:  # noqa: BLE001 — ein Abgleich, der nicht lief, ist ein Befund
            cost = "Kostenabgleich: nicht durchführbar"
        if self.pending is not None:
            log_abort(self.pending, self.handlers)
            codes.add(EXIT_EXCEPTION)
        if self.signalled:
            codes.add(EXIT_ABORTED)
        try:
            if self.loop is not None:
                self.loop.ctx.edgar.close()
        except BaseException:  # noqa: BLE001, S110
            pass
        try:
            teardown_logging()
        except BaseException:  # noqa: BLE001, S110
            pass
        if old_umask is not None:
            os.umask(old_umask)
        try:
            findings = scan_findings([self.out], self.secrets, fragment_secrets=self.keys, mark=True)
        except BaseException:  # noqa: BLE001 — ein Scan, der nicht lief, gilt als Fund
            findings = []
            codes.add(EXIT_SECRET)
            _quietly(cli._err, SCAN_FAILED_TEXT)
        for kind, text in (("secret", SECRET_FOUND_TEXT), ("unreadable", UNCHECKABLE_TEXT), ("link", LINK_TEXT)):
            names = [str(f.path.relative_to(self.out)) for f in findings if f.kind == kind]
            if names:
                codes.add(EXIT_SECRET)
                _quietly(cli._err, text.format(files=", ".join(names)))
        if self.signalled:
            _quietly(cli._out, SIGNAL_TEXT)
        if EXIT_EXCEPTION in codes:
            _quietly(cli._err, EXCEPTION_TEXT)
        if EXIT_TRACE in codes:
            _quietly(cli._err, INCOMPLETE_TEXT)
        if cost is not None:  # der Grund nennt nur Zahlen und Tage, nie Text aus der Sitzung
            codes.add(EXIT_COST)
            _quietly(cli._err, f"{COST_TEXT} {cost}")
        if trace is not None:
            found = next((f.path for f in findings if f.path.name.startswith(trace.name)), trace)  # ggf. `.LEAK`
            _quietly(cli._out, f"Trace: {found}")
        booked = sum(b.charged for b in self.budget.bookings[before[0]:])
        _quietly(cli._out, f"In dieser Sitzung gebucht: {booked:.4f} $")
        return next(code for code in EXIT_RANK if code in codes or code == EXIT_OK)

    def _reconcile(self, events: list[Any] | None, before: tuple[int, int, Any]) -> str | None:
        """L-28: gegen Trace und Buch; ohne lesbaren Trace nur gegen das Buch, wie im Runner."""
        booking_start, token_start, book_before = before
        if events is None:
            return book_only_reconciliation(self.budget, book_before, booking_start, token_start)
        return cost_reconciliation(self.budget.bookings[booking_start:], events, self.budget.open_reservations,
                                   **book_numbers(self.budget, book_before, booking_start, token_start))
