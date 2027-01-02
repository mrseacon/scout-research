"""Paket 9, TA-9a: fünf stille Zahlenfehler aus dem Komplettreview (Befunde 1 bis 5), je mit Nachweis."""

import json
import re
from datetime import date
from pathlib import Path

import pytest

from scout_research.data.market_provider import PriceQuote
from scout_research.domain.comps import build_comps_table
from scout_research.domain.metrics import (
    CASH_CONCEPTS,
    available_period_ends,
    build_company_metrics,
    extract_latest_annual_concept,
    extract_latest_annual_revenue,
    extract_total_debt,
    has_unassigned_short_term_borrowings,
)
from scout_research.domain.models import CompanyMetrics
from scout_research.domain.periods import PeriodNotAvailable, PeriodSelector
from scout_research.domain.quality import run_quality_checks
from scout_research.export.sources import build_source_index
from scout_research.tools import payloads
from scout_research.tools.commentary import _TEXTS, render_table
from scout_research.tools.session import HumanInput, StoredTable
from tests.unit.test_metrics_periods import ACCN, CIK, FY_END, entry, facts, metadata
from tests.unit.tool_world import NVDA_CIK, call, resolved, standard_world

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
QUOTE = PriceQuote(ticker="TST", price=10.0, as_of_date="2026-10-08", source="fake")
SHARES = "EntityCommonStockSharesOutstanding"
REV = "RevenueFromContractWithCustomerExcludingAssessedTax"
Q_ACCN = "0000000042-26-000002"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}_companyfacts_slim.json").read_text())


def _metrics(f: dict, period: PeriodSelector | None = None, cik: str = CIK) -> CompanyMetrics:
    return build_company_metrics(cik, metadata().model_copy(update={"cik": cik}), f, QUOTE, period)


def _kinds(m: CompanyMetrics) -> dict[str, object]:
    return {w.kind: w for w in run_quality_checks(m, [], [])}


# --- 1 Aktienzahl ------------------------------------------------------------------------------------------------


def _cover(val: float, accn: str = ACCN, end: str = "2026-02-20", filed: str = "2026-03-01", form: str = "10-K") -> dict:
    return {**entry(end, val, accn=accn, filed=filed), "form": form}


def _share_facts(*later: float, annual: float = 100, extra_us_gaap: dict | None = None) -> dict:
    return facts(
        {REV: [entry(FY_END, 500)], "LongTermDebt": [entry(FY_END, 50)], CASH_CONCEPTS[0]: [entry(FY_END, 20)],
         **(extra_us_gaap or {})},
        {SHARES: [_cover(annual), *(_cover(v, Q_ACCN, "2026-05-20", "2026-06-01", "10-Q") for v in later)]},
    )


def _nvda_before_october_2024() -> dict:
    f = _fixture("nvda")
    for concepts in f["facts"].values():
        for data in concepts.values():
            for unit, entries in data["units"].items():
                data["units"][unit] = [e for e in entries if e["filed"] <= "2024-09-15"]
    return f


def test_stock_split_after_the_10k_uses_the_newer_cover_count() -> None:
    m = _metrics(_nvda_before_october_2024(), cik=NVDA_CIK)
    assert m.market.shares_outstanding == pytest.approx(24.53e9, rel=1e-3)
    assert m.market.market_cap == pytest.approx(10.0 * m.market.shares_outstanding)
    assert m.enterprise_value == pytest.approx(m.market.market_cap + m.total_debt - m.cash)
    fact = next(f for f in m.source_facts if f.concept == SHARES)
    assert fact.form_type == "10-Q" and fact.accession_number != m.source_facts[0].accession_number
    warning = _kinds(m)["shares_updated"]
    assert (warning.severity, warning.affected_field) == ("warning", "shares_outstanding")


def test_market_data_tool_delivers_the_same_share_count() -> None:
    w = standard_world()
    w.facts[NVDA_CIK] = _nvda_before_october_2024()
    result = call(resolved(w), "get_market_data", ticker="NVDA")
    assert result["shares_outstanding_mio"] == pytest.approx(24530, rel=1e-3)
    assert result["shares_source"]["accession_number"] != extract_latest_annual_revenue(
        NVDA_CIK, w.facts[NVDA_CIK]).accession_number


