"""L2 — Quality Checks (Foundation Doc 2.3, 11, Tool `run_quality_checks`).

Jede Warnung ist ein Hinweis für den Menschen, kein Abbruchgrund — das Peer-Set-Gate
(Foundation Doc 6.2) bleibt der einzige harte Kontrollpunkt. Reine Funktionen.
"""

from __future__ import annotations

import statistics as stats
from datetime import date

from scout_research.domain.metrics import (
    CASH_CONCEPTS,
    DEBT_LOWER_BOUND_CONCEPTS,
    LONG_TERM_DEBT_CURRENT_CONCEPTS,
    LONG_TERM_DEBT_NONCURRENT_CONCEPTS,
    LONG_TERM_DEBT_TOTAL_CONCEPTS,
    REVENUE_CONCEPTS,
    SHARES_OUTSTANDING_CONCEPTS,
)
from scout_research.domain.models import CompanyMetrics, CompanyMultiples, QualityWarning
from scout_research.domain.multiples import MULTIPLE_GETTERS, MULTIPLE_NAMES

MIN_DATAPOINTS_FOR_OUTLIER_CHECK = 4
"""IQR-Quartilsschätzung ist bei kleineren Samples zu instabil (D4, siehe Foundation Doc 13)."""

IQR_FENCE_MULTIPLIER = 1.5
"""Klassische Tukey-Fences (Q1 - 1.5*IQR, Q3 + 1.5*IQR)."""


def _company_ticker(metrics: CompanyMetrics) -> str:
    return metrics.market.ticker if metrics.market else (
        metrics.company.tickers[0] if metrics.company.tickers else metrics.company.cik
    )


def check_outliers(peer_multiples: list[CompanyMultiples], multiple_name: str) -> list[QualityWarning]:
    """IQR-basierte Ausreißer-Erkennung (D4). Unter `MIN_DATAPOINTS_FOR_OUTLIER_CHECK`
    Werten wird kein IQR erzwungen, sondern eine Info-Warnung ausgegeben."""
    getter = MULTIPLE_GETTERS[multiple_name]
    values_by_ticker = [(m.company_ticker, getter(m)) for m in peer_multiples if getter(m) is not None]

    if not values_by_ticker:
        return []

    if len(values_by_ticker) < MIN_DATAPOINTS_FOR_OUTLIER_CHECK:
        return [
            QualityWarning(
                severity="info",
                company="Peer-Set",
                message=(
                    f"Nur {len(values_by_ticker)} Datenpunkt(e) für {multiple_name} verfügbar — "
                    f"zu wenige für eine verlässliche Ausreißer-Erkennung "
                    f"(mindestens {MIN_DATAPOINTS_FOR_OUTLIER_CHECK} nötig)."
                ),
                affected_field=multiple_name,
                kind="too_few_datapoints",
                params={"multiple": multiple_name, "count": len(values_by_ticker),
                        "minimum": MIN_DATAPOINTS_FOR_OUTLIER_CHECK},
            )
        ]

    values = [v for _, v in values_by_ticker]
    q1, _, q3 = stats.quantiles(sorted(values), n=4, method="inclusive")
    iqr = q3 - q1
    lower_fence = q1 - IQR_FENCE_MULTIPLIER * iqr
    upper_fence = q3 + IQR_FENCE_MULTIPLIER * iqr

    warnings: list[QualityWarning] = []
    for ticker, value in values_by_ticker:
        if value < lower_fence or value > upper_fence:
            warnings.append(
                QualityWarning(
                    severity="warning",
                    company=ticker,
                    message=(
                        f"{multiple_name}={value:.2f} liegt außerhalb der erwarteten Spannbreite "
                        f"[{lower_fence:.2f}, {upper_fence:.2f}] (IQR-Methode über das Peer-Set)."
                    ),
                    affected_field=multiple_name,
                    kind="outlier",
                    params={"multiple": multiple_name, "direction": "below" if value < lower_fence else "above",
                            "value": value, "lower_fence": lower_fence, "upper_fence": upper_fence},
                )
            )
    return warnings


