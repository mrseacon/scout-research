"""TA-6a: Quellenliste für den Export. Jede Zahl hat genau eine Quelle oder einen sichtbaren Fehlgrund."""

from __future__ import annotations

import math
import statistics

import pytest

from scout_research.data.edgar_client import CompanyMetadata
from scout_research.data.market_provider import PriceQuote
from scout_research.demo.world import COMPANIES, PRICE_DATE, company_facts
from scout_research.domain.comps import build_comps_table
from scout_research.domain.metrics import build_company_metrics
from scout_research.export.sources import METRICS, ProvenanceError, build_source_index
from scout_research.tools.session import StoredTable

TARGET, PEER = COMPANIES[0].cik, COMPANIES[1].cik
MULTIPLES = ("ev_revenue", "ev_ebitda", "ev_ebit", "pe")
STATS = ("min", "median", "mean", "max")


def _stored(changes: dict | None = None, no_price: set[str] = frozenset()) -> StoredTable:
    """`changes`: CIK → Funktion, die die us-gaap-Fakten der Demo-Firma verändert."""
    metrics = []
    for c in COMPANIES:
        facts = company_facts(c)
        (changes or {}).get(c.cik, lambda _: None)(facts["facts"]["us-gaap"])
        meta = CompanyMetadata(cik=c.cik, name=c.name, sic_code="9999", sic_description="Demo",
                               fiscal_year_end="1231", tickers=[c.ticker], exchanges=[])
        quote = None if c.cik in no_price else PriceQuote(ticker=c.ticker, price=c.price, as_of_date=PRICE_DATE, source="demo")
        metrics.append(build_company_metrics(c.cik, meta, facts, quote))
    table = build_comps_table(metrics[0], metrics[1:])
    rows = [{"cik": c.cik, "ticker": c.ticker} for c in COMPANIES]
    return StoredTable("ct_1", "ps_1", table, [], [], {"target": rows[0], "peers": rows[1:]})


def _split_debt(gaap: dict) -> None:
    entry = gaap.pop("LongTermDebt")["units"]["USD"][0]
    gaap["LongTermDebtNoncurrent"] = {"units": {"USD": [{**entry, "val": 1.5e9}]}}
    gaap["DebtCurrent"] = {"units": {"USD": [{**entry, "val": 0.5e9}]}}


def _lower_bound(gaap: dict) -> None:
    gaap["LongTermDebtNoncurrent"] = gaap.pop("LongTermDebt")


def _assert_complete(index) -> None:
    keys = [(c.cik, m) for c in COMPANIES for m in METRICS]
    keys += [(None, f"{m}.{s}") for m in MULTIPLES for s in STATS]
    for cik, metric in keys:
        found = sum(e.cik == cik and e.metric == metric for e in index.entries)
        gaps = sum(m.cik == cik and m.metric == metric for m in index.missing)
        assert found + gaps == 1, (cik, metric, found, gaps)
        assert (index.entry(cik, metric) is None) == bool(index.missing_reason(cik, metric))


def _recompute(entry, values: list[float]) -> float:
    ops = {
        "sum": lambda v: sum(v), "product": lambda v: v[0] * v[1], "ev": lambda v: v[0] + v[1] - v[2],
        "ratio": lambda v: v[0] / v[1], "growth": lambda v: (v[0] - v[1]) / v[1],
        "min": min, "max": max, "mean": statistics.mean, "median": statistics.median,
    }
    return ops[entry.operation](values)


def test_every_metric_and_statistic_has_exactly_one_entry_or_one_reason() -> None:
    _assert_complete(build_source_index(_stored()))
    _assert_complete(build_source_index(_stored({TARGET: _split_debt, PEER: _lower_bound}, no_price={PEER})))


def test_derived_values_follow_from_earlier_inputs_and_ids_are_stable() -> None:
    stored = _stored({TARGET: _split_debt})
    index = build_source_index(stored)
    assert [e.id for e in index.entries] == [f"Q{i}" for i in range(1, len(index.entries) + 1)]
    derived = [e for e in index.entries if e.kind == "derived"]
    assert {e.operation for e in derived} == {"sum", "product", "ev", "ratio", "growth", *STATS}
    for entry in derived:
        assert all(int(i[1:]) < int(entry.id[1:]) for i in entry.inputs)  # nur frühere: keine Zyklen
        assert math.isclose(_recompute(entry, [index.by_id(i).value for i in entry.inputs]), entry.value, rel_tol=1e-9)
    assert build_source_index(stored) == index
    assert index.entry(TARGET, "price").kind == "market"
    assert (index.entry(TARGET, "price").provider, index.entry(TARGET, "price").price_date) == ("demo", PRICE_DATE)
    median = index.statistic("pe", "median")
    assert median.inputs == tuple(index.entry(c.cik, "pe").id for c in COMPANIES[1:])


def test_reported_entries_carry_filing_and_sec_address() -> None:
    index = build_source_index(_stored())
    for entry in (e for e in index.entries if e.kind == "reported"):
        assert entry.cik and entry.fact.accession_number and entry.fact.concept and entry.fact.period_end
        assert entry.url
    revenue = index.entry(TARGET, "revenue")
    assert (revenue.ticker, revenue.value, revenue.unit) == ("ZZNV", 12.0e9, "USD")
    assert revenue.url == "https://www.sec.gov/Archives/edgar/data/9000001/000900000126000001/"


