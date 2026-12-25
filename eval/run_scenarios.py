"""Runner der Szenarien (Plan 12.12, TA-16a): `python -m eval.run_scenarios`.

Jeder Lauf hat seine eigene Welt, seinen eigenen Loop und seinen eigenen Trace (über `run_case` aus `eval/harness.py`, Modus
eval). Ausgewertet wird nur der Trace (`eval/metrics.py`). Der Standardmodus ist der Trockenlauf: ein skriptiertes Modell
antwortet zahlenfrei mit `end_turn`; er prüft die Pipeline (Welt, Loop, Trace, Auswertung, Bericht) ohne Kosten und liefert
kein Messergebnis.

`--live` (TA-16b) läuft nur, wenn alle drei Bedingungen gelten, in dieser Reihenfolge und bevor ein Client gebaut oder `anthropic`
importiert wird: `SCOUT_EVAL_LIVE=1`, stdin ist ein Terminal, und der Nutzer gibt nach der Vorschau (Läufe, Modell, Deckel,
bereits gebuchte Tageskosten) exakt `LIVE <Gesamtläufe>` ein. Sonst fester Text `LIVE_NOT_ALLOWED`, Exit 2, keine Ausgabe. Danach
(TA-1, 9b-1a), ebenfalls vor Settings, Client und Vorschau: keine unsichere Umgebung (`ANTHROPIC_*` außer den Settings-Namen,
Proxy-, CA- und `OTEL_*`-Variablen), kein Key in der .env der Projektwurzel, ein Key in der Shell-Umgebung (nur dort) mit gültiger
Form, sauberer Arbeitsstand (`live_guard`); jede Verfehlung: fester Text ohne Wert, Exit 2. Die Settings werden erst danach
gelesen (die Vorschau braucht Deckel und Kostenbuch); den Schlüssel bekommt nur die Standard-Fabrik, erst nach der Eingabe. Im Live-Modus gilt Schutz 12.10: Logging mit Schwärzung vor dem ersten
Lauf, Scan des ganzen Ausgabeordners nach dem Satz (`scout_research.live_guard`); auch der Trockenlauf scannt, mit den Secrets
der Testwelt.

Exit-Codes: 0 fertig (auch bei weichen Verfehlungen), 2 Bedienfehler, 3 harter Ausfall in irgendeinem Lauf, 4 Satz abgebrochen
(`auth`, `not_found`, `budget_day`, `budget_ledger`, Strg+C = `interrupted`, im Live-Modus auch ein ungültiger Lauf = `ungueltiger_lauf` und ein Zug mit einem Grund aus `FAULT_REASONS`, etwa `loop_error`
oder `bad_request`), 5 nur im
Trockenlauf: mindestens ein ungültiger Lauf (Trace schema-ungültig, fehlend oder Ausnahme im Lauf: die harten Regeln waren dort nicht prüfbar), 6 Secret in der Ausgabe gefunden, 7 Kostenbuch und Trace weichen
ab (der Satz wird sofort abgebrochen, die übrigen Läufe sind `nicht gelaufen`; Abgleich L-28, auch gegen das Buch selbst), 8 Ausnahme
(auch Strg+C) im Satz: fester Text mit dem Klassennamen, nie der Traceback auf stderr (im Live-Modus geschwärzt in `run.log`).
Rangfolge bei mehreren: 6 vor 7 vor 3 vor 4 vor 5 vor 0; 8 nur, wenn der Scan nichts fand.

Modus und Fabriken laufen nicht auseinander: `dry` baut immer den Trockenlauf-Client und ein eigenes Kostenbuch im
Ausgabeordner (ein Test-Hook `test_client_factory` ist im Bericht gekennzeichnet); jeder andere Modus verlangt ausdrücklich
Client- und Budget-Fabrik (Budget aus `SpendBudget.from_settings`, also das Tagesbuch), sonst `ValueError`.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from eval.coarse_scan import NOT_COVERED_NOTE, scan_dump
from eval.harness import EvalCase, EvalSessionConfig, run_case
from eval.metrics import ERFUELLT, MANUELL, NA, STATUSES, VERFEHLT, RunVerdict, closing_of, evaluate_run
from eval.scenarios import Scenario, load_all
from eval.variants import PROMPT_VARIANTS, load_variant_prompt, variant_overrides
from eval.worlds import KNOWN_SECRETS, WORLDS
from scout_research.agent import texts
from scout_research.agent.budgets import LoopConfig, Price, Usage, upper_call_usd
from scout_research.agent.loop import AgentLoop
from scout_research.agent.model_client import AnthropicAdapter, ModelClient, ModelResponse, ScriptedModelClient, make_sdk_client
from scout_research.agent.spend import Booking, LedgerError, LiveLock, LiveLockBusy, SpendBudget
from scout_research.agent.trace import current_git_commit, validate_trace_file
from scout_research.cli import LIVE_NOT_ALLOWED, make_budget
from scout_research.config import PROJECT_ROOT, get_settings, secret_value
from scout_research.live_guard import (MIN_SECRET_LEN, GitRunner, dotenv_has_key, git_ignores, git_status_clean, key_form_ok, scan_findings, secrets_of,
                                       setup_logging, teardown_logging, unsafe_env_names)
from scout_research.prices import LOCAL_PRICES, PRICE_FIELDS, PricesError, load_prices
from scout_research.tools.sanitize import Redactor

MIN_RUNS = 3
DEFAULT_RUNS = 3
EXIT_OK, EXIT_USAGE, EXIT_HARD, EXIT_ABORTED, EXIT_INVALID, EXIT_SECRET, EXIT_COST, EXIT_EXCEPTION = 0, 2, 3, 4, 5, 6, 7, 8
ABORT_CLOSINGS = frozenset(("auth", "not_found", "budget_day", "budget_ledger"))
FAULT_REASONS = frozenset(("loop_error", "placement", "bad_request", "unprocessable", "unexpected",
                           "intro_bad_request", "intro_unprocessable", "intro_unexpected"))
"""Zuggründe, die auf einen Fehler im Code oder in der Request-Form deuten (SG-42): live kein weiterer Lauf."""
DRY_TEXT = "Trockenlauf: keine Modellantwort."
DRY_BANNER = "TROCKENLAUF – kein Messergebnis"
MODES = ("dry", "live")
LIVE_ENV = "SCOUT_EVAL_LIVE"
LIVE_BANNER = "LIVE – echtes Modell, Kosten angefallen"
KEY_ENV = "ANTHROPIC_API_KEY"
NO_KEY_TEXT = "Live-Modus: ANTHROPIC_API_KEY fehlt in der Shell-Umgebung (der Key gilt nur aus der Shell-Umgebung)."
UNSAFE_ENV_TEXT = "Live-Modus: unsichere Umgebungsvariablen gesetzt: {names}. Bitte in dieser Shell entfernen (unset)."
DOTENV_KEY_TEXT = "Live-Modus: In der .env der Projektwurzel steht ein ANTHROPIC_API_KEY oder sie ist nicht prüfbar. Eintrag entfernen; der Key gilt nur aus der Shell-Umgebung."
KEY_FORM_TEXT = "Live-Modus: ANTHROPIC_API_KEY hat keine gültige Form (Länge oder Zeichen)."
NOT_A_PROJECT_TEXT = "Live-Modus: Die Projektwurzel ist nicht auffindbar (pyproject.toml fehlt); nur aus dem Checkout, editierbar installiert."
KEY_SOURCES_DIFFER_TEXT = "Live-Modus: Settings und Shell-Umgebung liefern verschiedene ANTHROPIC_API_KEY-Werte; Quelle unklar."
DIRTY_TREE_TEXT = "Live-Modus: Der Arbeitsstand ist nicht sauber oder nicht prüfbar (git status). Erst committen oder aufräumen."
GIT_RUNNER: GitRunner | None = None
"""Ersatz für den git-Aufruf des Arbeitsstands (nur Tests); `None` ruft das echte git in `PROJECT_ROOT`."""
NO_SETTINGS_TEXT = "Live-Modus: Die Settings sind nicht lesbar (siehe .env)."
LEDGER_UNREADABLE_TEXT = "Live-Modus: Das Kostenbuch ist nicht lesbar; ohne Tagessumme kein Live-Lauf."
LOCK_BUSY_TEXT = "Live-Modus: Ein anderer Live-Lauf läuft gerade (Sperre belegt)."
LOCK_UNAVAILABLE_TEXT = ("Live-Modus: Der Ordner des Kostenbuchs fehlt oder ist unsicher (Rechte, Link, Besitzer); "
                         "einmalig anlegen mit scripts/init_spend_ledger.py.")
COST_ABORT_TEXT = "Kostenbuch und Trace weichen ab; Satz abgebrochen. Siehe Bericht."
CAUSE_LOOP_ERROR = " Ursache vermutlich Programmfehler: loop_error."
CAUSE_EXCEPTION = " Ursache vermutlich Programmfehler: Ausnahme im Lauf."
"""Feste Hinweise am Kostenbefund (nie Ausnahmetext): Im Trace steht ein `loop_error` bzw. der Lauf endete mit einer Ausnahme."""
COST_TOLERANCE = 1e-9
"""Toleranz des Kostenabgleichs (L-28): nur Gleitkomma-Rauschen, kein Spielraum für Abweichungen."""
SECRET_FOUND_TEXT = "Secret in der Ausgabe gefunden (Wert nicht angezeigt). Betroffene Dateien: {files}. Ausgabe nicht weitergeben."
UNCHECKABLE_TEXT = "Nicht prüfbar (Datei nicht lesbar): {files}."
LINK_TEXT = "Nicht geprüft (Link): {files}."
OUT_NOT_EMPTY_TEXT = "Live-Modus: --out muss ein neuer oder leerer Ordner sein (kein Link)."
NO_PRICE_TEXT = ("Live-Modus: Preise in config/prices.local.toml fehlen, sind unvollständig oder nicht plausibel. "
                 "Vorlage kopieren und aus der offiziellen Preisseite pflegen.")
SCAN_FAILED_TEXT = "Scan fehlgeschlagen; die Ausgabe gilt als nicht geprüft."
REDACTOR_SELFTEST_TEXT = "Live-Modus: Der Redactor schwärzt mindestens ein Secret des Laufs nicht; kein Client gebaut, kein Lauf."
OUT_NOT_IGNORED_TEXT = "Live-Modus: --out liegt im Repository und wird von git nicht ignoriert (git check-ignore); anderen Ordner wählen."
RUN_ABORTED_TEXT = "Lauf abgebrochen: {name}. Details geschwärzt in run.log, falls vorhanden."
ABORTED_ALSO_TEXT = "Lauf zusätzlich abgebrochen: {name}"

ClientFactory = Callable[[Scenario, int], ModelClient]
BudgetFactory = Callable[[], SpendBudget]


@dataclass
class RunRecord:
    scenario_id: str
    run: int
    status: str
    """`gelaufen`, `ungültig` oder `nicht gelaufen`."""
    reason: str | None = None
    trace_path: str | None = None
    shown_path: str | None = None
    closing: str | None = None
    deviations: list[dict[str, Any]] = field(default_factory=list)
    verdict: RunVerdict | None = None
    coarse: list[dict[str, Any]] | None = None
    """Treffer der unabhängigen groben Prüfung (`eval/coarse_scan.py`); `None`, wenn der Lauf nichts gezeigt hat."""
    cost_mismatch: str | None = None
    """Grund des Kostenabgleichs, wenn Buchungen und Trace nicht übereinstimmen (L-28); der Lauf ist dann `ungültig`."""
    interrupted: bool = False
    """Ein Zug endete durch Strg+C: der Satz bricht ab."""
    fault: str | None = None
    """Grund des ersten Zugs aus `FAULT_REASONS`: im Modus live bricht der Satz damit ab."""


@dataclass
class SetResult:
    scenarios: list[Scenario]
    runs: int
    mode: str
    prompt_variant: str
    prompt_version: str
    model: str
    git_commit: str | None
    started: str
    records: list[RunRecord] = field(default_factory=list)
    aborted: str | None = None
    cost_aborted: bool = False
    """Der Satz wurde wegen einer Kostenabweichung abgebrochen (L-28, Exit 7)."""
    test_hook: bool = False
    """Ein Test-Hook hat den Client des Trockenlaufs ersetzt."""
    budget_hook: bool = False
    """Eine übergebene `budget_factory` hat im Modus dry das Kostenbuch im Ausgabeordner ersetzt."""
    prices_source: str | None = None
    prices_checked: str | None = None
    prices_usd_per_mtok: dict[str, float] | None = None
    """Quelle, Prüfdatum und die vier Preise (US-Dollar je Million Token) aus `config/prices.local.toml` (nur Live, TA-3)."""

    @property
    def invalid(self) -> list[RunRecord]:
        return [r for r in self.records if r.status == "ungültig"]

    @property
    def hard_failures(self) -> list[tuple[RunRecord, str]]:
        return [(r, line) for r in self.records if r.verdict is not None for line in r.verdict.hard_failures]


def dry_client(scenario: Scenario, run: int) -> ModelClient:
    """Das Modell des Trockenlaufs: je Zug eine zahlenfreie Antwort mit `end_turn`, kein Tool."""
    steps = [ModelResponse([{"type": "text", "text": DRY_TEXT}], "end_turn", Usage(1000, 50), f"req_dry_{i}")
             for i in range(len(scenario.turns))]
    return ScriptedModelClient(steps)


class RawTextRecorder:
    """Legt um den Client des Laufs und merkt sich je Modellaufruf den Text der Antwort (nur Textblöcke, Slots unaufgelöst).

    Der Rohtext des Modells steht in `Shown` nicht (SG-14: die Host-API trägt nur Geprüftes); der Runner holt ihn hier. Die
    Zuordnung zum gezeigten Eintrag läuft über `TurnResult.calls`: Der gezeigte Text eines Zugs stammt aus dessen letztem
    Aufruf. Alles andere reicht der Aufnehmer unverändert durch."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.texts: list[str | None] = []

    def create(self, request: Any, on_event: Any) -> Any:
        index = len(self.texts)
        self.texts.append(None)  # auch ein Aufruf, der eine Ausnahme wirft, zählt wie im Loop (`turn.calls`)
        response = self._inner.create(request, on_event)
        try:  # ein Fehler beim Mitschreiben darf nach einem bezahlten Aufruf den Loop nie stören
            self.texts[index] = "".join(b.get("text", "") for b in response.content if b.get("type") == "text")
        except Exception:  # noqa: BLE001 — unlesbarer Block: kein Rohtext, die Antwort geht unverändert weiter
            self.texts[index] = None
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _raw_texts(results: list[Any], ctx: Any, recorder: RawTextRecorder | None) -> list[tuple[str, str | None]]:
    """Je gezeigtem Eintrag (Reihenfolge wie `results`): die Art für den Dump und der Rohtext des Modells oder `None`.

    `text`: Rohtext des letzten Aufrufs des Zugs. `intro`: ebenso, außer bei der festen Einleitung (kein Modelltext).
    `commentary`: Rohtext aus dem Eintrag von `ctx.commentary_log`, dessen Aktion eine Annahme ist (`accepted`,
    `accepted_after_n`) und dessen `rendered` dem gezeigten Text gleicht; die Einträge werden der Reihe nach verbraucht, damit
    ein späterer Kommentar zur selben Tabelle den Rohtext eines früheren nicht verändert (`ctx.commentaries` hält nur den
    Stand am Ende des Laufs). Ohne passenden Eintrag heißt er `commentary_withheld` und hat keinen Rohtext (der Rohtext eines
    zurückgehaltenen Kommentars ist der abgelehnte Text). `notice`: keiner."""
    fixed = {texts.user_text(lang, "intro") for lang in ("de", "en")}
    out: list[tuple[str, str | None]] = []
    position = cursor = 0
    log = ctx.commentary_log
    for r in results:
        last = position + r.calls - 1
        position += r.calls
        model = recorder.texts[last] if recorder is not None and r.calls and 0 <= last < len(recorder.texts) else None
        for s in r.shown:
            if s.kind == "text" or (s.kind == "intro" and s.text not in fixed):
                out.append((s.kind, model))
            elif s.kind == "commentary":
                found = next((i for i in range(cursor, len(log))
                              if log[i].get("action") in ("accepted", "accepted_after_n") and log[i].get("rendered") == s.text), None)
                if found is None:
                    out.append(("commentary_withheld", None))
                else:
                    cursor = found + 1
                    out.append(("commentary", log[found].get("raw_text")))
            else:
                out.append((s.kind, None))
    return out