PERIOD_TOLERANCE_DAYS = 14
"""Zwei Geschäftsjahresenden gelten als periodengleich, wenn ihr über ganze Jahre gefalteter Abstand höchstens
so groß ist. Fängt 52/53-Wochen-Jahre (31.01. gegen 01.02.) und Monatsgrenzen ab (D3, Sean 2026-10-08)."""

STALE_PERIOD_DAYS = 300
"""Liegt das Periodenende eines Peers mindestens so viele Tage vor dem des Ziels, ist sein jüngstes 10-K
ein Geschäftsjahr älter (das Peer-10-K des Zieljahres ist noch nicht eingereicht oder fehlt)."""


def folded_offset_days(a: date, b: date) -> int:
    """Abstand `a − b` in Tagen, auf ein Jahr (365 Tage) gefaltet, im Bereich −182..+182. Ganze Jahre
    fallen heraus: 31.01.2026 gegen 01.02.2025 ergibt −1, nicht 364."""
    offset = (a - b).days % 365
    return offset if offset <= 182 else offset - 365


def check_fiscal_year_mismatch(
    target: CompanyMetrics, peers: list[CompanyMetrics]
) -> list[QualityWarning]:
    """Warnt bei Peers, deren Geschäftsjahresende nicht zu dem des Ziels passt (gefalteter Abstand über
    `PERIOD_TOLERANCE_DAYS`) — die Kennzahlen sind dann nicht periodengleich (Foundation Doc 6.3 Beispiel:
    Autodesk). Nur eine Warnung, kein Ausschluss."""
    target_end = date.fromisoformat(target.period_end)
    warnings: list[QualityWarning] = []

    for peer in peers:
        offset = folded_offset_days(date.fromisoformat(peer.period_end), target_end)
        if abs(offset) <= PERIOD_TOLERANCE_DAYS:
            continue
        warnings.append(
            QualityWarning(
                severity="warning",
                company=_company_ticker(peer),
                message=(
                    f"Fiskaljahresende weicht ab: {peer.company.name} berichtet zum "
                    f"{peer.period_end}, Ziel zum {target.period_end} (Abstand {offset:+d} Tage, über Jahre "
                    f"gefaltet; Toleranz ±{PERIOD_TOLERANCE_DAYS}) — Kennzahlen sind nicht periodengleich."
                ),
                affected_field="period_end",
                kind="fiscal_year_mismatch",
                params={"peer_period_end": peer.period_end, "target_period_end": target.period_end,
                        "offset_days": offset, "tolerance_days": PERIOD_TOLERANCE_DAYS},
            )
        )
    return warnings


def check_stale_period(target: CompanyMetrics, peers: list[CompanyMetrics]) -> list[QualityWarning]:
    """Warnt bei Peers, deren jüngstes 10-K mindestens `STALE_PERIOD_DAYS` Tage vor dem des Ziels endet —
    auch bei gleichem Monat (ein Jahr altes Peer-10-K). Nur eine Warnung, kein Ausschluss."""
    target_end = date.fromisoformat(target.period_end)
    warnings: list[QualityWarning] = []

    for peer in peers:
        gap = (target_end - date.fromisoformat(peer.period_end)).days
        if gap < STALE_PERIOD_DAYS:
            continue
        warnings.append(
            QualityWarning(
                severity="warning",
                company=_company_ticker(peer),
                message=(
                    f"Veraltetes 10-K: das jüngste 10-K von {peer.company.name} endet zum {peer.period_end}, "
                    f"{gap} Tage vor dem Periodenende des Ziels ({target.period_end}) — der Peer wird mit einer "
                    f"älteren Periode verglichen."
                ),
                affected_field="period_end",
                kind="stale_period",
                params={"peer_period_end": peer.period_end, "target_period_end": target.period_end,
                        "gap_days": gap},
            )
        )
    return warnings