@pytest.mark.parametrize("later,expected", [(119, 100), (120, 120), (10, 10), (84, 100)])
def test_newer_cover_count_only_replaces_on_a_strong_deviation(later: int, expected: int) -> None:
    m = _metrics(_share_facts(later))
    assert m.market.shares_outstanding == expected
    assert ("shares_updated" in _kinds(m)) == (expected != 100)


def test_historical_period_keeps_the_share_count_of_its_10k() -> None:
    older = "0000000042-25-000001"
    f = _share_facts(1000, extra_us_gaap={REV: [
        entry("2025-01-31", 400, accn=older, fy=2025, filed="2025-03-01"), entry(FY_END, 500)]})
    f["facts"]["dei"][SHARES]["units"]["shares"].append(_cover(90, older, "2025-02-20", "2025-03-01"))
    m = _metrics(f, PeriodSelector(period_end=date(2025, 1, 31)))
    assert [x.value for x in m.source_facts if x.concept == SHARES] == [90]
    assert "shares_updated" not in _kinds(m)


def test_ambiguous_newer_filing_gives_no_market_cap() -> None:
    m = _metrics(_share_facts(100, 1000))
    assert m.market is None and m.enterprise_value is None
    assert not any(x.concept == SHARES for x in m.source_facts)
    entry_ = payloads.metric_entry(m, "shares_outstanding")
    assert "widersprüchlich" in entry_["unavailable_reason"]


def test_ambiguous_but_close_values_keep_the_10k() -> None:
    assert _metrics(_share_facts(101, 102)).market.shares_outstanding == 100


def test_source_sheet_shows_the_accession_of_the_used_share_fact() -> None:
    target = _metrics(_nvda_before_october_2024(), cik=NVDA_CIK)
    peer = _metrics(_share_facts(100))
    stored = StoredTable(
        id="T1", peer_set_id="P1", table=build_comps_table(target, [peer]), skipped_peers=[], warnings=[],
        compact={"target": {"cik": NVDA_CIK, "ticker": "NVDA"}, "peers": [{"cik": CIK, "ticker": "TST"}]},
    )
    used = build_source_index(stored).entry(NVDA_CIK, "shares_outstanding")
    assert used.fact.form_type == "10-Q"
    assert used.fact.accession_number == next(x for x in target.source_facts if x.concept == SHARES).accession_number


# --- 2 Umsatzkonzepte --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,end,warned", [
    ("pfe", date(2023, 12, 31), True), ("wmt", None, True), ("cvx", None, True), ("aapl", None, False),
])
def test_differing_revenue_concepts_are_warned(name: str, end: date | None, warned: bool) -> None:
    m = _metrics(_fixture(name), None if end is None else PeriodSelector(period_end=end))
    kinds = _kinds(m)
    assert ("revenue_concepts_differ" in kinds) == warned
    if warned:
        w = kinds["revenue_concepts_differ"]
        assert (w.severity, w.affected_field) == ("warning", "revenue")
        assert m.differing_revenue.concept in w.message and m.source_facts[0].concept in w.message
        assert m.revenue == m.source_facts[0].value


# --- 3 Periodendauer ---------------------------------------------------------------------------------------------


def test_a_quarter_is_not_a_fiscal_year() -> None:
    with pytest.raises(PeriodNotAvailable):
        _metrics(_fixture("aapl"), PeriodSelector(period_end=date(2020, 6, 27)))


@pytest.mark.parametrize("name", ["aapl", "wmt"])
def test_available_period_ends_are_a_year_apart(name: str) -> None:
    ends = [date.fromisoformat(e) for e in available_period_ends(_fixture(name))]
    assert all(350 <= (a - b).days <= 380 for a, b in zip(ends, ends[1:]))


@pytest.mark.parametrize("name,end,revenue", [
    ("aapl", "2025-09-27", 416161e6), ("adsk", "2026-01-31", 7206e6), ("cat", "2025-12-31", 67589e6),
    ("cdns", "2025-12-31", 5296759e3), ("cvx", "2025-12-31", 184432e6), ("msft", "2026-06-30", 331839e6),
    ("nvda", "2026-01-25", 215938e6), ("pfe", "2025-12-31", 62579e6), ("wmt", "2026-01-31", 706413e6),
])
def test_latest_annual_values_are_unchanged(name: str, end: str, revenue: float) -> None:
    fact = extract_latest_annual_revenue(CIK, _fixture(name))
    assert (fact.period_end, fact.value) == (end, revenue)


