"""TA-6b: Excel-Export. Zurückgelesen mit openpyxl; jede Formel wird im Test nachgerechnet."""

from __future__ import annotations

import io
import math
import re
import statistics
import zipfile
from functools import lru_cache

import openpyxl
import pytest

from scout_research.demo import world
from scout_research.data.market_provider import PriceQuote
from scout_research.domain.metrics import build_company_metrics
from scout_research.domain.models import CompanyMultiples
from scout_research.domain.quality import check_outliers, check_source_caveats
from scout_research.export.excel import LABELS, _number_format, build_workbook, readable
from scout_research.export.sources import SourceEntry, build_source_index
from scout_research.tools.handlers import dispatch
from scout_research.tools.payloads import round_nonzero
from scout_research.tools.session import HumanInput, StoredCommentary
from tests.unit.test_metrics_periods import metadata

NOTICE = "Demo: erfundene Zahlen, nur für den eigenen Gebrauch"
TARGET, PEER, LOSS = (c.cik for c in world.COMPANIES[:3])
PEERS = [c.cik for c in world.COMPANIES[1:]]
SHEETS = ["Übersicht", "Kennzahlen", "Multiples", "Quellen", "Hinweise"]


def _session(monkeypatch, changes: dict | None = None, no_price: set[str] = frozenset()):
    """Demo-Welt über die echten Tools: (stored, peer_set, proposal)."""
    original = world.company_facts

    def facts(c):
        data = original(c)
        (changes or {}).get(c.cik, lambda _: None)(data["facts"]["us-gaap"])
        return data

    monkeypatch.setattr(world, "company_facts", facts)
    ctx = world.build_context()
    price = ctx.market.get_price
    ctx.market.get_price = lambda t: None if t in no_price else price(t)
    ctx.record_user_message(HumanInput("Mach Comps für ZZNV"))

    def call(name, **args):
        result = dispatch(ctx, name, args).content
        assert "error" not in result, result
        return result

    call("resolve_company", query="ZZNV")
    set_id = call("find_peer_candidates", target_cik=TARGET)["candidate_set_id"]
    proposal_id = call("propose_peer_set", candidate_set_id=set_id,
                       peers=[{"cik": c, "rationale": "Ähnliches Geschäftsmodell"} for c in PEERS])["proposal_id"]
    peer_set = ctx.confirm_peer_set(proposal_id, PEERS)
    table_id = call("compute_comps_table", peer_set_id=peer_set.id)["comps_table_id"]
    return ctx.tables[table_id], peer_set, ctx.proposals[proposal_id]


def _split_debt(gaap):
    entry = gaap.pop("LongTermDebt")["units"]["USD"][0]
    gaap["LongTermDebtNoncurrent"] = {"units": {"USD": [{**entry, "val": 1.5e9}]}}
    gaap["DebtCurrent"] = {"units": {"USD": [{**entry, "val": 0.5e9}]}}


def _lower_bound(gaap):
    gaap["LongTermDebtNoncurrent"] = gaap.pop("LongTermDebt")


def _loss(gaap):
    gaap["NetIncomeLoss"]["units"]["USD"][0]["val"] = -1.0e9


def _hard_world(monkeypatch):
    """Zusammengesetzte Schuld, Untergrenze, fehlender Kurs, Verlust."""
    return _session(monkeypatch, {TARGET: _split_debt, PEER: _lower_bound, LOSS: _loss}, no_price={"ZZQN"})


def _build(session, commentary=None, notice=NOTICE) -> bytes:
    stored, peer_set, proposal = session
    return build_workbook(stored, build_source_index(stored), peer_set, proposal, commentary, notice)


def _load(data: bytes, values: bool = False):
    return openpyxl.load_workbook(io.BytesIO(data), data_only=values)


def _commentary(status: str, rendered: str, raw: str | None = "ROHTEXT") -> StoredCommentary:
    return StoredCommentary("ct", status, rendered, raw, 1)


