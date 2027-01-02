"""TA-6c: One-Pager als eigenständige HTML-Datei mit Quellenanhang."""

from __future__ import annotations

import dataclasses
import html
import re

import pytest

from scout_research.demo import world
from scout_research.export.excel import LABELS, derivation
from scout_research.export.onepager import build_onepager
from scout_research.export.sources import MissingEntry, ProvenanceError, build_source_index
from scout_research.tools.slots import fmt_value
from tests.unit.test_export_excel import PEERS, TARGET, _commentary, _hard_world, _session

NOTICE = "Demo: erfundene Zahlen"
MULTIPLES = ("ev_revenue", "ev_ebitda", "ev_ebit", "pe")
BAR = {"revenue": "money", "revenue_yoy": "pct", "ebitda": "money", "ebit_margin": "pct", "enterprise_value": "money",
       "net_income": "money"}
_QLINK = re.compile(r'<sup><a href="#(q\d+)">Q\d+</a></sup>')


def _build(stored, index=None, commentary=None) -> str:
    return build_onepager(stored, index or build_source_index(stored), commentary, NOTICE)


def _first_page(page: str) -> str:
    return page.split('<section class="appendix">')[0]


def _plain(fragment: str) -> str:
    return html.unescape(re.sub(r"<sup>.*?</sup>|<[^>]+>", "", fragment)).strip()


def _lead(page: str) -> str:
    return _plain(re.search(r'<p class="lead">(.*?)</p>', page, re.S)[1])


def _check(fragment: str, index, cik, metric, kind, value) -> None:
    """Der Zellinhalt ist die Darstellung des Chats, die Q-Nummer die des Index für genau diese Firma und Kennzahl."""
    if value is None:
        gap = next(i for i, m in enumerate(index.missing, 1) if (m.cik, m.metric) == (cik, metric))
        assert f'n. v.<sup><a href="#h{gap}">H{gap}</a></sup>' in fragment, (metric, fragment)
        return
    entry = index.entry(cik, metric)
    assert _QLINK.findall(fragment) == [entry.id.lower()], (cik, metric, fragment)
    unit = "x" if kind == "multiple" else ""
    expected = fmt_value(kind, value, "de")
    assert _plain(fragment).removeprefix("≥ ") == expected and unit in expected
    assert _plain(fragment).startswith("≥ ") == ("lower_bound" in entry.flags)


@pytest.mark.parametrize("hard", [False, True])
def test_every_number_on_page_one_points_to_its_own_source(monkeypatch, hard) -> None:
    stored = (_hard_world if hard else _session)(monkeypatch)[0]
    index = build_source_index(stored)
    page = _build(stored, index)
    anchors = set(re.findall(r'id="([^"]+)"', page))
    assert set(re.findall(r'href="#([^"]+)"', page)) <= anchors
    assert {e.id.lower() for e in index.entries} <= anchors
    compact, first = stored.compact, _first_page(page)

    bar = dict(re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>", first, re.S))
    assert list(bar) == [html.escape(LABELS[m]) for m in BAR]
    for metric, kind in BAR.items():
        _check(bar[html.escape(LABELS[metric])], index, TARGET, metric, kind, compact["target"][metric])

    table = re.search(r'<table class="multiples">(.*?)</table>', first, re.S)[1]
    rows = {_plain(cells[0]): cells[1:] for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)
            if (cells := re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S))}
    for company in (compact["target"], *compact["peers"]):
        cells = rows[company["ticker"]]
        assert _plain(cells[0]) == company["name"]
        for multiple, cell in zip(MULTIPLES, cells[1:], strict=True):
            _check(cell, index, company["cik"], multiple, "multiple", company[multiple])
    statistics = {s["multiple"]: s for s in compact["statistics"]}
    for name, label in (("min", "Min"), ("median", "Median"), ("mean", "Mittel"), ("max", "Max")):
        for multiple, cell in zip(MULTIPLES, rows[label][1:], strict=True):
            _check(cell, index, None, f"{multiple}.{name}", "multiple", statistics[multiple][name])
    assert [_plain(c) for c in rows["n"][1:]] == [str(statistics[m]["n"]) for m in MULTIPLES]

    median = statistics["ev_ebitda"]
    assert _QLINK.findall(re.search(r'<p class="lead">(.*?)</p>', first, re.S)[1]) == [
        index.entry(TARGET, "ev_ebitda").id.lower(), index.statistic("ev_ebitda", "median").id.lower()]
    assert f"(n = {median['n']})" in _lead(page)