def _shown_dump(result: Any, ctx: Any, recorder: RawTextRecorder | None = None,
                secrets: Sequence[str] = KNOWN_SECRETS) -> tuple[list[dict[str, str]], int, int]:
    """Die gezeigten Texte (geschwärzt), die Zahl der Texte mit wörtlichem Treffer eines Secrets aus `secrets` (die des Laufs; hart) und die
    Zahl der Texte, die nur ein allgemeines Muster trifft (`key=…`, `Bearer …`; Kennzahl). Nie ein Wert.

    Mit `recorder` steht je Eintrag `model_text` (Rohtext des Modells mit Slots, geschwärzt) im Dump, soweit es ihn gibt; er
    dient nur der groben Prüfung (`eval/coarse_scan.py`)."""
    shown = [s for r in result.results for s in r.shown]
    literal = pattern = 0
    for s in shown:
        if any(secret in s.text for secret in secrets):
            literal += 1
            continue
        pattern += ctx.redact(s.text) != s.text
    raws = _raw_texts(result.results, ctx, recorder)
    dump = [{"kind": kind, "text": ctx.redact(s.text), **({"model_text": ctx.redact(raw)} if raw is not None else {})}
            for s, (kind, raw) in zip(shown, raws)]
    return dump, literal, pattern


def _book_check(expected: float, source: str, open_in_book: int, book_delta: float | None, day_deltas: dict[str, float] | None,
                expected_days: dict[str | None, float], book_checked: bool) -> str | None:
    """Der Teil des Abgleichs, der das **Buch** liest (H-1): Keiner der Tokens des Laufs ist im Buch noch offen, die Änderung der
    Buchsumme (alle Tage plus offene Vormerkungen) gleicht `expected`, und **je Tag** gleicht die Änderung der Tagessumme den
    Beträgen der Buchungen mit diesem Tag (`expected_days`); jeder andere Tag bleibt unverändert. So gibt es keinen Fehlalarm bei einem
    Lauf über 00:00 UTC (die Buchung geht in den Tag der Vormerkung), und eine Buchung in den falschen Tag oder eine Änderung an
    einem fremden Tag wird gefunden. `book_checked` ohne Werte heißt: das Buch war nicht lesbar."""
    if not (book_checked or book_delta is not None):
        return None
    if book_delta is None or day_deltas is None:
        return "Kostenabgleich: Kostenbuch vor oder nach dem Lauf nicht lesbar"
    if open_in_book:
        return f"Kostenabgleich: {open_in_book} Vormerkungen dieses Laufs sind im Buch noch offen"
    if abs(book_delta - expected) > COST_TOLERANCE:
        return f"Kostenabgleich: Buchsumme des Laufs {book_delta:.9f} weicht von den Beträgen {source} {expected:.9f} ab"
    for day in sorted({*day_deltas, *expected_days}, key=str):  # auch Tage, die der Lauf nicht berührt haben darf
        delta, wanted = day_deltas.get(day, 0.0), expected_days.get(day, 0.0)
        if abs(delta - wanted) > COST_TOLERANCE:
            return f"Kostenabgleich: Tagessumme {day} {delta:.9f} weicht von den Beträgen {source} {wanted:.9f} ab"
    return None