def _texts(wb) -> list[str]:
    return [c.value for ws in wb for row in ws.iter_rows() for c in row if isinstance(c.value, str)]


# --- Auswerter --------------------------------------------------------------------------------------------------

_TOKEN = re.compile(r"(?P<ref>(?:'?[\wÜü]+'?!)?\$?[A-Z]+\$?\d+(?::\$?[A-Z]+\$?\d+)?)|(?P<func>SUM|MIN|MEDIAN|AVERAGE|MAX|COUNT)"
                    r"|(?P<num>\d+(?:\.\d+)?)|(?P<op>[-+*/(),])")


def _evaluator(wb):
    def numbers(args):
        flat = [x for a in args for x in (a if isinstance(a, list) else [a])]
        return [x for x in flat if isinstance(x, (int, float))]

    funcs = {"SUM": lambda *a: sum(numbers(a)), "MIN": lambda *a: min(numbers(a)), "MAX": lambda *a: max(numbers(a)),
             "MEDIAN": lambda *a: statistics.median(numbers(a)), "AVERAGE": lambda *a: statistics.mean(numbers(a)),
             "COUNT": lambda *a: len(numbers(a))}

    @lru_cache(maxsize=None)
    def cell(sheet: str, ref: str):
        value = wb[sheet][ref].value
        if not (isinstance(value, str) and wb[sheet][ref].data_type == "f"):
            return value
        parts, pos, body = [], 0, value[1:].replace(" ", "")
        while pos < len(body):
            m = _TOKEN.match(body, pos)
            assert m, value
            pos = m.end()
            if m["ref"]:
                name, _, area = m["ref"].rpartition("!")
                name = name.strip("'") or sheet
                if ":" in area:
                    rows = wb[name][area.replace("$", "")]
                    parts.append("[" + ",".join(f"cell({name!r},{c.coordinate!r})" for r in rows for c in r) + "]")
                else:
                    parts.append(f"cell({name!r},{area.replace('$', '')!r})")
            else:
                parts.append(m.group())
        return eval("".join(parts), {"cell": cell, **funcs})  # nur die oben zerlegten Zeichen

    return cell


def test_every_formula_recomputes_to_its_stored_value(monkeypatch) -> None:
    data = _build(_hard_world(monkeypatch))
    formulas, values = _load(data), _load(data, values=True)
    assert formulas.sheetnames == SHEETS
    cell = _evaluator(formulas)
    seen = set()
    for ws in formulas:
        for row in ws.iter_rows():
            for c in row:
                if c.data_type != "f":
                    continue
                seen.add(ws.title)
                stored, computed = values[ws.title][c.coordinate].value, cell(ws.title, c.coordinate)
                assert isinstance(stored, (int, float)), (ws.title, c.coordinate, c.value)
                assert math.isclose(computed, stored, rel_tol=1e-9), (ws.title, c.coordinate, c.value, computed, stored)
    assert seen == {"Kennzahlen", "Multiples", "Quellen"}


def _quellen(wb) -> dict[str, tuple[int, dict]]:
    ws = wb["Quellen"]
    head_row = next(c.row for c in ws["A"] if c.value == "Nr.")
    head = [c.value for c in ws[head_row]]
    return {row[0].value: (row[0].row, {h: c.value for h, c in zip(head, row)})
            for row in ws.iter_rows(min_row=head_row + 1) if row[0].value}