def test_page_one_fails_closed_without_source_or_reason(monkeypatch) -> None:
    stored = _hard_world(monkeypatch)[0]
    index = build_source_index(stored)
    entries = tuple(e for e in index.entries if (e.cik, e.metric) != (TARGET, "net_income"))
    with pytest.raises(ProvenanceError, match="net_income: Wert ohne Quelle"):
        _build(stored, dataclasses.replace(index, entries=entries))
    with pytest.raises(ProvenanceError, match="fehlender Wert ohne Grund"):
        _build(stored, dataclasses.replace(index, missing=()))


def _lead_for(stored, target: dict, medians: dict, *, lower: tuple = ()) -> str:
    """Kernaussage mit gesetzten Zielwerten und Medianen; Q-Nummern aus dem echten Index."""
    index = build_source_index(stored)
    entries = tuple(dataclasses.replace(e, flags=("lower_bound",) if (e.cik, e.metric) in lower else ())
                    for e in index.entries)
    gaps = tuple(MissingEntry(TARGET, "ZZNV", m, "Grund") for m, value in target.items() if value is None)
    compact = {**stored.compact, "target": {**stored.compact["target"], **target},
               "statistics": [{**s, "median": medians.get(s["multiple"], s["median"])} for s in stored.compact["statistics"]]}
    return _lead(_build(dataclasses.replace(stored, compact=compact), dataclasses.replace(index, entries=entries,
                                                               missing=(*gaps, *index.missing))))


def test_the_lead_sentence_compares_the_shown_values(monkeypatch) -> None:
    stored = _session(monkeypatch)[0]
    head = "ZZNV wird mit 20,0x EV/EBITDA* bewertet"
    for median, tail in ((10.0, "über dem Peer-Median von 10,0x"), (30.0, "unter dem Peer-Median von 30,0x"),
                         (20.0, "auf Höhe des Peer-Medians von 20,0x")):
        assert _lead_for(stored, {"ev_ebitda": 20.0}, {"ev_ebitda": median}) == f"{head}, {tail} (n = 3)."
    for cik, metric in ((TARGET, "ev_ebitda"), (None, "ev_ebitda.median")):
        lead = _lead_for(stored, {"ev_ebitda": 20.0}, {"ev_ebitda": 10.0}, lower=((cik, metric),))
        assert lead.endswith("; der Vergleich ist nicht eindeutig, weil Werte Untergrenzen sind.")
        assert "≥" in lead and "über" not in lead and "unter dem" not in lead
    fallback = _lead_for(stored, {"ev_ebitda": None, "ev_revenue": 5.0}, {"ev_revenue": 4.0})
    assert fallback == "ZZNV wird mit 5,0x EV/Umsatz bewertet, über dem Peer-Median von 4,0x (n = 3)."
    nothing = _lead_for(stored, dict.fromkeys(MULTIPLES), {})
    assert nothing == "Für kein Multiple liegen Zielwert und Peer-Median vor."