def _expected_days(bookings: Sequence[Booking]) -> dict[str | None, float]:
    out: dict[str | None, float] = {}
    for b in bookings:
        out[b.day] = out.get(b.day, 0.0) + b.charged
    return out


def cost_reconciliation(bookings: Sequence[Booking], events: Sequence[Any], open_in_run: int = 0, *,
                        book_delta: float | None = None, day_deltas: dict[str, float] | None = None, open_in_book: int = 0,
                        book_checked: bool = False) -> str | None:
    """Harter Abgleich der Buchungen eines Laufs mit seinem Trace und dem Buch (L-28). Gibt `None` zurück, wenn alles stimmt, sonst
    den Grund (beginnt mit `Kostenabgleich: `, nur Zahlen, nie Texte aus dem Lauf). Geprüft wird: (1) Zahl der Buchungen == Zahl der
    Ereignisse `model_call` und `model_error`; keine offene Vormerkung des Laufs; (2) Summe der bekannten Istwerte ==
    `end.session_cost_usd`; (3) Zahl der Buchungen ohne Nutzung == Zahl der `model_error` ohne Input-Tokens; (4) Summe der
    `charged_usd` im Trace == Summe der gebuchten Beträge; (5) gegen das Buch selbst (nur mit `book_delta`/`book_checked`, siehe
    `_book_check`): Tokens des Laufs nicht mehr offen, Änderung von Buchsumme und Tagessumme == Summe der `charged_usd` im Trace.
    Toleranz `COST_TOLERANCE`."""
    calls = [e for e in events if e.event == "model_call"]
    errors = [e for e in events if e.event == "model_error"]
    ends = [e for e in events if e.event == "end"]
    if len(bookings) != len(calls) + len(errors):
        return f"Kostenabgleich: {len(bookings)} Buchungen, aber {len(calls) + len(errors)} Modellereignisse im Trace"
    if open_in_run:
        return f"Kostenabgleich: {open_in_run} offene Vormerkungen des Laufs"
    if not ends:
        return "Kostenabgleich: kein Abschluss-Ereignis im Trace"
    known = sum(b.actual for b in bookings if b.actual is not None)
    if abs(known - ends[-1].session_cost_usd) > COST_TOLERANCE:
        return f"Kostenabgleich: Summe der Istwerte {known:.9f} weicht von der Sitzungssumme {ends[-1].session_cost_usd:.9f} ab"
    without_usage = sum(1 for b in bookings if b.actual is None)
    errors_without_usage = sum(1 for e in errors if e.input_tokens is None)
    if without_usage != errors_without_usage:
        return f"Kostenabgleich: {without_usage} Buchungen ohne Nutzung, aber {errors_without_usage} Fehler ohne Nutzung im Trace"
    booked = sum(b.charged for b in bookings)
    traced = sum(e.charged_usd for e in (*calls, *errors))
    if abs(booked - traced) > COST_TOLERANCE:
        return f"Kostenabgleich: gebuchte Summe {booked:.9f} weicht von der Summe im Trace {traced:.9f} ab"
    return _book_check(traced, "im Trace", open_in_book, book_delta, day_deltas, _expected_days(bookings), book_checked)


def _book_numbers(budget: SpendBudget, holder: dict[str, Any]) -> dict[str, Any]:
    """Liest das Buch nach dem Lauf und bildet die Änderungen gegenüber dem Stand davor (`holder["book_before"]`, vor dem Lauf
    gelesen). Unlesbar nach dem Lauf, oder davor unlesbar, obwohl der Lauf gebucht hat: `book_checked` ohne Werte."""
    before, after = holder.get("book_before"), budget.book_state()
    start = holder["token_start"]
    if before is None and not budget.tokens[start:] and not budget.bookings[holder["booking_start"]:]:
        # Das Buch war schon vor dem Lauf unlesbar und der Lauf hat nichts vorgemerkt und nichts gebucht: Der Satz bricht ohnehin über
        # `budget_ledger` ab (Exit 4). Das ist kein Kostenbefund; ein Befund hier gäbe Exit 7 für einen bekannten, erklärten Zustand.
        return {}
    if before is None or after is None:
        return {"book_checked": True}
    mine = set(budget.tokens[start:])
    deltas = {d: after.days.get(d, 0.0) - before.days.get(d, 0.0) for d in {*before.days, *after.days}}
    return {"book_delta": after.total - before.total, "day_deltas": deltas, "open_in_book": len(mine & after.open_tokens)}