def test_every_number_has_a_matching_source(monkeypatch) -> None:
    session = _hard_world(monkeypatch)
    index = build_source_index(session[0])
    wb = _load(_build(session))
    quellen = _quellen(wb)
    assert list(quellen) == [e.id for e in index.entries]
    checked = 0
    for title in ("Kennzahlen", "Multiples"):
        ws = wb[title]
        for row in ws.iter_rows():
            if row[0].value == "Anzahl":  # Zählung, keine Quelle
                continue
            for c in row:
                if not (c.data_type == "f" or isinstance(c.value, (int, float))):
                    continue
                ref = ws.cell(c.row, c.column + 1)
                entry = index.by_id(ref.value)
                assert ref.hyperlink.location == f"'Quellen'!A{quellen[ref.value][0]}"
                if title == "Kennzahlen":
                    header = next(ws.cell(r, c.column).value for r in range(c.row, 0, -1)
                                  if str(ws.cell(r, c.column).value or "").startswith("ZZ"))
                    ticker, label = header.split()[0], ws.cell(c.row, 1).value
                else:
                    ticker = ws.cell(c.row, 1).value.split()[0]
                    label = next(ws.cell(r, c.column).value for r in range(c.row, 0, -1)
                                 if str(ws.cell(r, c.column).value or "") in LABELS.values())
                    if ticker in ("Min", "Median", "Mittel", "Max"):
                        label, ticker = f"{label} ({ticker})", None
                assert (entry.ticker, LABELS.get(entry.metric) or quellen[entry.id][1]["Kennzahl"]) == (ticker, label)
                assert quellen[entry.id][1]["Kennzahl"] == label
                checked += 1
    assert checked > 60
    for entry in (e for e in index.entries if e.kind == "reported"):
        line = quellen[entry.id][1]
        assert (line["CIK"], line["Accession"], line["Konzept"], line["Periode bis"]) == (
            entry.cik, entry.fact.accession_number, entry.fact.concept, entry.fact.period_end)
        assert line["Wert"] == entry.value


def test_missing_values_say_so_with_a_reason(monkeypatch) -> None:
    session = _hard_world(monkeypatch)
    index = build_source_index(session[0])
    assert index.missing
    wb = _load(_build(session))
    cells = [c for t in ("Kennzahlen", "Multiples") for row in wb[t].iter_rows() for c in row if c.value == "n. v."]
    assert len(cells) == len(index.missing)
    reasons = {m.reason for m in index.missing}
    for c in cells:
        assert c.comment.text in reasons
        link = c.parent.cell(c.row, c.column + 1)
        assert link.value == "Hinweise" and link.hyperlink.location.startswith("'Hinweise'!A")
        target = int(link.hyperlink.location.rsplit("A", 1)[1])
        assert c.comment.text in [x.value for x in wb["Hinweise"][target]]
    assert reasons <= set(_texts(wb))
    for t in ("Kennzahlen", "Multiples"):
        assert not [c.coordinate for row in wb[t].iter_rows() for c in row
                    if c.value == 0 and wb[t].cell(c.row, 1).value != "Anzahl"]


def test_lower_bound_and_approximation_stay_numbers_with_a_mark(monkeypatch) -> None:
    wb = _load(_build(_hard_world(monkeypatch)))
    formats = [c.number_format for t in ("Kennzahlen", "Multiples") for row in wb[t].iter_rows() for c in row
               if c.data_type == "f"]
    assert any("≥" in f for f in formats) and not any("*" in f for f in formats)  # Apple zeigt „*“ im Format nicht an
    for title in ("Kennzahlen", "Multiples", "Quellen"):
        assert any("EBITDA*" in str(c.value) for row in wb[title].iter_rows() for c in row), title


def test_hostile_texts_stay_text(monkeypatch) -> None:
    stored, peer_set, proposal = _session(monkeypatch)
    evil = '=HYPERLINK("http://x","y")'
    stored.compact["target"]["name"] = evil
    peer_set.peers[0].name = evil
    proposal.peers[0]["rationale"] = "+1+1"
    data = _build((stored, peer_set, proposal), _commentary("accepted", "@SUM(1)"))
    wb = _load(data)
    for text in (evil, "+1+1", "@SUM(1)"):
        found = [c for ws in wb for row in ws.iter_rows() for c in row if c.value == text]
        assert found and all(c.data_type == "s" and c.hyperlink is None for c in found), text
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = {n: z.read(n).decode() for n in z.namelist()}
    assert not [f for n, x in xml.items() if "worksheets/sheet" in n for f in re.findall(r"<f>(.*?)</f>", x)
                if "HYPERLINK" in f or "SUM(1)" in f or f == "1+1"]
    targets = [t for x in xml.values() for t in re.findall(r'Target="([^"]+)" TargetMode="External"', x)]
    assert targets and all(t.startswith("https://www.sec.gov/") for t in targets)
    assert not any("vbaProject" in n for n in xml)