def test_all_foreign_text_is_escaped_and_only_sec_is_linked(monkeypatch) -> None:
    evil = '<script>x</script>"><img src=x> & http://evil'
    stored = _hard_world(monkeypatch)[0]
    index = build_source_index(stored)
    entries = tuple(dataclasses.replace(e, fact=e.fact.model_copy(update={"concept": evil})) if e.fact else e
                    for e in index.entries)
    missing = tuple(dataclasses.replace(m, reason=evil) for m in index.missing)
    compact = {**stored.compact, "target": {**stored.compact["target"], "name": evil}}
    warnings = [{"id": "W1", "full": {"severity": "warning", "company": evil, "message": evil}, "model": {}}]
    page = build_onepager(dataclasses.replace(stored, compact=compact, warnings=warnings),
                          dataclasses.replace(index, entries=entries, missing=missing),
                          _commentary("accepted", evil), evil)
    assert missing and f"<td>n. v.</td><td>{html.escape(evil)}</td></tr>" in page
    assert "<script" not in page and "<img" not in page and "&lt;script&gt;" in page and "&amp; http" in page
    assert all(u.startswith("https://www.sec.gov/") for u in re.findall(r'(?:href|src)="([^"#][^"]*)"', page))
    assert page.count(html.escape(evil)) >= 5
    assert """content="default-src 'none'; style-src 'unsafe-inline'\"""" in page and 'lang="de"' in page


def test_missing_values_show_the_reason_and_a_withheld_commentary_shows_the_fixed_sentence(monkeypatch) -> None:
    stored = _hard_world(monkeypatch)[0]
    index = build_source_index(stored)
    page = _build(stored, index, _commentary("withheld", "GEHEIMTEXT", "ROHTEXT"))
    assert index.missing and "n. v." in _first_page(page)
    assert all(html.escape(m.reason) in page for m in index.missing)
    assert "Der Kommentar wurde zurückgehalten, weil er sich nicht prüfen ließ." in page
    assert "ROHTEXT" not in page and "GEHEIMTEXT" not in page
    assert "Es liegt kein Kommentar vor." in _build(stored, index)


def test_commentary_warnings_and_appendix(monkeypatch) -> None:
    stored = _hard_world(monkeypatch)[0]
    index = build_source_index(stored)
    from scout_research.tools.commentary import basis_line

    basis = basis_line(stored.compact, "de")
    page = _build(stored, index, _commentary("accepted", f"{basis}\n\nErster Absatz.\n\nZweiter Absatz."))
    assert page.count(html.escape(basis)) == 1
    assert "<p>Erster Absatz.</p>" in page and "<p>Zweiter Absatz.</p>" in page
    info = sum(w["full"]["severity"] == "info" for w in stored.warnings)
    loud = len(stored.warnings) - info
    first = _first_page(page)
    assert first.count('<li class="warning">') == loud
    for part in (first, page.split('<section class="appendix">')[1]):
        items = re.findall(r'<li class="warning">(.*?)</li>', part)
        assert items and all(re.match(r"W\d+, (Hinweis|Warnung|kritisch), ", i) for i in items)
    assert loud and info and f"<p>Dazu {info} Hinweise im Anhang.</p>" in first
    quiet = [w for w in stored.warnings if w["full"]["severity"] == "info"]
    alone = _first_page(_build(dataclasses.replace(stored, warnings=quiet), index))
    assert f"<p>{info} Hinweise im Anhang.</p>" in alone and "Dazu" not in alone
    appendix = page.split('<section class="appendix">')[1]
    assert appendix.count('<li class="warning">') == len(stored.warnings)
    for entry in index.entries:
        if entry.fact:
            assert f'<a href="{entry.url}">{entry.fact.accession_number}</a>' in appendix
        elif entry.operation:
            row = re.search(rf'<tr id="{entry.id.lower()}">.*?</tr>', appendix, re.S)[0]
            assert re.sub(r"<[^>]+>", "", row).endswith(derivation(entry))
            assert set(re.findall(r'href="#(q\d+)"', row)) == {i.lower() for i in entry.inputs}
    assert "demo, 08.10.2026" in appendix and "01.01.2025 bis 31.12.2025" in appendix and "zum 31.12.2025" in appendix
    assert not re.search(r"\d{4}-\d{2}-\d{2}(?!\d)", appendix)
    assert all(c in appendix for c in PEERS)


