"""Abgleich der Kosten eines Laufs mit Trace und Kostenbuch (L-28), gemeinsam für Runner (`eval/run_scenarios.py`) und CLI."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from scout_research.agent.spend import Booking, SpendBudget

COST_TOLERANCE = 1e-9
"""Toleranz des Kostenabgleichs (L-28): nur Gleitkomma-Rauschen, kein Spielraum für Abweichungen."""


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


def book_numbers(budget: SpendBudget, before: Any, booking_start: int, token_start: int) -> dict[str, Any]:
    """Liest das Buch nach dem Lauf und bildet die Änderungen gegenüber dem Stand davor (`before`, vor dem Lauf
    gelesen). Unlesbar nach dem Lauf, oder davor unlesbar, obwohl der Lauf gebucht hat: `book_checked` ohne Werte."""
    after = budget.book_state()
    start = token_start
    if before is None and not budget.tokens[start:] and not budget.bookings[booking_start:]:
        # Das Buch war schon vor dem Lauf unlesbar und der Lauf hat nichts vorgemerkt und nichts gebucht: Der Satz bricht ohnehin über
        # `budget_ledger` ab (Exit 4). Das ist kein Kostenbefund; ein Befund hier gäbe Exit 7 für einen bekannten, erklärten Zustand.
        return {}
    if before is None or after is None:
        return {"book_checked": True}
    mine = set(budget.tokens[start:])
    deltas = {d: after.days.get(d, 0.0) - before.days.get(d, 0.0) for d in {*before.days, *after.days}}
    return {"book_delta": after.total - before.total, "day_deltas": deltas, "open_in_book": len(mine & after.open_tokens)}


def book_only_reconciliation(budget: SpendBudget, before: Any, booking_start: int, token_start: int) -> str | None:
    """Der Abgleich ohne verwertbaren Trace (Ausnahme im Lauf, kein Trace, ungültiges Verdikt; M-1): keine offene Vormerkung des
    Laufs, und das Buch hat genau die Beträge der Buchungen des Laufs aufgenommen."""
    if budget.open_reservations:
        return f"Kostenabgleich: {budget.open_reservations} offene Vormerkungen des Laufs"
    mine = budget.bookings[booking_start:]
    numbers = book_numbers(budget, before, booking_start, token_start)
    return _book_check(sum(b.charged for b in mine), "der Buchungen des Laufs", numbers.get("open_in_book", 0),
                       numbers.get("book_delta"), numbers.get("day_deltas"), _expected_days(mine), numbers.get("book_checked", False))