def test_notice_on_every_sheet_and_rationales_only_under_their_label(monkeypatch) -> None:
    stored, peer_set, proposal = _session(monkeypatch)
    proposal.peers[0]["rationale"] = "Nur-hier-Begründung"
    wb = _load(_build((stored, peer_set, proposal)))
    for ws in wb:
        assert ws["A1"].value == NOTICE, ws.title
        assert NOTICE in ws.oddFooter.left.text
        assert not ws.sheet_view.showGridLines and ws.page_setup.orientation == "landscape"
    hits = [c for ws in wb for row in ws.iter_rows() for c in row if c.value == "Nur-hier-Begründung"]
    assert len(hits) == 1 and hits[0].parent.title == "Übersicht"
    above = [hits[0].parent.cell(r, hits[0].column).value for r in range(1, hits[0].row)]
    assert "Begründung (Modell-Einschätzung, nicht belegt)" in above


@pytest.mark.parametrize("commentary,sentence", [
    (None, "Es liegt kein Kommentar vor."),
    (_commentary("withheld", "ZURÜCKGEHALTEN-RENDER", "GEHEIMER-ROHTEXT"), "Der Kommentar wurde zurückgehalten"),
])
def test_withheld_or_missing_commentary(monkeypatch, commentary, sentence) -> None:
    data = _build(_session(monkeypatch), commentary)
    texts = _texts(_load(data))
    assert any(t.startswith(sentence) for t in texts)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        raw = "".join(z.read(n).decode() for n in z.namelist())
    assert "GEHEIMER-ROHTEXT" not in raw and "ZURÜCKGEHALTEN-RENDER" not in raw


def test_rounding_is_half_up_like_excel_and_never_turns_a_value_into_zero() -> None:
    assert (round_nonzero(43.25, 1), round_nonzero(-43.25, 1), round_nonzero(2.5, 0), round_nonzero(-2.5, 0)) == (
        43.3, -43.3, 3, -3)
    assert isinstance(round_nonzero(2.5, 0), int) and round_nonzero(None, 1) is None
    assert round_nonzero(0.00004, 1) != 0 and round_nonzero(0.0, 1) == 0


def test_sources_show_no_fiscal_year_of_the_filing(monkeypatch) -> None:
    """Der Vorjahreswert als Vergleichswert im neuen 10-K trägt `fy` des Filings, nicht seiner Periode."""
    def comparative(gaap):
        units = gaap["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"]
        units[0].update(accn=units[1]["accn"], filed=units[1]["filed"], fy=units[1]["fy"])

    session = _session(monkeypatch, {TARGET: comparative})
    index = build_source_index(session[0])
    previous = index.entry(TARGET, "previous_revenue")
    assert previous.fact.fiscal_year == 2025 and previous.fact.period_end == "2024-12-31"
    row = _quellen(_load(_build(session)))[previous.id][1]
    assert "GJ" not in row and row["Periode bis"] == "2024-12-31" and "2025" not in row.values()
    assert row["Formular"] == "10-K" and row["Accession"] == previous.fact.accession_number


def test_no_autofilter_anywhere(monkeypatch) -> None:
    assert all(ws.auto_filter.ref is None for ws in _load(_build(_session(monkeypatch))))


@pytest.mark.parametrize("metric,value,unit,raw,expected", [
    ("cash", 40_000.0, "USD", False, "#,##0.00"), ("ev_revenue", 0.04, "x", False, '0.00"x"'),
    ("ebit_margin", 0.0004, "ratio", False, "0.00%"), ("price", 0.004, "USD/share", True, "#,##0.000"),
    ("cash", 4e9, "USD", False, "#,##0.0"), ("cash", 0.0, "USD", False, "#,##0.0"), ("ev_ebit", 49.3, "x", False, '0.0"x"')])