def check_missing_data(metrics: CompanyMetrics) -> list[QualityWarning]:
    """Flaggt fehlende Kernfelder für ein Unternehmen. `market` fehlt am schwersten
    (blockiert alle EV-Multiples und P/E), daher `warning`; einzelne Kennzahlen nur `info`."""
    ticker = _company_ticker(metrics)
    field_severity = {
        "revenue": "warning",
        "market": "warning",
        "ebit": "info",
        "ebitda": "info",
        "net_income": "info",
        "total_debt": "info",
        "cash": "info",
    }

    warnings: list[QualityWarning] = []
    for field_name, severity in field_severity.items():
        if getattr(metrics, field_name) is None:
            warnings.append(
                QualityWarning(
                    severity=severity,  # type: ignore[arg-type]
                    company=ticker,
                    message=f"{field_name} für {metrics.company.name} nicht verfügbar.",
                    affected_field=field_name,
                    kind="missing_data",
                    params={"field": field_name},
                )
            )
    return warnings


def unassigned_borrowings_concept(metrics: CompanyMetrics) -> str | None:
    """Konzept der Summe, wenn die Untergrenze aus nicht zugeordneten `ShortTermBorrowings` oder `DebtCurrent` folgt (O-68),
    sonst `None`. Erkennbar am Konzept: Eine Summe über die langfristige Schuld trägt sonst nie das Flag."""
    if not metrics.total_debt_is_lower_bound:
        return None
    noncurrent_sum = f"{LONG_TERM_DEBT_NONCURRENT_CONCEPTS[0]}+{LONG_TERM_DEBT_CURRENT_CONCEPTS[0]}"
    return next(
        (
            f.concept
            for f in metrics.source_facts
            if f.concept.split("+")[0] in LONG_TERM_DEBT_TOTAL_CONCEPTS or f.concept.startswith(noncurrent_sum)
        ),
        None,
    )


def check_debt_lower_bound(metrics: CompanyMetrics) -> list[QualityWarning]:
    """`total_debt` ist nur eine Untergrenze: Entweder schließt das Konzept den kurzfristigen Anteil
    laut Definition aus und dieser ist nicht gemeldet (D10), oder gemeldete `ShortTermBorrowings` oder
    `DebtCurrent` sind nicht eindeutig zugeordnet (O-68). Severity `warning`."""
    if not metrics.total_debt_is_lower_bound:
        return []

    borrowings_concept = unassigned_borrowings_concept(metrics)
    concept = borrowings_concept or next(
        (f.concept for f in metrics.source_facts if f.concept in DEBT_LOWER_BOUND_CONCEPTS),
        "ein Konzept ohne kurzfristigen Anteil",
    )
    consequence = (
        "Enterprise Value und EV/Revenue, EV/EBITDA, EV/EBIT sind damit ebenfalls möglicherweise unvollständig"
        if metrics.enterprise_value is not None
        else "Ein daraus berechneter Enterprise Value und die EV-Multiples wären ebenfalls möglicherweise unvollständig "
        "(hier mangels Marktdaten nicht berechnet)"
    )
    cause = (
        f"gemeldete kurzfristige Schuld (ShortTermBorrowings oder DebtCurrent, ggf. Commercial Paper) ist nicht eindeutig "
        f"zugeordnet und möglicherweise nicht in {concept} enthalten"
        if borrowings_concept
        else f"{concept} schließt laut Definition den kurzfristigen Anteil aus und dieser ist für die "
        f"Periode nicht gemeldet"
    )
    params = {"concept": concept, "ev_available": metrics.enterprise_value is not None}
    if borrowings_concept:
        params["cause"] = "short_term_borrowings"
    return [
        QualityWarning(
            severity="warning",
            company=_company_ticker(metrics),
            message=(
                f"total_debt ist eine Untergrenze: {cause} — die Gesamtschuld ist nicht ermittelbar und kann Leasing enthalten. "
                f"{consequence}; P/E ist nicht betroffen."
            ),
            affected_field="total_debt",
            kind="debt_lower_bound",
            params=params,
        )
    ]


