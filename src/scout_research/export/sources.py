"""L3 — Gemeinsame Quellenliste für Excel- und HTML-Export (Foundation Doc 8.4, 8.6, 10).

Reine Funktion über `StoredTable`: Jede Zahl bekommt genau einen Eintrag mit Herkunft (gemeldet, Markt, abgeleitet),
jeder fehlende Wert genau einen Grund. Fail-closed: Ein Wert ohne auffindbare Quelle oder mit abweichender Nachrechnung
wirft `ProvenanceError`.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass

from scout_research.domain.metrics import DEPRECIATION_AMORTIZATION_CONCEPTS, SHARES_OUTSTANDING_CONCEPTS
from scout_research.domain.models import CompanyMetrics, CompanyMultiples, FinancialFact
from scout_research.domain.multiples import MULTIPLE_NAMES
from scout_research.tools.payloads import _METRIC_CHAINS, SHARES_AMBIGUOUS_REASON, UNAVAILABLE_REASONS, _find_fact, excluded_text, find_debt_fact
from scout_research.tools.session import StoredTable

METRICS = ("revenue", "previous_revenue", "revenue_yoy", "ebit", "d_and_a", "ebitda", "net_income", "ebit_margin",
           "net_margin", "total_assets", "total_debt", "cash", "price", "shares_outstanding", "market_cap",
           "enterprise_value", *MULTIPLE_NAMES)
STATISTIC_NAMES = ("min", "median", "mean", "max")

_OPERATIONS: dict[str, Callable[[list[float]], float]] = {
    "sum": sum,
    "product": math.prod,
    "ev": lambda v: v[0] + v[1] - v[2],
    "ratio": lambda v: v[0] / v[1],
    "growth": lambda v: (v[0] - v[1]) / v[1],
    "min": min,
    "median": statistics.median,
    "mean": statistics.mean,
    "max": max,
}

# Gründe, die es in payloads nicht gibt.
_REASONS = {
    **UNAVAILABLE_REASONS,
    "previous_revenue": "Vorjahresumsatz für ein Wachstum fehlt oder ist null.",
    "revenue_yoy": "Umsatzwachstum nicht berechenbar: Vorjahresumsatz fehlt oder ist null.",
    "d_and_a": "Im 10-K der Periode sind keine Abschreibungen (D&A) ausgewiesen.",
    "ebit_margin": "EBIT-Marge nicht berechenbar: EBIT oder Umsatz fehlt oder ist null.",
    "net_margin": "Nettomarge nicht berechenbar: Nettoergebnis oder Umsatz fehlt oder ist null.",
    "price": "Kein Kurs verwendet: Kurs oder Aktienanzahl fehlt.",
    "market_cap": "Marktkapitalisierung nicht verfügbar: Kurs oder Aktienanzahl fehlt.",
}


class ProvenanceError(Exception):
    """Ein Wert ist da, aber seine Herkunft nicht belegbar — dann wird nichts exportiert."""


@dataclass(frozen=True)
class SourceEntry:
    id: str
    cik: str | None
    """`None` bei Statistiken; deren `metric` ist `<multiple>.<statistik>`."""
    ticker: str | None
    metric: str
    kind: str
    """reported | market | derived"""
    value: float
    unit: str
    fact: FinancialFact | None = None
    url: str | None = None
    provider: str | None = None
    price_date: str | None = None
    inputs: tuple[str, ...] = ()
    operation: str | None = None
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class MissingEntry:
    cik: str | None
    ticker: str | None
    metric: str
    reason: str


@dataclass(frozen=True)
class SourceIndex:
    entries: tuple[SourceEntry, ...]
    missing: tuple[MissingEntry, ...]

    def entry(self, cik: str | None, metric: str) -> SourceEntry | None:
        return next((e for e in self.entries if e.cik == cik and e.metric == metric), None)

    def missing_reason(self, cik: str | None, metric: str) -> str | None:
        return next((m.reason for m in self.missing if m.cik == cik and m.metric == metric), None)

    def statistic(self, multiple: str, name: str) -> SourceEntry | None:
        return self.entry(None, f"{multiple}.{name}")

    def by_id(self, entry_id: str) -> SourceEntry:
        return next(e for e in self.entries if e.id == entry_id)


def _sec_url(fact: FinancialFact) -> str:
    """Nur aus geprüften Ziffern."""
    if not (re.fullmatch(r"[0-9]{1,10}", fact.cik)
            and re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", fact.accession_number)):
        raise ProvenanceError(f"CIK oder Accession ungültig: {fact.concept}")
    return f"https://www.sec.gov/Archives/edgar/data/{int(fact.cik)}/{fact.accession_number.replace('-', '')}/"


class _Builder:
    def __init__(self) -> None:
        self.entries: list[SourceEntry] = []
        self.missing: list[MissingEntry] = []

    def add(self, cik, ticker, metric, kind, value, unit, **extra) -> SourceEntry:
        entry = SourceEntry(f"Q{len(self.entries) + 1}", cik, ticker, metric, kind, value, unit, **extra)
        self.entries.append(entry)
        return entry

    def gap(self, cik, ticker, metric, reason) -> None:
        self.missing.append(MissingEntry(cik, ticker, metric, reason))

    def reported(self, cik, ticker, metric, fact, flags=()) -> SourceEntry:
        return self.add(cik, ticker, metric, "reported", fact.value, fact.unit, fact=fact, url=_sec_url(fact), flags=flags)

    def derived(self, cik, ticker, metric, value, unit, operation, inputs, flags=()) -> SourceEntry:
        """Nur mit vollständigen Eingaben, deren Nachrechnung genau diesen Wert ergibt."""
        if not inputs or any(i is None for i in inputs):
            raise ProvenanceError(f"{ticker} {metric}: Eingabe ohne Quelle")
        try:
            expected = _OPERATIONS[operation]([i.value for i in inputs])
        except ZeroDivisionError:
            raise ProvenanceError(f"{ticker} {metric}: Nenner ist null") from None
        if not math.isclose(expected, value, rel_tol=1e-9):
            raise ProvenanceError(f"{ticker} {metric}: Nachrechnung weicht ab")
        return self.add(cik, ticker, metric, "derived", value, unit, operation=operation,
                        inputs=tuple(i.id for i in inputs), flags=flags)

    def company(self, m: CompanyMetrics, mu: CompanyMultiples, ticker: str) -> dict[str, SourceEntry | None]:
        cik = m.company.cik
        done: dict[str, SourceEntry | None] = {}

        def missing(metric: str, reason: str | None = None) -> None:
            done[metric] = None
            self.gap(cik, ticker, metric, reason or _REASONS[metric])

        def reported(metric: str, value: float | None, fact: FinancialFact | None) -> None:
            if fact is not None:
                done[metric] = self.reported(cik, ticker, metric, fact)
            elif value is not None:
                raise ProvenanceError(f"{ticker} {metric}: Wert ohne Fakt")
            else:
                missing(metric)

        def derived(metric, value, unit, operation, names, flags=(), reason=None) -> None:
            if value is None:
                missing(metric, reason)
            else:
                done[metric] = self.derived(cik, ticker, metric, value, unit, operation,
                                            [done[n] for n in names], flags)

        def lower(flag: bool) -> tuple[str, ...]:
            return ("lower_bound",) if flag else ()

        def chain(metric: str, value: float | None) -> None:
            reported(metric, value, _find_fact(m.source_facts, _METRIC_CHAINS[metric], value))

        def first(concepts: list[str]) -> FinancialFact | None:
            return next((f for f in m.source_facts if f.concept in concepts), None)

        chain("revenue", m.revenue)
        reported("previous_revenue", None, m.previous_revenue)
        derived("revenue_yoy", m.growth_rates.get("revenue_yoy"), "ratio", "growth", ("revenue", "previous_revenue"))
        chain("ebit", m.ebit)
        reported("d_and_a", None, first(DEPRECIATION_AMORTIZATION_CONCEPTS))
        derived("ebitda", m.ebitda, "USD", "sum", ("ebit", "d_and_a"), ("approximated",))
        chain("net_income", m.net_income)
        derived("ebit_margin", m.margins.get("ebit_margin"), "ratio", "ratio", ("ebit", "revenue"))
        derived("net_margin", m.margins.get("net_margin"), "ratio", "ratio", ("net_income", "revenue"))
        chain("total_assets", m.total_assets)

        debt = None if m.total_debt is None else find_debt_fact(m)
        bound = lower(m.total_debt_is_lower_bound)
        if debt is not None and debt.components:
            parts = [self.reported(cik, ticker, f"total_debt:{p.concept}", p) for p in debt.components]
            done["total_debt"] = self.derived(cik, ticker, "total_debt", m.total_debt, "USD", "sum", parts, bound)
        elif debt is not None:
            done["total_debt"] = self.reported(cik, ticker, "total_debt", debt, bound)
        else:
            reported("total_debt", m.total_debt, None)
        chain("cash", m.cash)

        if m.market is None:
            missing("price", excluded_text("price", "historical_period") if m.is_historical else None)
        else:
            done["price"] = self.add(cik, ticker, "price", "market", m.market.price, "USD/share",
                                     provider=m.market.source, price_date=m.market.as_of_date)
        if m.shares_ambiguous:
            missing("shares_outstanding", SHARES_AMBIGUOUS_REASON)
        else:
            reported("shares_outstanding", None, first(SHARES_OUTSTANDING_CONCEPTS))
        derived("market_cap", m.market.market_cap if m.market else None, "USD", "product",
                ("price", "shares_outstanding"))
        derived("enterprise_value", m.enterprise_value, "USD", "ev", ("market_cap", "total_debt", "cash"),
                lower(m.enterprise_value_is_lower_bound),
                excluded_text("ev_revenue", mu.excluded_codes.get("ev_revenue", "default"))
                if m.enterprise_value is None else None)

        for name, numerator, denominator in (("ev_revenue", "enterprise_value", "revenue"),
                                             ("ev_ebitda", "enterprise_value", "ebitda"),
                                             ("ev_ebit", "enterprise_value", "ebit"),
                                             ("pe", "market_cap", "net_income")):
            value = getattr(mu, name)
            derived(name, value, "x", "ratio", (numerator, denominator),
                    lower(name != "pe" and mu.ev_multiples_are_lower_bound),
                    excluded_text(name, mu.excluded_codes.get(name, "default")) if value is None else None)
        return done


def build_source_index(stored: StoredTable) -> SourceIndex:
    """Ziel zuerst, dann die Peers in Tabellenreihenfolge, dann die Statistik über die Peers."""
    table = stored.table
    tickers = {row["cik"]: row["ticker"] for row in (stored.compact["target"], *stored.compact["peers"])}
    builder = _Builder()
    done = [builder.company(m, mu, tickers[m.company.cik])
            for m, mu in zip((table.target, *table.peers), (table.target_multiples, *table.peer_multiples), strict=True)]
    for stat in table.statistics:
        inputs = [d[stat.multiple_name] for d in done[1:] if d[stat.multiple_name] is not None]
        flags = ("lower_bound",) if stat.lower_bound_tickers else ()
        for name in STATISTIC_NAMES:
            key, value = f"{stat.multiple_name}.{name}", getattr(stat, name)
            if value is not None:
                builder.derived(None, None, key, value, "x", name, inputs, flags)
            elif inputs:
                raise ProvenanceError(f"{key}: Statistik fehlt trotz Peer-Werten")
            else:
                builder.gap(None, None, key, "Keine Statistik: kein Peer hat für dieses Multiple einen Wert.")
    return SourceIndex(tuple(builder.entries), tuple(builder.missing))