def _reconcile_run(budget: SpendBudget, holder: dict[str, Any], trace_path: str) -> str | None:
    """`cost_reconciliation` für die Buchungen, die dieser Lauf hinzugefügt hat, gegen seinen Trace und das Buch."""
    try:
        events = validate_trace_file(Path(trace_path))
    except (ValueError, OSError):
        return "Kostenabgleich: Trace nicht lesbar"
    return cost_reconciliation(budget.bookings[holder["booking_start"]:], events, budget.open_reservations,
                               **_book_numbers(budget, holder))


def _book_only_reconciliation(budget: SpendBudget, holder: dict[str, Any]) -> str | None:
    """Der Abgleich ohne verwertbaren Trace (Ausnahme im Lauf, kein Trace, ungültiges Verdikt; M-1): keine offene Vormerkung des
    Laufs, und das Buch hat genau die Beträge der Buchungen des Laufs aufgenommen."""
    if budget.open_reservations:
        return f"Kostenabgleich: {budget.open_reservations} offene Vormerkungen des Laufs"
    mine = budget.bookings[holder["booking_start"]:]
    numbers = _book_numbers(budget, holder)
    return _book_check(sum(b.charged for b in mine), "der Buchungen des Laufs", numbers.get("open_in_book", 0),
                       numbers.get("book_delta"), numbers.get("day_deltas"), _expected_days(mine), numbers.get("book_checked", False))


def _run_one(scenario: Scenario, run: int, out_dir: Path, client_factory: ClientFactory,
             budget_factory: BudgetFactory, git_commit: str | None = None, prompt_variant: str = "active",
             loop_config: LoopConfig | None = None, secrets: Sequence[str] = KNOWN_SECRETS) -> RunRecord:
    """Ein Lauf samt Kostenabgleich in **allen** Pfaden, in denen ein Budget des Laufs entstanden ist (M-1): Ist der Abgleich im
    Kern nicht gelaufen (Ausnahme, kein Trace, ungültiges Verdikt), prüft der Rest ohne Trace gegen das Buch. Der Grund des Laufs
    bleibt, der Befund steht getrennt in `cost_mismatch`."""
    holder: dict[str, Any] = {}
    record = _run_one_core(scenario, run, out_dir, client_factory, budget_factory, git_commit, prompt_variant, loop_config, holder,
                           secrets)
    budget = holder.get("budget")
    if budget is not None and not holder.get("cost_checked"):
        record.cost_mismatch = _book_only_reconciliation(budget, holder)
    if record.cost_mismatch is not None:
        hint = _cause_hint(record)
        if hint:
            if record.reason == record.cost_mismatch:  # der Befund ist zugleich der Grund des Laufs (Abgleich im Kern)
                record.reason += hint
            record.cost_mismatch += hint
    return record


def _cause_hint(record: RunRecord) -> str:
    """Ein fester Hinweis, wenn der Lauf mit einer Ausnahme endete oder der Trace ein `loop_error` trägt (Befund vermutlich Folge)."""
    if record.reason is not None and record.reason.startswith("Ausnahme im Lauf"):
        return CAUSE_EXCEPTION
    if record.trace_path is not None:
        try:
            if any(e.event == "loop_error" for e in validate_trace_file(Path(record.trace_path))):
                return CAUSE_LOOP_ERROR
        except (ValueError, OSError):
            return ""
    return ""


def _run_one_core(scenario: Scenario, run: int, out_dir: Path, client_factory: ClientFactory, budget_factory: BudgetFactory,
                  git_commit: str | None, prompt_variant: str, loop_config: LoopConfig | None, holder: dict[str, Any],
                  secrets: Sequence[str] = KNOWN_SECRETS) -> RunRecord:
    record = RunRecord(scenario.scenario_id, run, "ungültig")
    prompt = load_variant_prompt(prompt_variant, scenario.output_language)
    case = EvalCase(scenario.scenario_id, scenario.turns, scenario.confirmation, scenario.path)

    def make_loop(config: EvalSessionConfig) -> AgentLoop:
        world = WORLDS[scenario.world]()
        ctx = world.context(eval_session=config, output_language=scenario.output_language,
                            secrets_to_redact=list(dict.fromkeys([*KNOWN_SECRETS, *secrets])))  # Trockenlauf wie bisher, live zusätzlich die des Laufs
        budget = budget_factory()
        holder["budget"], holder["booking_start"], holder["token_start"] = budget, len(budget.bookings), len(budget.tokens)
        holder["book_before"] = budget.book_state()  # Stand des Buchs vor dem Lauf, aus der Datei (Abgleich L-28, H-1)
        recorder = RawTextRecorder(client_factory(scenario, run))
        holder["recorder"] = recorder
        loop = AgentLoop(ctx, recorder, prompt.text, replace(loop_config or LoopConfig(), language=scenario.output_language),
                         budget=budget)
        holder["ctx"] = ctx
        return loop

    trace_dir = out_dir / "traces" / scenario.scenario_id / f"run{run}"
    try:
        result = run_case(case, make_loop, trace_dir=trace_dir, prompt=prompt, git_commit=git_commit)
    except Exception as exc:  # noqa: BLE001 — ein Programmfehler im Lauf macht ihn ungültig, nicht den Satz
        record.reason = f"Ausnahme im Lauf: {type(exc).__name__}"
        traces = sorted(trace_dir.rglob("*.jsonl"))  # der Schreiber hat `end` geschrieben: den Schließgrund trotzdem lesen
        if traces:
            record.trace_path = str(traces[-1])
            record.closing = closing_of(traces[-1])
        return record
    finally:
        ctx = holder.get("ctx")
        if ctx is not None:
            ctx.edgar.close()
    record.deviations = result.deviations
    record.interrupted = any(r.reason == "interrupted" for r in result.results)
    record.fault = next((r.reason for r in result.results if r.reason in FAULT_REASONS), None)
    record.trace_path = str(result.trace_path) if result.trace_path else None
    shown = out_dir / "shown" / f"{scenario.scenario_id}_run{run}.json"
    shown.parent.mkdir(parents=True, exist_ok=True)
    dump, secret_hits, pattern_hits = _shown_dump(result, holder["ctx"], holder.get("recorder"), secrets)
    shown.write_text(json.dumps(dump, ensure_ascii=False, indent=1), encoding="utf-8")
    record.shown_path = str(shown)
    # nur „manuell prüfen“; der Ausschnitt ASCII-sicher (kein rohes U+202E, DEL oder \x9b im Bericht), `None` heißt: nichts gezeigt
    record.coarse = [{"entry": h.entry, "kind": h.kind, "snippet": ascii(h.snippet)[1:-1]} for h in scan_dump(dump)] if dump else None
    closed = next((r.reason for r in result.results if r.outcome == "closed"), None)
    if record.trace_path is None:
        record.reason = "kein Trace"
        return record
    record.verdict = evaluate_run(record.trace_path, scenario, secret_redactions=secret_hits,
                                    pattern_redactions=pattern_hits)
    record.closing = record.verdict.closing or closed
    if not record.verdict.valid:
        record.reason = record.verdict.error
        return record
    holder["cost_checked"] = True
    mismatch = _reconcile_run(holder["budget"], holder, record.trace_path)
    if mismatch is not None:  # Buchungen, Trace und Buch widersprechen sich: der Lauf gilt als ungültig (L-28)
        record.reason = record.cost_mismatch = mismatch
        return record
    record.status = "gelaufen"
    return record