def test_a_value_other_than_zero_never_shows_as_zero(metric, value, unit, raw, expected) -> None:
    entry = SourceEntry("Q1", TARGET, "ZZNV", metric, "reported", value, unit)
    assert _number_format(entry, raw=raw) == f"{expected};({expected})"


def test_the_lower_bound_mark_is_exactly_on_the_flagged_cells(monkeypatch) -> None:
    session = _hard_world(monkeypatch)
    index = build_source_index(session[0])
    wb = _load(_build(session))
    seen = set()
    for title in ("Kennzahlen", "Multiples"):
        ws = wb[title]
        for row in ws.iter_rows():
            for c in row:
                if c.data_type != "f" or ws.cell(c.row, 1).value == "Anzahl":
                    continue
                entry = index.by_id(ws.cell(c.row, c.column + 1).value)
                assert ("≥" in c.number_format) == ("lower_bound" in entry.flags), (title, c.coordinate)
                seen.add("lower_bound" in entry.flags)
    for number, (row, _) in _quellen(wb).items():
        assert ("≥" in wb["Quellen"].cell(row, 6).number_format) == ("lower_bound" in index.by_id(number).flags), number
    assert seen == {True, False}


def test_warning_texts_use_the_same_names_everywhere() -> None:
    assert LABELS["pe"] == "P/E"
    assert readable("market für X nicht verfügbar. EV/Revenue, ev_revenue, market_cap") == (
        "Marktdaten für X nicht verfügbar. EV/Umsatz, EV/Umsatz, Marktkapitalisierung")


def test_warning_texts_show_german_numbers_and_dates() -> None:
    company = world.COMPANIES[1]
    data = world.company_facts(company)
    gaap = data["facts"]["us-gaap"]
    gaap["Revenues"] = {"units": {"USD": [{**gaap[world.REVENUE_CONCEPTS[0]]["units"]["USD"][-1], "val": -1.25e9}]}}
    shares = data["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
    shares.append({**shares[0], "val": 2 * company.shares, "form": "10-Q", "filed": "2026-07-28",
                   "end": "2026-07-20", "accn": "0009000002-26-000002"})
    metrics = build_company_metrics(company.cik, metadata(), data, PriceQuote(
        ticker="ZZOR", price=company.price, as_of_date=world.PRICE_DATE, source="demo"))
    texts = {w.kind: readable(w.message) for w in check_source_caveats(metrics)}
    assert "dem 10-Q vom 28.07.2026 statt" in texts["shares_updated"]
    assert f"{world.REVENUE_CONCEPTS[0]} = 9.500.000.000, daneben Revenues = -1.250.000.000;" in texts["revenue_concepts_differ"]

    peers = [CompanyMultiples(company_ticker=f"ZZ{i}", ev_revenue=None, ev_ebitda=None, ev_ebit=v, pe=None,
                              excluded_reasons={}) for i, v in enumerate((1.5, 1.6, 1.7, 1.8, 12.34))]
    (outlier,) = check_outliers(peers, "ev_ebit")
    assert re.fullmatch(r"EV/EBIT=12,34 liegt .* \[1,30; 2,10\] .*", readable(outlier.message))
    peers = [CompanyMultiples(company_ticker=f"ZZ{i}", ev_revenue=None, ev_ebitda=None, ev_ebit=v, pe=None,
                              excluded_reasons={}) for i, v in enumerate((1.0, 2.0, 3.0, 4.0, 50.0))]
    (outlier,) = check_outliers(peers, "ev_ebit")
    assert "[-1,00; 7,00]" in readable(outlier.message)
    # Accession-Nummern und ungültige Kalenderdaten bleiben stehen, Zahlen ohne „= “ auch
    unchanged = "0009000002-26-000002, 2026-02-30, 1,000 Firmen, Demo 2,500 Inc."
    unchanged += ", 0001045810-10-120021"  # enthält „5810-10-12“, ein gültiges Datumsmuster
    assert readable(unchanged) == unchanged