def test_balance_entries_without_start_and_broken_dates_are_not_filtered() -> None:
    f = facts({"Assets": [entry(FY_END, 7)], REV: [entry("kaputt", 5, start="2025-02-01")]})
    assert extract_latest_annual_concept(CIK, f, ["Assets"]).value == 7
    with pytest.raises(ValueError):
        available_period_ends(f)


# --- 4 DebtCurrent ohne LongTermDebtNoncurrent -------------------------------------------------------------------


@pytest.mark.parametrize("current_ltd,flag", [(None, True), (40, False), (10, True)])
def test_unexplained_debt_current_makes_the_total_a_lower_bound(current_ltd: int | None, flag: bool) -> None:
    us_gaap = {"LongTermDebt": [entry(FY_END, 100)], "DebtCurrent": [entry(FY_END, 40)]}
    if current_ltd is not None:
        us_gaap["LongTermDebtCurrent"] = [entry(FY_END, current_ltd)]
    f = facts(us_gaap)
    assert extract_total_debt(CIK, f, FY_END).value == 100
    assert has_unassigned_short_term_borrowings(CIK, f, FY_END) is flag


def test_debt_current_warning_names_the_concept() -> None:
    m = _metrics(facts({REV: [entry(FY_END, 500)], "LongTermDebt": [entry(FY_END, 100)], "DebtCurrent": [entry(FY_END, 40)]}))
    w = _kinds(m)["debt_lower_bound"]
    assert "DebtCurrent" in w.message
    for lang in ("de", "en"):
        assert "DebtCurrent" in payloads.warning_text(w.kind, w.params, lang)


# --- 5 Cash-Rückfall ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,warned", [("cvx", True), ("aapl", False)])
def test_cash_including_restricted_funds_is_warned(name: str, warned: bool) -> None:
    m = _metrics(_fixture(name))
    kinds = _kinds(m)
    assert ("cash_includes_restricted" in kinds) == warned
    if warned:
        w = kinds["cash_includes_restricted"]
        assert (w.severity, w.affected_field) == ("warning", "cash")


@pytest.mark.parametrize("lang", ["de", "en"])
@pytest.mark.parametrize("kind", ["shares_updated", "revenue_concepts_differ", "cash_includes_restricted", "newer_short_period"])
def test_new_warning_texts_exist_without_digits(kind: str, lang: str) -> None:
    text = payloads.warning_text(kind, {}, lang)
    assert text != payloads._WARNING_TEMPLATES[lang]["other"] and not any(c.isnumeric() for c in text)


# --- 6 Wortlaut der Untergrenze (TA-9b) --------------------------------------------------------------------------


def test_nothing_claims_that_the_true_value_is_higher() -> None:
    root = Path(__file__).resolve().parents[2]
    files = [p for d in ("src", "eval/prompt_variants") for p in (root / d).rglob("*") if p.suffix in (".py", ".md")]
    offenders = [p.name for p in files
                 if re.search(r"wahrer wert|wahre wert|true value higher", p.read_text(encoding="utf-8"), re.I)]
    assert offenders == []


@pytest.mark.parametrize("lang,leases,too_low", [("de", "Leasing", "zu niedrig"), ("en", "leases", "too low")])
def test_lower_bound_texts_name_leases_instead_of_claiming_a_direction(lang: str, leases: str, too_low: str) -> None:
    for available in (True, False):
        text = payloads.warning_text("debt_lower_bound", {"ev_available": available}, lang)
        assert leases in text and too_low not in text
    assert leases in _TEXTS[lang]["fn_†"]


def test_the_lower_bound_message_names_leases() -> None:
    m = _metrics(facts({REV: [entry(FY_END, 500)], "LongTermDebtNoncurrent": [entry(FY_END, 100)]}))
    message = _kinds(m)["debt_lower_bound"].message
    assert "Leasing" in message and "zu niedrig" not in message