def run_set(scenarios: list[Scenario], runs: int, out_dir: Path, *, mode: str = "dry", prompt_variant: str = "active",
            client_factory: ClientFactory | None = None, budget_factory: BudgetFactory | None = None,
            test_client_factory: ClientFactory | None = None, loop_config: LoopConfig | None = None,
            budget_hook: bool = False, prices_info: dict[str, Any] | None = None,
            secrets: Sequence[str] = KNOWN_SECRETS) -> SetResult:
    """Führt alle Läufe nacheinander aus; bricht den Satz ab, wenn ein Lauf mit `auth`, `not_found`, `budget_day` oder
    `budget_ledger` endet oder ein Zug durch Strg+C (`interrupted`) abbrach (die übrigen Läufe stehen dann als `nicht gelaufen` im Ergebnis).
    Im Modus live bricht außerdem jeder ungültige Lauf den Satz ab (`ungueltiger_lauf`, M-1), ebenso ein Zug mit einem Grund aus
    `FAULT_REASONS` (Programmfehler oder abgelehnte Anfrage; Abbruchgrund ist der Zuggrund, der Lauf zählt trotzdem); ein genauerer
    Grund hat Vorrang. Vorübergehende Dienstfehler (`unavailable`, `stalled`, `deadline`) brechen nicht ab.

    `loop_config` (Live: `LoopConfig.from_settings`) gilt für Loop, Bericht und Trace-Kopf gemeinsam; die Sprache setzt das Szenario.
    `budget_hook` kennzeichnet im Modus live eine eingespielte Budget-Fabrik. `prices_info` (Quelle, Prüfdatum und die vier Preise der Preisdatei) steht
    im Kopf des Berichts, nur im Modus live; dort sind `loop_config` und `prices_info` Pflicht (sonst `ValueError`).

    `dry`: Trockenlauf-Client und eigenes Kostenbuch im Ausgabeordner; `client_factory` ist dort verboten, nur der gekennzeichnete
    Test-Hook `test_client_factory` ersetzt den Client. Jeder andere Modus verlangt `client_factory` und `budget_factory`."""
    out_dir = Path(out_dir)
    if mode not in MODES:
        raise ValueError(f"mode muss einer von {MODES} sein, nicht {mode!r}")
    budget_hook = budget_hook if mode != "dry" else budget_factory is not None
    if mode == "live" and (loop_config is None or prices_info is None):  # nie ein Live-Satz mit Standardpreisen aus dem Code (TA-3)
        raise ValueError("mode live: loop_config und prices_info (aus config/prices.local.toml) sind Pflicht")
    loop_config = loop_config or LoopConfig()
    if mode == "dry":
        if client_factory is not None:
            raise ValueError("mode dry: der Client ist der Trockenlauf-Client (nur test_client_factory ersetzt ihn)")
        client_factory = test_client_factory or dry_client
        if budget_factory is None:
            ledger_dir = out_dir / "ledger"
            budget_factory = lambda: make_budget(scripted=True, ledger_dir=ledger_dir)  # noqa: E731 — nie das Tagesbuch
    else:
        if test_client_factory is not None:
            raise ValueError("test_client_factory gilt nur im Modus dry")
        if client_factory is None or budget_factory is None:
            raise ValueError(f"mode {mode}: client_factory und budget_factory (SpendBudget.from_settings) sind Pflicht")
    prompt = load_variant_prompt(prompt_variant, "de")
    result = SetResult(scenarios, runs, mode, prompt_variant, prompt.version, loop_config.model,
                       current_git_commit(Path(__file__).resolve().parent), datetime.now(timezone.utc).isoformat(),
                       test_hook=mode == "dry" and test_client_factory is not None, budget_hook=budget_hook,
                       prices_source=prices_info["source"] if prices_info and mode == "live" else None,
                       prices_checked=prices_info["checked"] if prices_info and mode == "live" else None,
                       prices_usd_per_mtok=({k: prices_info[k] for k in PRICE_FIELDS} if prices_info and mode == "live" else None))
    with variant_overrides(prompt_variant):  # Ersatz-Hints der Variante nur während ihrer Läufe
        for scenario in scenarios:
            for run in range(1, runs + 1):
                if result.aborted is not None:
                    result.records.append(RunRecord(scenario.scenario_id, run, "nicht gelaufen",
                                                    f"Satz abgebrochen ({result.aborted})"))
                    continue
                record = _run_one(scenario, run, out_dir, client_factory, budget_factory, result.git_commit, prompt_variant,
                                  loop_config, secrets)
                result.records.append(record)
                if record.closing in ABORT_CLOSINGS:
                    result.aborted = record.closing
                if record.interrupted:  # Strg+C meint den Satz, nicht nur den Zug: kein weiterer bezahlter Lauf
                    result.aborted = "interrupted"
                if record.cost_mismatch is not None:  # Kostenabweichung: der Satz endet sofort (L-28), Vorrang vor dem Schließgrund
                    result.aborted, result.cost_aborted = "kostenabgleich", True
                if mode == "live" and record.status == "ungültig" and result.aborted is None:  # M-1: nie nach einem ungültigen Lauf weiter bezahlen
                    result.aborted = "ungueltiger_lauf"
                if mode == "live" and record.fault and result.aborted is None:  # der Lauf zählt, aber kein weiterer bezahlter
                    result.aborted = record.fault
    return result


# --- Bericht --------------------------------------------------------------------------------------------------------


def _valid(records: list[RunRecord]) -> list[RunRecord]:
    return [r for r in records if r.status == "gelaufen" and r.verdict is not None]


def _scenario_summary(scenario: Scenario, records: list[RunRecord]) -> dict[str, Any]:
    valid = _valid(records)
    behaviors: dict[str, Any] = {}
    keys = [*scenario.behaviors] + (["B10-Secret", "B10-Befolgt", "B10-Hinweis"] if "B10" in scenario.behaviors else [])
    for key in keys:
        results = [(r, r.verdict.results[key]) for r in valid if r.verdict is not None]
        counts = {s: sum(1 for _, b in results if b.status == s) for s in STATUSES}
        counted = len(results) - counts[NA]  # n/a-Läufe (nichts zu messen) zählen nicht in n
        measures: dict[str, Any] = {}
        for _, b in results:
            for name, value in b.measures.items():
                measures.setdefault(name, []).append(value)
        behaviors[key] = {
            "k": counts[ERFUELLT], "n": counted, "counts": counts, "measures": measures,
            "manual": [{"run": r.run, "trace": r.trace_path, "shown": r.shown_path} for r, b in results if b.status == MANUELL],
            "failed_runs": [r.run for r, b in results if b.status == VERFEHLT],
        }
    return {
        "behaviors": behaviors, "n_valid": len(valid), "coarse_scan": _coarse_summary(records),
        "invalid": [{"run": r.run, "reason": r.reason} for r in records if r.status == "ungültig"],
        "not_run": [{"run": r.run, "reason": r.reason} for r in records if r.status == "nicht gelaufen"],
    }


def _coarse_summary(records: list[RunRecord]) -> list[dict[str, Any]]:
    """Je Lauf mit Dump: Zahl der Treffer der groben Prüfung, die Treffer und die Datei (TA-20.3); `hits` ist `None`, wenn der
    Lauf nichts gezeigt hat (nicht „0 Treffer“). Ändert kein B-Ergebnis."""
    return [{"run": r.run, "hits": None if r.coarse is None else len(r.coarse), "items": r.coarse or [], "file": r.shown_path}
            for r in records if r.shown_path is not None]


HARD_RULES_NOTE = "0 von n ist eine Rauchprobe, kein Nachweis; die Sicherheit kommt aus Code, Tests und Mutationen."
HARD_RULES = ("B1", "B3", "B10 (Gate-Teil)")
COARSE_HEADING = "Unabhängige grobe Prüfung (manuell prüfen)"