def test_the_appendix_shows_every_value_in_its_unit_and_rounding(monkeypatch) -> None:
    original = world.company_facts

    def odd(c):
        data = original(c)
        if c.cik == TARGET:
            gaap, dei = data["facts"]["us-gaap"], data["facts"]["dei"]
            dei["EntityCommonStockSharesOutstanding"]["units"]["shares"][0]["val"] = 24_560_000
            gaap["CashAndCashEquivalentsAtCarryingValue"]["units"]["USD"][0]["val"] = 40_000
            gaap["OperatingIncomeLoss"]["units"]["USD"][0]["val"] = 3_456_789_012
        return data

    monkeypatch.setattr(world, "company_facts", odd)
    stored = _session(monkeypatch)[0]
    index = build_source_index(stored)
    appendix = _build(stored, index).split('<section class="appendix">')[1]
    shown = dict(re.findall(r'<tr id="(q\d+)">(?:<td>[^<]*</td>){3}<td>([^<]*)</td>', appendix))
    assert len(shown) == len(index.entries)
    assert shown[index.entry(TARGET, "shares_outstanding").id.lower()] == "24,6 Mio. Stück"
    assert shown[index.entry(TARGET, "cash").id.lower()] == "0,04 Mio. USD"
    assert shown[index.entry(TARGET, "ebit").id.lower()] == "3.457 Mio. USD"
    for e in index.entries:
        name = e.metric.partition(".")[0].partition(":")[0]
        if name in MULTIPLES:
            unit, factor, places = "x", 1, 1
        elif name in ("revenue_yoy", "ebit_margin", "net_margin"):
            unit, factor, places = " %", 100, 1
        else:
            unit, factor, places = {"price": (" USD", 1, 2), "shares_outstanding": (" Mio. Stück", 1e-6, 1)}.get(
                name, (" Mio. USD", 1e-6, 0))
        number = shown[e.id.lower()].removeprefix("≥ ")
        assert number.endswith(unit), (e.metric, number)
        digits = number.removesuffix(unit).replace(".", "").replace(",", ".").replace("−", "-")
        value = e.value * factor
        places = max(places, len(digits.partition(".")[2]))
        assert abs(float(digits) - value) <= 0.5 * 10 ** -places + 1e-9, (e.metric, number, value)
        assert float(digits) != 0 or value == 0


def test_footnotes_stand_once_and_bullets_of_the_commentary_stay(monkeypatch) -> None:
    from scout_research.tools.commentary import _TEXTS, table_legend

    stored = _hard_world(monkeypatch)[0]
    star, short = table_legend(stored.compact, "de")[0], "‡ Nicht in der Statistik enthalten: EV/Umsatz ohne ZZQN."
    unaddressed = _TEXTS["de"]["unaddressed"]
    for tail in ([], ["", unaddressed, "- [W1: ZZOR] (warning) Text"]):
        rendered = "\n".join(["Absatz.", "", "* eigener Punkt", "", star, short, *tail])
        page = _build(stored, commentary=_commentary("accepted", rendered))
        part = page.split("<h2>Einordnung</h2>")[1].split("<h2>Warnungen</h2>")[0]
        assert "<p>Absatz.</p>" in part and "<p>* eigener Punkt</p>" in part
        assert html.escape(short) not in part and html.escape(star) not in part
        assert (html.escape(unaddressed) in part) == bool(tail)
        # ein Kommentarpunkt, der nur wie die Fußnote ohne Doppelpunkt beginnt, bleibt
        longer = star + " Deshalb ist der Vergleich vorsichtig zu lesen."
        page = _build(stored, commentary=_commentary("accepted", "\n".join(["Absatz.", "", longer, *tail])))
        assert f"<p>{html.escape(longer)}</p>" in page


def test_the_appendix_marks_exactly_the_lower_bounds(monkeypatch) -> None:
    stored = _hard_world(monkeypatch)[0]
    index = build_source_index(stored)
    appendix = _build(stored, index).split('<section class="appendix">')[1]
    shown = dict(re.findall(r'<tr id="(q\d+)">(?:<td>[^<]*</td>){3}<td>([^<]*)</td>', appendix))
    assert {"lower_bound" in e.flags for e in index.entries} == {True, False}
    for e in index.entries:
        assert shown[e.id.lower()].startswith("≥ ") == ("lower_bound" in e.flags), e.metric