# --- 11 Terminal-Ausgabe (TA-9b) ---------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["too_few_datapoints", "outlier"])
@pytest.mark.parametrize("lang,label", [("de", "EV/Umsatz"), ("en", "EV/Revenue")])
def test_multiple_warnings_name_the_multiple(kind: str, lang: str, label: str) -> None:
    assert label in payloads.warning_text(kind, {"multiple": "ev_revenue", "direction": "above"}, lang)


@pytest.mark.parametrize("lang,head", [
    ("de", "| Ticker | Periodenende | Umsatz | EBIT | EBITDA | Enterprise Value | EV/Umsatz | EV/EBITDA | EV/EBIT | P/E |"),
    ("en", "| Ticker | Period end | Revenue | EBIT | EBITDA | Enterprise Value | EV/Revenue | EV/EBITDA | EV/EBIT | P/E |"),
])
def test_table_columns_have_readable_names(lang: str, head: str) -> None:
    row = {"ticker": "ABC", "period_end": "2025-12-31"}
    assert render_table({"target": row, "peers": [], "statistics": []}, lang).splitlines()[0] == head


# --- Korrekturrunde (TA-9e) --------------------------------------------------------------------------------------


def _financials(ticker: str, fixture: str, **args: object) -> dict:
    """Der echte Weg: Nutzer nennt die Firma, `resolve_company`, `get_financials`."""
    w = standard_world()
    cik = w.add_synthetic("0000000077", ticker, f"{ticker} Corp", "9999", 1.0, in_frame=False)
    w.facts[cik] = _fixture(fixture)
    ctx = w.context()
    ctx.record_user_message(HumanInput(f"Zeig {ticker}"))
    assert call(ctx, "resolve_company", query=ticker)["status"] == "resolved"
    return call(ctx, "get_financials", cik=cik, **args)["values"]


def test_get_financials_flags_a_differing_revenue_concept() -> None:
    values = _financials("PFE", "pfe", period={"period_end": "2023-12-31"})
    assert values["revenue"]["flags"] == ["other_revenue_concept_differs"]


def test_get_financials_flags_cash_including_restricted_funds() -> None:
    assert _financials("CVX", "cvx")["cash"]["flags"] == ["includes_restricted_cash"]


def test_get_financials_flags_a_share_count_from_a_later_report() -> None:
    w = standard_world()
    w.facts[NVDA_CIK] = _nvda_before_october_2024()
    values = call(resolved(w), "get_financials", cik=NVDA_CIK)["values"]
    assert values["shares_outstanding"]["flags"] == ["from_later_report"]


def _short_year_facts() -> dict:
    return facts({REV: [
        entry("2025-01-31", 500, accn="0000000042-25-000001", fy=2025, filed="2025-03-01", start="2024-02-01"),
        entry("2025-09-02", 300, start="2025-02-01"),  # Rumpfjahr, 214 Tage
    ]})


def test_a_newer_short_period_is_not_silent() -> None:
    m = _metrics(_short_year_facts())
    assert (m.period_end, m.revenue) == ("2025-01-31", 500)
    w = _kinds(m)["newer_short_period"]
    assert (w.severity, w.affected_field) == ("warning", "period_end")
    peer_warnings = run_quality_checks(_metrics(_share_facts(100)), [m], [])
    assert "newer_short_period" in {x.kind for x in peer_warnings}


@pytest.mark.parametrize("name", ["aapl", "adsk", "cat", "cdns", "cvx", "msft", "nvda", "pfe", "wmt"])
def test_no_fixture_has_a_newer_short_period(name: str) -> None:
    assert "newer_short_period" not in _kinds(_metrics(_fixture(name)))


def test_a_differing_revenue_text_claims_no_direction() -> None:
    m = _metrics(facts({REV: [entry(FY_END, 500)], "Revenues": [entry(FY_END, 400)]}))
    w = _kinds(m)["revenue_concepts_differ"]
    for text in (w.message, payloads.warning_text(w.kind, w.params, "de")):
        assert "vom Gesamtumsatz abweichen" in text
    assert "differ from total revenue" in payloads.warning_text(w.kind, w.params, "en")