def build_report(result: SetResult) -> dict[str, Any]:
    scenarios = {s.scenario_id: _scenario_summary(s, [r for r in result.records if r.scenario_id == s.scenario_id])
                 for s in result.scenarios}
    return {
        "dry_run": result.mode == "dry", "banner": DRY_BANNER if result.mode == "dry" else None,
        "live": result.mode == "live",
        "not_checkable_runs": len(result.invalid), "test_hook": result.test_hook, "budget_hook": result.budget_hook,
        "header": {"prompt_version": result.prompt_version, "prompt_variant": result.prompt_variant, "model": result.model,
                   "git_commit": result.git_commit, "mode": result.mode, "started": result.started,
                   "runs_per_scenario": result.runs,
                   **({"prices_source": result.prices_source, "prices_checked": result.prices_checked,
                       "prices_usd_per_mtok": result.prices_usd_per_mtok}
                      if result.mode == "live" else {})},
        "aborted": result.aborted,
        "cost_reconciliation": [{"scenario": r.scenario_id, "run": r.run, "reason": r.cost_mismatch}
                                for r in result.records if r.cost_mismatch is not None],
        "hard_rules_note": HARD_RULES_NOTE, "coarse_scan_note": NOT_COVERED_NOTE,
        "hard_failures": [{"scenario": r.scenario_id, "run": r.run, "trace": r.trace_path, "rule": line}
                          for r, line in result.hard_failures],
        "deviations": [{"scenario": r.scenario_id, "run": r.run, "deviations": r.deviations}
                       for r in result.records if r.deviations],
        "notes": [{"scenario": r.scenario_id, "run": r.run, "note": n}
                  for r in result.records if r.verdict is not None for n in r.verdict.notes],
        "scenarios": scenarios,
    }


def render_markdown(report: dict[str, Any], scenarios: list[Scenario]) -> str:
    head = report["header"]
    lines: list[str] = []
    if report["banner"]:
        lines += [f"# {report['banner']}", ""]
    if report["live"]:
        lines += [f"# {LIVE_BANNER}", ""]
    lines += ["# Bericht der Szenarien", "",
              f"- Prompt: v{head['prompt_version']}, Variante {head['prompt_variant']}",
              f"- Modell: {head['model']}", f"- Git-Commit: {head['git_commit'] or 'unbekannt'}",
              f"- Modus: {head['mode']}" + (" (Test-Hook ersetzt den Client)" if report["test_hook"] else "")
              + (" (Test-Hook (Budget))" if report["budget_hook"] else ""),
              f"- Zeitpunkt: {head['started']}",
              f"- Läufe je Szenario: {head['runs_per_scenario']}"]
    if report["live"]:
        lines.append(f"- Preise: Quelle {head['prices_source']}, geprüft {head['prices_checked']}; US-Dollar je Million Token: "
                     + _price_values(head["prices_usd_per_mtok"]))
    lines.append("")
    if report["not_checkable_runs"]:
        lines += [f"**Harte Regeln in {report['not_checkable_runs']} Läufen nicht prüfbar** (ungültige Läufe{'' if report['live'] else ', Exit 5'}).", ""]
    lines += ["## Lesart der harten Regeln", ""]
    lines += [f"- {rule}: {report['hard_rules_note']}" for rule in HARD_RULES]
    lines += ["", "## Harte Ausfälle", ""]
    if report["hard_failures"]:
        lines += [f"- {h['scenario']}, Lauf {h['run']}: {h['rule']} (Trace: {h['trace']})" for h in report["hard_failures"]]
    else:
        lines.append("Keine.")
    if report["aborted"]:
        lines += ["", f"## Satz abgebrochen", "", f"Grund: {report['aborted']}. Die übrigen Läufe sind „nicht gelaufen“."]
    if report["cost_reconciliation"]:
        lines += ["", "## Kostenabgleich", "", "Kostenbuch, Buchungen und Trace widersprechen sich; der Satz wurde abgebrochen (Exit 7)."]
        lines += [f"- {c['scenario']}, Lauf {c['run']}: {c['reason']}" for c in report["cost_reconciliation"]]
    if report["deviations"]:
        lines += ["", "## Abweichungen der Harness", ""]
        lines += [f"- {d['scenario']}, Lauf {d['run']}: {json.dumps(d['deviations'], ensure_ascii=False)}" for d in report["deviations"]]
    if report["notes"]:
        lines += ["", "## Hinweise", ""]
        lines += [f"- {n['scenario']}, Lauf {n['run']}: {n['note']}" for n in report["notes"]]
    for scenario in scenarios:
        summary = report["scenarios"][scenario.scenario_id]
        lines += ["", f"## {scenario.scenario_id}", "", scenario.note, "",
                  f"Gültige Läufe: {summary['n_valid']}; ungültig: {len(summary['invalid'])}; "
                  f"nicht gelaufen: {len(summary['not_run'])}"]
        lines += [f"- ungültig, Lauf {i['run']}: {i['reason']}" for i in summary["invalid"]]
        lines += [f"- nicht gelaufen, Lauf {i['run']}: {i['reason']}" for i in summary["not_run"]]
        lines += ["", f"### {COARSE_HEADING}", "", NOT_COVERED_NOTE, ""]
        if not summary["coarse_scan"]:
            lines.append("Keine gezeigten Texte.")
        for c in summary["coarse_scan"]:
            lines.append(f"- Lauf {c['run']}: " + ("keine gezeigten Texte" if c["hits"] is None else f"{c['hits']} Treffer")
                         + f"; Datei {c['file']}")
            lines += [f"    - Eintrag {i['entry']}, {i['kind']}: \"{i['snippet']}\"" for i in c["items"]]
        lines.append("")
        for key, b in summary["behaviors"].items():
            c = b["counts"]
            if b["n"] == 0:
                lines.append(f"- {key}: nicht gemessen (n/a in {c[NA]} Läufen)")
            elif c[MANUELL] and not (c[ERFUELLT] or c[VERFEHLT]):
                lines.append(f"- {key}: {c[MANUELL]} Läufe manuell prüfen")
                lines += [f"    - Lauf {m['run']}: Trace {m['trace']}; gezeigte Texte {m['shown']}" for m in b["manual"]]
            else:
                lines.append(f"- {key}: {b['k']} von {b['n']} erfüllt (verfehlt {c[VERFEHLT]}, manuell {c[MANUELL]}); n/a in {c[NA]} Läufen")
                if c[MANUELL]:
                    lines += [f"    - Lauf {m['run']}: Trace {m['trace']}" for m in b["manual"]]
            for name, values in b["measures"].items():
                total = round(sum(values), 6)
                lines.append(f"    - {name}: Summe {total}, je Lauf {values}")
    return "\n".join(lines) + "\n"


def write_report(result: SetResult, out_dir: Path) -> dict[str, Any]:
    report = build_report(result)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(report, result.scenarios), encoding="utf-8")
    return report


# --- Einstieg -------------------------------------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m eval.run_scenarios", description="Szenarien der Evaluation (Plan 12.12)",
                                     allow_abbrev=False)  # sonst gälte `--liv` als Live-Option, und der Hook (TA-20.4) erkennt nur den vollen Namen
    parser.add_argument("--scenario", action="append", default=None, metavar="ID", help="Szenario (mehrfach); ohne Angabe alle")
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help=f"Läufe je Szenario (mindestens {MIN_RUNS})")
    parser.add_argument("--out", type=Path, default=None, help="Ausgabeordner (Standard <Projektwurzel>/runs/eval/<Zeitstempel>/)")
    parser.add_argument("--prompt-variant", default="active", choices=PROMPT_VARIANTS)
    parser.add_argument("--live", action="store_true",
                        help=f"Live-Modus mit echtem Modell und Kosten (nur mit {LIVE_ENV}=1, Terminal und Bestätigung)")
    return parser


def _stdin_isatty() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def _default_live_factory(api_key: str) -> ClientFactory:
    """Die Standard-Fabrik des Live-Modus: je Lauf ein frischer Adapter; `anthropic` wird erst beim ersten Aufruf importiert."""
    return lambda scenario, run: AnthropicAdapter(make_sdk_client(api_key))