def test_composite_debt_lists_components_and_lower_bound_reaches_ev_but_not_pe() -> None:
    index = build_source_index(_stored({TARGET: _split_debt, PEER: _lower_bound}))
    debt = index.entry(TARGET, "total_debt")
    parts = [index.by_id(i) for i in debt.inputs]
    assert (debt.kind, debt.operation, debt.value) == ("derived", "sum", 2.0e9)
    assert [(p.kind, p.fact.concept, p.value) for p in parts] == [
        ("reported", "LongTermDebtNoncurrent", 1.5e9), ("reported", "DebtCurrent", 0.5e9)]
    for metric in ("total_debt", "enterprise_value", "ev_revenue", "ev_ebitda", "ev_ebit"):
        assert "lower_bound" in index.entry(PEER, metric).flags, metric
        assert "lower_bound" not in index.entry(TARGET, metric).flags, metric
    for metric in ("ev_revenue", "ev_ebitda", "ev_ebit"):
        assert "lower_bound" in index.statistic(metric, "median").flags
    assert "lower_bound" not in index.entry(PEER, "pe").flags
    assert "lower_bound" not in index.statistic("pe", "median").flags
    assert index.entry(PEER, "ebitda").flags == ("approximated",)


def test_growth_uses_the_previous_year_filing_or_says_why_not() -> None:
    def no_previous(gaap: dict) -> None:
        units = gaap["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]
        units["USD"] = units["USD"][1:]

    index = build_source_index(_stored({PEER: no_previous}))
    previous = index.entry(TARGET, "previous_revenue")
    assert (previous.fact.accession_number, previous.fact.period_end) == ("0009000001-25-000001", "2024-12-31")
    assert index.entry(TARGET, "revenue_yoy").inputs == (index.entry(TARGET, "revenue").id, previous.id)
    assert index.entry(PEER, "revenue_yoy") is None
    assert "Vorjahr" in index.missing_reason(PEER, "revenue_yoy")
    assert "Vorjahr" in index.missing_reason(PEER, "previous_revenue")


@pytest.mark.parametrize("tamper", [
    lambda t: t.target.source_facts.pop(0),  # Umsatz ohne Quelle
    lambda t: setattr(t.target, "enterprise_value", t.target.enterprise_value * 1.01),
    lambda t: setattr(t.target, "previous_revenue", None),
    lambda t: setattr(t.statistics[0], "median", t.statistics[0].median * 1.01),
    lambda t: setattr(t.target.source_facts[0], "accession_number", "../x"),
    # Bilanzsumme ohne Fakt: nichts leitet sich daraus ab, nur die Prüfung am Wert selbst greift
    lambda t: t.target.source_facts.remove(next(f for f in t.target.source_facts if f.concept == "Assets")),
    lambda t: setattr(t.statistics[0], "median", None),  # Peers haben Werte
])
def test_a_value_without_matching_source_fails_closed(tamper) -> None:
    stored = _stored()
    tamper(stored.table)
    with pytest.raises(ProvenanceError):
        build_source_index(stored)


def test_missing_price_cash_and_negative_income_have_reasons() -> None:
    def no_cash(gaap: dict) -> None:
        del gaap["CashAndCashEquivalentsAtCarryingValue"]

    def loss(gaap: dict) -> None:
        gaap["NetIncomeLoss"]["units"]["USD"][0]["val"] = -1.0e9

    third = COMPANIES[2].cik
    index = build_source_index(_stored({PEER: no_cash, third: loss}, no_price={TARGET}))
    for metric in ("price", "market_cap", "enterprise_value", "ev_revenue", "pe"):
        assert index.missing_reason(TARGET, metric), metric
    assert index.entry(TARGET, "shares_outstanding").value == 1.0e9  # ohne Kurs nicht fehlend
    assert "Kassenbestand" in index.missing_reason(PEER, "cash")
    assert "Cash" in index.missing_reason(PEER, "enterprise_value")
    assert "nicht positiv" in index.missing_reason(third, "pe")

    empty = build_source_index(_stored(no_price={c.cik for c in COMPANIES}))
    assert empty.statistic("pe", "median") is None
    assert empty.missing_reason(None, "pe.median")


def test_reasons_of_ratios_name_the_zero_case() -> None:
    from scout_research.export.sources import _REASONS

    for metric in ("ebit_margin", "net_margin", "previous_revenue", "revenue_yoy"):
        assert _REASONS[metric].endswith("fehlt oder ist null."), metric


def test_zero_revenue_leaves_the_margins_missing_with_the_reason() -> None:
    def zero_revenue(gaap: dict) -> None:
        gaap["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"][-1]["val"] = 0

    index = build_source_index(_stored({PEER: zero_revenue}))
    assert index.entry(PEER, "revenue").value == 0
    for metric in ("ebit_margin", "net_margin"):
        assert index.entry(PEER, metric) is None, metric
        reason = index.missing_reason(PEER, metric)
        assert "Umsatz fehlt oder ist null." in reason, (metric, reason)
    _assert_complete(index)