def source_caveat_flags(metrics: CompanyMetrics) -> dict[str, str]:
    """Kennzahl -> Flag für Werte mit Vorbehalt aus der Herkunft; Grundlage für die Warnungen und `get_financials`."""
    revenue = next((f for f in metrics.source_facts if f.concept in REVENUE_CONCEPTS), None)
    shares = next((f for f in metrics.source_facts if f.concept in SHARES_OUTSTANDING_CONCEPTS), None)
    flags: dict[str, str] = {}
    if revenue and shares and shares.accession_number != revenue.accession_number:
        flags["shares_outstanding"] = "from_later_report"
    if revenue and metrics.differing_revenue:
        flags["revenue"] = "other_revenue_concept_differs"
    if any(f.concept == CASH_CONCEPTS[1] for f in metrics.source_facts):
        flags["cash"] = "includes_restricted_cash"
    return flags


def check_source_caveats(metrics: CompanyMetrics) -> list[QualityWarning]:
    """Hinweise aus der Herkunft der Werte: Aktienzahl aus jüngerem Bericht, abweichende Umsatzkonzepte,
    Cash mit gebundenen Mitteln, jüngeres Rumpfjahr. Kein Wert wird geändert."""
    ticker = _company_ticker(metrics)
    revenue = next((f for f in metrics.source_facts if f.concept in REVENUE_CONCEPTS), None)
    shares = next((f for f in metrics.source_facts if f.concept in SHARES_OUTSTANDING_CONCEPTS), None)
    flags = source_caveat_flags(metrics)
    warnings: list[QualityWarning] = []

    def warn(kind: str, affected_field: str, message: str) -> None:
        warnings.append(QualityWarning(
            severity="warning", company=ticker, message=message, affected_field=affected_field, kind=kind,
        ))

    if "shares_outstanding" in flags:
        warn("shares_updated", "shares_outstanding",
             f"Die Aktienzahl stammt aus dem {shares.form_type} vom {shares.filed_date} statt aus dem 10-K, weil sie "
             f"stark abweicht (z. B. Aktiensplit); Marktkapitalisierung bitte prüfen.")
    other = metrics.differing_revenue
    if "revenue" in flags:
        warn("revenue_concepts_differ", "revenue",
             f"Mehrere Umsatzkonzepte mit verschiedenen Werten: verwendet {revenue.concept} = {revenue.value:,.0f}, "
             f"daneben {other.concept} = {other.value:,.0f}; der verwendete Umsatz kann vom Gesamtumsatz abweichen.")
    if "cash" in flags:
        warn("cash_includes_restricted", "cash", "Cash enthält gebundene Mittel; EV kann zu niedrig sein.")
    if metrics.newer_short_period:
        warn("newer_short_period", "period_end",
             "Der jüngste Jahresbericht deckt kein volles Geschäftsjahr ab; gezeigt wird das letzte volle Jahr mit "
             "heutigem Kurs.")
    return warnings


def run_quality_checks(
    target: CompanyMetrics,
    peers: list[CompanyMetrics],
    peer_multiples: list[CompanyMultiples],
) -> list[QualityWarning]:
    """Orchestriert alle Checks (Foundation Doc 7.3, Tool `run_quality_checks`)."""
    warnings: list[QualityWarning] = []
    warnings += check_fiscal_year_mismatch(target, peers)
    warnings += check_stale_period(target, peers)
    warnings += check_missing_data(target)
    warnings += check_debt_lower_bound(target)
    warnings += check_source_caveats(target)
    for peer in peers:
        warnings += check_missing_data(peer)
        warnings += check_debt_lower_bound(peer)
        warnings += check_source_caveats(peer)
    for multiple_name in MULTIPLE_NAMES:
        warnings += check_outliers(peer_multiples, multiple_name)
    return warnings