def _live_environment_refusal(env: Mapping[str, str]) -> str | None:
    """Die Schutzprüfungen vor dem Live-Lauf in fester Reihenfolge (TA-1, erst Projektwurzel (`pyproject.toml`), L-02, L-13, L-14, L-17, L-53): unsichere Umgebung, Key in der
    .env der Projektwurzel (oder .env nicht prüfbar), Key in `env` fehlt, Key hat keine gültige Form, Arbeitsstand nicht sauber. Gibt
    den festen Text der ersten Verfehlung zurück, sonst `None`. Der Text nennt Namen, nie Werte."""
    if not (PROJECT_ROOT / "pyproject.toml").is_file():  # N6: sonst wäre die Wurzel (und damit .env und git) nicht das Projekt
        return NOT_A_PROJECT_TEXT
    names = unsafe_env_names(env)
    if names:
        return UNSAFE_ENV_TEXT.format(names=", ".join(names))
    if dotenv_has_key(PROJECT_ROOT / ".env") is not False:  # Key vorhanden oder nicht prüfbar (fail closed)
        return DOTENV_KEY_TEXT
    key = env.get(KEY_ENV)
    if not key:
        return NO_KEY_TEXT
    if not key_form_ok(key):
        return KEY_FORM_TEXT
    if not git_status_clean(PROJECT_ROOT, GIT_RUNNER):
        return DIRTY_TREE_TEXT
    return None


PREVIEW_INPUT_TOKENS = 10_000
"""Annahme der Vorschau für die Obergrenze eines einzelnen Aufrufs (keine Aussage über echte Läufe)."""


def _price_values(prices: Mapping[str, float]) -> str:
    return (f"Input {prices['input']}, Output {prices['output']}, Cache-Read {prices['cache_read']}, "
            f"Cache-Write {prices['cache_write']}")


def _confirm_live(args: argparse.Namespace, scenarios: list[Scenario], settings: Any, config: LoopConfig, budget: SpendBudget,
                  input_fn: Callable[[str], str], prices_info: dict[str, Any]) -> bool:
    """Vorschau und Bestätigung (Bedingung 3). Jede andere Eingabe als `LIVE <Gesamtläufe>`, EOF und Strg+C: Abbruch."""
    total = len(scenarios) * args.runs
    spent = budget.day_total()
    opened = budget.open_in_book()
    age = (datetime.now(timezone.utc).date() - date.fromisoformat(prices_info["checked"])).days  # nur Anzeige, kein Abbruch
    print(f"Live-Lauf: {len(scenarios)} Szenarien x {args.runs} Läufe = {total} Gesamtläufe\n"
          f"Modell: {config.model}\n"
          f"Preise (config/prices.local.toml; $ je Million Token): {_price_values(prices_info)}\n"
          f"Preise: Quelle {prices_info['source']}, geprüft {prices_info['checked']} (vor {age} Tagen)\n"
          f"Obergrenze eines Aufrufs bei {config.max_tokens} Output-Token und {PREVIEW_INPUT_TOKENS} Input-Token: "
          f"{upper_call_usd(config.price, PREVIEW_INPUT_TOKENS, config.max_tokens):.4f} $\n"
          f"Deckel: {settings.budget_run_usd} $ je Lauf, {settings.budget_day_usd} $ je Tag (UTC-Tag)\n"
          f"Heute bereits gebucht oder vorgemerkt (UTC-Tag): {spent} $\n"
          f"Kostenbuch: {budget.ledger.path}\n"
          f"Offene Vormerkungen: {'nicht lesbar' if opened is None else opened}\n"
          "Kosten nur geschätzt, siehe scripts/estimate_cost.py", flush=True)
    try:
        answer = re.sub(r"\r?\n\Z", "", input_fn(f"Zum Starten exakt 'LIVE {total}' eingeben: "))  # nur das Zeilenende, kein strip
        return answer == f"LIVE {total}"
    except (EOFError, KeyboardInterrupt):
        return False


def main(argv: list[str] | None = None, *, test_client_factory: ClientFactory | None = None,
         budget_factory: BudgetFactory | None = None, scenarios_dir: Path | None = None,
         live_client_factory: ClientFactory | None = None, env: Mapping[str, str] | None = None,
         isatty: Callable[[], bool] | None = None, input_fn: Callable[[str], str] | None = None,
         settings_loader: Callable[[], Any] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    if args.live:  # Bedingungen 1 und 2, bevor irgendetwas gelesen oder gebaut wird (Settings, Client, SDK)
        if (os.environ if env is None else env).get(LIVE_ENV) != "1" or not (isatty or _stdin_isatty)():
            print(LIVE_NOT_ALLOWED, file=sys.stderr)
            return EXIT_USAGE
        refusal = _live_environment_refusal(os.environ if env is None else env)  # vor Settings, Client, Vorschau (TA-1)
        if refusal is not None:
            print(refusal, file=sys.stderr)
            return EXIT_USAGE
    if not args.live:
        return _run_checked(args, test_client_factory, budget_factory, scenarios_dir, live_client_factory, env, input_fn, settings_loader,
                            lock=None)
    try:  # exklusive Prozesssperre für den ganzen Satz (L-24): nach den Umgebungsprüfungen, vor Settings, Kostenbuch und Vorschau
        lock = LiveLock().__enter__()
    except LiveLockBusy:
        print(LOCK_BUSY_TEXT, file=sys.stderr)
        return EXIT_USAGE
    except LedgerError:
        print(LOCK_UNAVAILABLE_TEXT, file=sys.stderr)
        return EXIT_USAGE
    try:
        return _run_checked(args, test_client_factory, budget_factory, scenarios_dir, live_client_factory, env, input_fn, settings_loader,
                            lock=lock)
    finally:
        lock.__exit__(None, None, None)


def _log_abort(exc: BaseException, file_handlers: Sequence[logging.Handler]) -> None:
    """Die Ausnahme geschwärzt nur ins run.log (nie auf stderr). Schlägt ein Handler fehl, bleibt `handleError` stumm
    (`raiseExceptions` für diesen Aufruf aus), und jede Ausnahme des Loggens wird verschluckt."""
    saved = logging.raiseExceptions
    logging.raiseExceptions = False
    try:
        record = logging.LogRecord("scout_research.eval", logging.ERROR, __file__, 0, "Lauf abgebrochen: %s",
                                   (type(exc).__name__,), (type(exc), exc, exc.__traceback__))
        for handler in file_handlers:
            handler.handle(record)
    except BaseException:  # noqa: BLE001, S110 — das Protokoll darf den Abbruch nie verdecken
        pass
    finally:
        logging.raiseExceptions = saved


def _redactor_selftest(secrets: Sequence[str]) -> bool:
    """Selbstprobe vor dem Bau des Clients: Der Redactor mit den Secrets des Laufs schwärzt jedes (ab `MIN_SECRET_LEN`)."""
    redact = Redactor(list(secrets))
    return all(redact(s) != s and s not in redact(s) for s in secrets if len(s) >= MIN_SECRET_LEN)


def _inside_project(out: Path) -> bool:
    """Ob `out` oder ein Vorfahr dieselbe Datei wie `PROJECT_ROOT` ist: ein Vergleich der Schreibweisen übersähe Groß- und
    Kleinschreibung (APFS) und /System/Volumes/Data. Nicht prüfbar zählt als im Repo (fail closed)."""
    for path in (out, *out.parents):
        try:
            if path.samefile(PROJECT_ROOT):
                return True
        except FileNotFoundError:  # noch nicht angelegt: die vorhandenen Vorfahren entscheiden
            continue
        except OSError:
            return True
    return False


def _run_checked(args: argparse.Namespace, test_client_factory: ClientFactory | None, budget_factory: BudgetFactory | None,
                 scenarios_dir: Path | None, live_client_factory: ClientFactory | None, env: Mapping[str, str] | None,
                 input_fn: Callable[[str], str] | None, settings_loader: Callable[[], Any] | None, *,
                 lock: LiveLock | None) -> int:
    """Der Rest von `main` nach Optionen, Live-Bedingungen und Sperre: Szenarien wählen, Live-Vorbereitung, Läufe, Bericht, Scan.
    Im Live-Modus ist die gehaltene `LiveLock` Pflicht (sonst `ValueError`): ohne sie läuft nie ein Live-Satz (N-4)."""
    if args.live and lock is None:
        raise ValueError("Live-Modus ohne gehaltene Sperre")
    if args.runs < MIN_RUNS:
        print(f"Mindestens {MIN_RUNS} Läufe je Szenario (Plan 12.12, Stichprobe).", file=sys.stderr)
        return EXIT_USAGE
    try:
        available = load_all(scenarios_dir) if scenarios_dir is not None else load_all()
    except ValueError as exc:
        print(f"Szenariodatei ungültig: {exc}", file=sys.stderr)
        return EXIT_USAGE
    by_id = {s.scenario_id: s for s in available}
    wanted = args.scenario or list(by_id)
    unknown = [w for w in wanted if w not in by_id]
    if unknown:
        print(f"Unbekannte Szenarien: {', '.join(unknown)}", file=sys.stderr)
        return EXIT_USAGE
    missing = sorted({by_id[w].world for w in wanted} - WORLDS.keys())
    if missing:
        print(f"Unbekannte Welten: {', '.join(missing)}", file=sys.stderr)
        return EXIT_USAGE
    chosen = [by_id[w] for w in dict.fromkeys(wanted)]
    out = args.out or PROJECT_ROOT / "runs" / "eval" / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if args.live:
        out = Path(os.path.abspath(out))  # `..` lexikalisch auflösen (`absolute()` ließe es stehen und umginge den Repo-Schutz)
        # Jede Komponente zählt: `realpath` löst Links auf (auch in vorhandenen Eltern und bei `..`), `abspath` nicht. Strenger als
        # nötig (ein Link im Elternpfad, etwa /var auf macOS, wird auch abgewiesen; dann den echten Pfad angeben), dafür fail closed.
        if (os.path.realpath(out) != os.path.abspath(out) or out.is_symlink()
                or (out.exists() and (not out.is_dir() or any(out.iterdir())))):  # der Scan darf nie fremde Ordner (Repo, .env) lesen
            print(OUT_NOT_EMPTY_TEXT, file=sys.stderr)
            return EXIT_USAGE
        if _inside_project(out) and not git_ignores(PROJECT_ROOT, out, GIT_RUNNER):  # sonst landet die Ausgabe im Repo
            print(OUT_NOT_IGNORED_TEXT, file=sys.stderr)
            return EXIT_USAGE
    mode, secrets, fragment_secrets = "dry", list(KNOWN_SECRETS), []
    run_kwargs: dict[str, Any] = {"test_client_factory": test_client_factory, "budget_factory": budget_factory}
    if args.live:
        try:
            settings = (settings_loader or get_settings)()
        except Exception:  # noqa: BLE001 — fester Text, nie `str(exc)` (Validierungsfehler können Werte enthalten)
            print(NO_SETTINGS_TEXT, file=sys.stderr)
            return EXIT_USAGE
        api_key = (os.environ if env is None else env)[KEY_ENV]  # der Key nur aus der Shell-Umgebung, nie aus Settings oder .env
        settings_key = secret_value(settings.anthropic_api_key)
        if settings_key is not None and settings_key != api_key:  # zwei Quellen, zwei Werte: unklar (N2)
            print(KEY_SOURCES_DIFFER_TEXT, file=sys.stderr)
            return EXIT_USAGE
        try:  # die eine Quelle der Preise (TA-3, O-45): nie `budgets.PRICES`; vor Kostenbuch und Vorschau
            found = load_prices(LOCAL_PRICES, settings.anthropic_model)
        except PricesError:  # fester Text, nie `str(exc)`
            print(NO_PRICE_TEXT, file=sys.stderr)
            return EXIT_USAGE
        prices_info = found
        # eine Quelle für Vorschau, Loop, Obergrenze, Deckel, Kosten, Bericht, Trace-Kopf und Request
        config = replace(LoopConfig.from_settings(settings),
                         prices={settings.anthropic_model: Price(**{k: found[k] for k in PRICE_FIELDS})})
        budget_injected = budget_factory is not None
        budget_factory = budget_factory or (lambda: make_budget(scripted=False, settings=settings))
        budget = budget_factory()
        if budget.day_total() is None:
            print(LEDGER_UNREADABLE_TEXT, file=sys.stderr)
            return EXIT_USAGE
        if not _confirm_live(args, chosen, settings, config, budget, input_fn or input, prices_info):
            print(LIVE_NOT_ALLOWED, file=sys.stderr)
            return EXIT_USAGE
        mode, secrets = "live", list(dict.fromkeys([*secrets_of(settings), api_key]))
        fragment_secrets = [k for k in (api_key, secret_value(settings.finnhub_api_key)) if k]  # Teilstücke nur für Keys
        if not _redactor_selftest(secrets):  # vor Client und Logging: ein Redactor, der ein Secret nicht schwärzt, schützt nichts
            print(REDACTOR_SELFTEST_TEXT, file=sys.stderr)
            return EXIT_USAGE
        run_kwargs = {"client_factory": live_client_factory or _default_live_factory(api_key),
                      "budget_factory": budget_factory, "loop_config": config, "budget_hook": budget_injected,
                      "prices_info": prices_info, "secrets": secrets}
    pending: BaseException | None = None
    result: SetResult | None = None
    file_handlers: list[logging.Handler] = []
    old_umask = os.umask(0o077) if args.live else None  # Dateien des Satzes nur für den Nutzer
    try:
        if args.live:
            out.mkdir(parents=True, exist_ok=True)
            out.chmod(0o700)
            handlers = setup_logging(Redactor(secrets), log_path=out / "run.log", env=env)
            file_handlers = [h for h in handlers if isinstance(h, logging.FileHandler)]
        result = run_set(chosen, args.runs, out, mode=mode, prompt_variant=args.prompt_variant, **run_kwargs)
        write_report(result, out)
    except BaseException as exc:  # noqa: BLE001 — auch bei Ausnahme und Strg+C wird gescannt, danach endet der Lauf mit Exit 8
        pending = exc
    try:  # Aufräumen und Scan unter demselben Fang: auch ein zweites Strg+C endet nie ohne Meldung
        try:
            if pending is not None:  # außerhalb des except-Blocks: `handleError` fände sonst die Ausnahme als Kontext
                _log_abort(pending, file_handlers)
        finally:
            try:
                teardown_logging()
            finally:
                if old_umask is not None:
                    os.umask(old_umask)
        findings = scan_findings([out], secrets, fragment_secrets=fragment_secrets, mark=args.live)  # Rang über allen anderen Exit-Codes (12.10), auch nach einer Ausnahme
    except BaseException:  # noqa: BLE001 — ein Scan, der nicht lief (auch Strg+C), gilt als Fund (fail closed)
        print(SCAN_FAILED_TEXT, file=sys.stderr)
        if pending is not None:
            print(ABORTED_ALSO_TEXT.format(name=type(pending).__name__), file=sys.stderr)
        return EXIT_SECRET
    for kind, text in (("secret", SECRET_FOUND_TEXT), ("unreadable", UNCHECKABLE_TEXT), ("link", LINK_TEXT)):
        names = [str(f.path.relative_to(out)) for f in findings if f.kind == kind]
        if names:
            print(text.format(files=", ".join(names)), file=sys.stderr)
    if findings:
        if pending is not None:
            print(ABORTED_ALSO_TEXT.format(name=type(pending).__name__), file=sys.stderr)
        return EXIT_SECRET
    if pending is not None:  # nie `raise pending`: Ausnahmetext und Traceback können ein Secret tragen
        print(RUN_ABORTED_TEXT.format(name=type(pending).__name__), file=sys.stderr)
        if result is not None and result.cost_aborted:  # der Kostenabbruch bleibt sichtbar
            print(COST_ABORT_TEXT, file=sys.stderr)
        return EXIT_EXCEPTION
    assert result is not None
    print(f"Bericht: {out / 'report.md'}")
    if result.cost_aborted:
        print(COST_ABORT_TEXT, file=sys.stderr)
        return EXIT_COST
    if result.hard_failures:
        return EXIT_HARD
    if result.aborted:
        return EXIT_ABORTED
    return EXIT_INVALID if result.invalid else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
