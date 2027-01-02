"""L3 — Excel-Export der Comps (Foundation Doc 8.4, 8.6, 10; Plan E-13).

Rohwerte stehen genau einmal als Zahl (Blatt Quellen), alles andere ist Verweis oder Formel; jede Formel speichert das
Ergebnis aus dem `SourceIndex` mit. Texte gehen ausschließlich über `write_string`, nie über `write`: Ein Firmenname wie
„=…“ wird so nie zur Formel.
"""

from __future__ import annotations

import io
import math
import re
from decimal import Decimal

import xlsxwriter
from xlsxwriter.utility import xl_col_to_name, xl_rowcol_to_cell

from scout_research.domain.multiples import MULTIPLE_NAMES
from scout_research.export.sources import STATISTIC_NAMES, SourceEntry, SourceIndex
from scout_research.tools.commentary import basis_line, table_legend
from scout_research.tools.payloads import round_nonzero
from scout_research.tools.session import ConfirmedPeerSet, Proposal, StoredCommentary, StoredTable
from scout_research.tools.slots import fmt_date

LABELS = {
    "revenue": "Umsatz", "previous_revenue": "Umsatz Vorjahr", "revenue_yoy": "Umsatzwachstum", "ebit": "EBIT",
    "d_and_a": "Abschreibungen (D&A)", "ebitda": "EBITDA*", "net_income": "Nettoergebnis", "ebit_margin": "EBIT-Marge",
    "net_margin": "Nettomarge", "total_assets": "Bilanzsumme", "total_debt": "Gesamtschuld", "cash": "Kasse",
    "price": "Kurs", "shares_outstanding": "Aktien", "market_cap": "Marktkapitalisierung",
    "enterprise_value": "Enterprise Value", "ev_revenue": "EV/Umsatz", "ev_ebitda": "EV/EBITDA*", "ev_ebit": "EV/EBIT",
    "pe": "P/E",
}
"""Deutsche Beschriftungen, auch für den One-Pager. „*“ = angenähert; im Zahlenformat zeigen Apples Programme es nicht."""
STATISTIC_LABELS = {"min": "Min", "median": "Median", "mean": "Mittel", "max": "Max"}
_GROUPS = (
    ("Ertrag", ("revenue", "previous_revenue", "revenue_yoy", "ebit", "d_and_a", "ebitda", "net_income", "ebit_margin",
                "net_margin")),
    ("Bilanz", ("total_assets", "total_debt", "cash")),
    ("Bewertung", ("price", "shares_outstanding", "market_cap", "enterprise_value")),
)
_PERCENT = ("revenue_yoy", "ebit_margin", "net_margin")
_KINDS = {"reported": "gemeldet", "market": "Markt", "derived": "berechnet"}
_SEVERITIES = {"info": "Hinweis", "warning": "Warnung", "critical": "kritisch"}
_STATISTIC_FUNCTIONS = {"min": "MIN", "median": "MEDIAN", "mean": "AVERAGE", "max": "MAX"}
_NAVY, _BLUE, _GREEN, _GREY, _TINT, _LINE = "#1F3A5F", "#0000FF", "#007A37", "#808080", "#EAF0F7", "#D0D5DD"
_SOURCE_COLUMNS = (("Nr.", 6), ("Ticker", 8), ("CIK", 12), ("Kennzahl", 24), ("Art", 10), ("Wert", 20), ("Einheit", 13),
                   ("Konzept", 54), ("Periode von", 11), ("Periode bis", 11), ("Formular", 9),
                   ("Accession", 21), ("Eingereicht", 11), ("Abgerufen", 20), ("Anbieter/Kursdatum", 18),
                   ("Rechenweg", 26), ("Link", 6))
_SOURCE_HEAD = 2
"""Zeilenindex (ab 0) der Kopfzeile in Quellen; Eintrag Q<n> steht n Zeilen darunter."""


def _label(metric: str) -> str:
    if metric.startswith("total_debt:"):
        return "Gesamtschuld (Teilbetrag)"
    name, _, stat = metric.partition(".")
    return f"{LABELS[name]} ({STATISTIC_LABELS[stat]})" if stat else LABELS[name]


def _unit(metric: str) -> str:
    name = metric.partition(".")[0].partition(":")[0]
    if name in MULTIPLE_NAMES:
        return "x"
    if name in _PERCENT:
        return "%"
    return {"price": "USD je Aktie", "shares_outstanding": "Mio. Stück"}.get(name, "Mio. USD")


def _scale(metric: str) -> float:
    return 1e6 if _unit(metric) in ("Mio. USD", "Mio. Stück") else 1


def derivation(e: SourceEntry) -> str:
    """Rechenweg in Q-Nummern, leer bei gemeldeten Werten und Kursen."""
    if e.operation in _STATISTIC_FUNCTIONS:
        return f"{STATISTIC_LABELS[e.operation]}({', '.join(e.inputs)})"
    if not e.operation:
        return ""
    return {"sum": " + ".join(e.inputs), "product": " × ".join(e.inputs), "ratio": " / ".join(e.inputs),
            "ev": "{} + {} − {}", "growth": "({0} − {1}) / {1}"}[e.operation].format(*e.inputs)


def _german_date(m: re.Match[str]) -> str:
    try:
        return fmt_date(m[0], "de")
    except ValueError:  # kein Kalenderdatum: bleibt stehen
        return m[0]


def readable(message: str) -> str:
    """Warnungstexte nennen Feldschlüssel, englische Namen, ISO-Daten und englische Zahlen; hier stehen Beschriftungen
    und deutsche Schreibweise (Muster aus `domain/quality.py`). Accession-Nummern passen auf kein Muster."""
    message = re.sub(r"(?<![\w-])\d{4}-\d{2}-\d{2}(?![\w-])", _german_date, message)
    message = re.sub(r"(?<== )-?\d{1,3}(?:,\d{3})+", lambda m: m[0].replace(",", "."), message)
    message = re.sub(r"=(-?\d+)\.(\d{2}) liegt", r"=\1,\2 liegt", message)  # Ausreißer: Wert und Spannbreite
    message = re.sub(r"\[(-?\d+)\.(\d{2}), (-?\d+)\.(\d{2})\]", r"[\1,\2; \3,\4]", message)
    message = re.sub(rf"\b({'|'.join(LABELS)})\b", lambda m: LABELS[m[1]], message)
    return re.sub(r"\bmarket\b", "Marktdaten", message.replace("EV/Revenue", "EV/Umsatz"))


def commentary_lines(commentary: StoredCommentary | None) -> list[str]:
    """Der gerenderte Kommentar oder ein fester Satz; nie der Rohtext des Modells."""
    if commentary is None:
        return ["Es liegt kein Kommentar vor."]
    if commentary.status == "accepted":
        return commentary.rendered.split("\n")
    return ["Der Kommentar wurde zurückgehalten, weil er sich nicht prüfen ließ."]


def _number_format(entry: SourceEntry, raw: bool = False) -> str:
    """Die Untergrenze („≥“) steckt im Format: die Zelle bleibt eine Zahl."""
    unit = entry.unit if raw else _unit(entry.metric)
    head, decimals, suffix = {"x": ("0", 1, '"x"'), "%": ("0", 1, "%"), "USD/share": ("#,##0", 2, ""),
                              "USD je Aktie": ("#,##0", 2, ""), "USD": ("#,##0", 0, ""),
                              "shares": ("#,##0", 0, "")}.get(unit, ("#,##0", 1, ""))
    if entry.value:  # ein Wert ungleich 0 erscheint nie als 0
        shown = entry.value if raw else entry.value * 100 if unit == "%" else entry.value / _scale(entry.metric)
        decimals = max(decimals, -Decimal(repr(round_nonzero(shown, decimals))).normalize().as_tuple().exponent)
    core = head + ("." + "0" * decimals if decimals else "") + suffix
    prefix = '"≥ "' if "lower_bound" in entry.flags else ""
    return f"{prefix}{core};{prefix}({core})"


def build_workbook(stored: StoredTable, index: SourceIndex, peer_set: ConfirmedPeerSet, proposal: Proposal,
                   commentary: StoredCommentary | None, notice: str) -> bytes:
    buffer = io.BytesIO()
    book = xlsxwriter.Workbook(buffer, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False,
                                        "strings_to_numbers": False})
    cache: dict[tuple, object] = {}

    def style(**props):
        props = {"font_name": "Arial", "font_size": 10, "valign": "top", **props}
        key = tuple(sorted(props.items()))
        if key not in cache:
            cache[key] = book.add_format(props)
        return cache[key]

    text, wrap, bold = style(), style(text_wrap=True), style(bold=True)
    head = style(bold=True, font_color="#FFFFFF", bg_color=_NAVY, text_wrap=True)
    section = style(bold=True, font_size=11, font_color=_NAVY, bottom=1, bottom_color=_NAVY)
    title_style = style(bold=True, font_size=16, font_color=_NAVY)
    q_link = style(font_size=8, font_color=_GREY, align="right")

    table = stored.compact
    companies = [(row["cik"], row["ticker"]) for row in (table["target"], *table["peers"])]
    names = {table["target"]["cik"]: table["target"]["name"], **{p.cik: p.name for p in peer_set.peers}}

    sheets = {}
    for title, widths in (("Übersicht", (22, 44, 13, 20, 70)),
                          ("Kennzahlen", (24, 13, *(14, 7) * len(companies))),
                          ("Multiples", (16, *(14, 7) * len(MULTIPLE_NAMES))),
                          ("Quellen", tuple(w for _, w in _SOURCE_COLUMNS)),
                          ("Hinweise", (14, 26, 14, 110))):
        ws = sheets[title] = book.add_worksheet(title)
        for col, width in enumerate(widths):
            ws.set_column(col, col, width)
        ws.hide_gridlines(2)
        ws.set_landscape()
        ws.set_paper(9)  # A4
        ws.fit_to_pages(1, 0)
        ws.set_footer("&L" + notice.replace("&", "&&") + "&R&A, Seite &P von &N")
        ws.write_string(0, 0, notice, style(italic=True, font_color=_NAVY))

    def page_title(ws, value):
        ws.set_row(1, 30)  # Luft unter dem Titel
        ws.write_string(1, 0, value, title_style)

    def heading(ws, row, labels, fmt=head):
        for col, label in enumerate(labels):
            ws.write_string(row, col, label, fmt)

    def paragraph(ws, row, first, last, value, width, fmt=wrap):
        """Umbrochener Text mit geschätzter Zeilenhöhe (Excel passt verbundene Zellen nicht selbst an)."""
        lines = sum(max(1, math.ceil(len(part) / width)) for part in value.split("\n"))
        ws.set_row(row, 14 * lines)
        if first != last:
            ws.merge_range(row, first, row, last, "", fmt)
        ws.write_string(row, first, value, fmt)

    # --- Hinweise zuerst: die „n. v.“-Zellen verlinken auf ihre Zeilen ---
    ws = sheets["Hinweise"]
    page_title(ws, "Hinweise")
    ws.write_string(2, 0, "Warnungen", section)
    heading(ws, 3, ("Nr.", "Stufe", "Firma", "Text"))
    row = 4
    for warning in stored.warnings:
        full = warning["full"]
        for col, value in enumerate((warning["id"], _SEVERITIES[full["severity"]], full["company"])):
            ws.write_string(row, col, value, text)
        paragraph(ws, row, 3, 3, readable(full["message"]), 120)
        row += 1
    if not stored.warnings:
        ws.write_string(row, 0, "Keine Warnungen.", text)
        row += 1
    ws.write_string(row + 1, 0, "Fehlende Werte", section)
    heading(ws, row + 2, ("Firma", "Kennzahl", "", "Grund"))
    row += 3
    gaps: dict[tuple[str | None, str], tuple[int, str]] = {}
    for gap in index.missing:
        ws.write_string(row, 0, gap.ticker or "Peers", text)
        ws.write_string(row, 1, _label(gap.metric), text)
        paragraph(ws, row, 3, 3, gap.reason, 120)
        gaps[gap.cik, gap.metric] = (row, gap.reason)
        row += 1
    if not index.missing:
        ws.write_string(row, 0, "Keine.", text)
        row += 1
    ws.write_string(row + 1, 0, "Fußnoten", section)
    row += 2
    for line in table_legend(table, "de"):
        paragraph(ws, row, 0, 3, line, 150)
        row += 1
    ws.write_string(row + 1, 0, "Kommentar", section)
    row += 2
    for line in commentary_lines(commentary):
        paragraph(ws, row, 0, 3, line, 150)
        row += 1

    # --- Zellpositionen, bevor Formeln auf sie verweisen ---
    positions: dict[tuple[str | None, str], tuple[str, int, int]] = {}
    row = 4
    for _, metrics in _GROUPS:
        row += 1
        for metric in metrics:
            for i, (cik, _) in enumerate(companies):
                positions[cik, metric] = ("Kennzahlen", row, 2 + 2 * i)
            row += 1
    first_stat = 4 + len(companies)
    for j, multiple in enumerate(MULTIPLE_NAMES):
        for i, (cik, _) in enumerate(companies):
            positions[cik, multiple] = ("Multiples", 4 + i, 1 + 2 * j)
        for k, stat in enumerate(STATISTIC_NAMES):
            positions[None, f"{multiple}.{stat}"] = ("Multiples", first_stat + k, 1 + 2 * j)

    def ref(entry: SourceEntry, sheet: str) -> str:
        target, r, c = positions[entry.cik, entry.metric]
        cell = xl_rowcol_to_cell(r, c)
        return cell if target == sheet else f"{target}!{cell}"

    def source_cell(entry: SourceEntry) -> str:
        return f"Quellen!F{_SOURCE_HEAD + int(entry.id[1:]) + 1}"

    def formula(entry: SourceEntry, sheet: str) -> str:
        inputs = [index.by_id(i) for i in entry.inputs]
        if entry.kind != "derived":
            scale = _scale(entry.metric)
            return f"={source_cell(entry)}" + (f"/{scale:.0f}" if scale != 1 else "")
        if entry.operation in _STATISTIC_FUNCTIONS:
            # ganze Peer-Spalte: „n. v.“ ist Text und zählt nicht, das Ziel steht darüber
            _, _, col = positions[entry.cik, entry.metric]
            letter = xl_col_to_name(col)
            return f"={_STATISTIC_FUNCTIONS[entry.operation]}({letter}6:{letter}{first_stat})"
        if entry.metric == "total_debt":
            return "=(" + "+".join(source_cell(i) for i in inputs) + ")/1000000"
        refs = [ref(i, sheet) for i in inputs]
        return "=" + {"sum": "{0}+{1}", "product": "{0}*{1}", "ev": "{0}+{1}-{2}", "ratio": "{0}/{1}",
                      "growth": "({0}-{1})/{1}"}[entry.operation].format(*refs)

    def value_cell(ws, sheet, row, col, cik, metric, **look):
        """Wert und rechts daneben die Q-Nummer; ohne Wert „n. v.“, Grund als Kommentar und Link auf die Hinweise."""
        entry = index.entry(cik, metric)
        if entry is None:
            gap_row, reason = gaps[cik, metric]
            ws.write_string(row, col, "n. v.", style(font_color=_GREY, align="right", **look))
            ws.write_comment(row, col, reason)
            ws.write_url(row, col + 1, f"internal:'Hinweise'!A{gap_row + 1}", style(
                font_size=8, font_color=_GREY, align="right", **look), "Hinweise")
            return
        body = formula(entry, sheet)
        # grün: Verweis auf ein anderes Blatt, schwarz: Rechnung auf diesem Blatt
        color = _GREEN if "!" in body else "#000000"
        ws.write_formula(row, col, body, style(num_format=_number_format(entry), font_color=color, **look),
                         entry.value / _scale(metric))
        ws.write_url(row, col + 1, f"internal:'Quellen'!A{_SOURCE_HEAD + int(entry.id[1:]) + 1}",
                     style(font_size=8, font_color=_GREY, align="right", **look), entry.id)

    # --- Kennzahlen ---
    ws = sheets["Kennzahlen"]
    page_title(ws, "Kennzahlen")
    ws.set_row(3, 14 * (1 + max(math.ceil(len(names[cik]) / 22) for cik, _ in companies)))
    centred = style(bold=True, font_color="#FFFFFF", bg_color=_NAVY, text_wrap=True, align="center")
    ws.write_string(3, 0, "Kennzahl", head)
    ws.write_string(3, 1, "Einheit", head)
    for i, (cik, ticker) in enumerate(companies):
        ws.merge_range(3, 2 + 2 * i, 3, 3 + 2 * i, "", centred)
        ws.write_string(3, 2 + 2 * i, f"{ticker}{' (Ziel)' if i == 0 else ''}\n{names[cik]}", centred)
    row = 4
    for group, metrics in _GROUPS:
        heading(ws, row, (group, "", *[""] * 2 * len(companies)), style(bold=True, font_color=_NAVY, bottom=1,
                                                                        bottom_color=_NAVY))
        row += 1
        for metric in metrics:
            line = {"bottom": 1, "bottom_color": _LINE}
            ws.write_string(row, 0, LABELS[metric], style(**line))
            ws.write_string(row, 1, _unit(metric), style(font_color=_GREY, **line))
            for i, (cik, _) in enumerate(companies):
                value_cell(ws, "Kennzahlen", row, 2 + 2 * i, cik, metric, **line,
                           **({"bg_color": _TINT} if i == 0 else {}))
            row += 1
    ws.freeze_panes(4, 2)
    ws.repeat_rows(3)

    # --- Multiples ---
    ws = sheets["Multiples"]
    page_title(ws, "Multiples")
    ws.write_string(3, 0, "Firma", head)
    for j, multiple in enumerate(MULTIPLE_NAMES):
        ws.merge_range(3, 1 + 2 * j, 3, 2 + 2 * j, "", centred)
        ws.write_string(3, 1 + 2 * j, LABELS[multiple], centred)
    rows = [(cik, f"{ticker} (Ziel)" if i == 0 else ticker, {"bg_color": _TINT} if i == 0 else {})
            for i, (cik, ticker) in enumerate(companies)]
    rows += [(None, STATISTIC_LABELS[s], {"bold": True} if s == "median" else {}) for s in STATISTIC_NAMES]
    for offset, (cik, label, look) in enumerate(rows):
        row = 4 + offset
        line = {"bottom": 1, "bottom_color": _LINE, **look}
        if row == first_stat:
            line.update(top=1, top_color=_NAVY)
        ws.write_string(row, 0, label, style(**line))
        for j, multiple in enumerate(MULTIPLE_NAMES):
            metric = multiple if cik else f"{multiple}.{STATISTIC_NAMES[row - first_stat]}"
            value_cell(ws, "Multiples", row, 1 + 2 * j, cik, metric, **line)
    row = first_stat + len(STATISTIC_NAMES)
    ws.write_string(row, 0, "Anzahl", text)
    for j, multiple in enumerate(MULTIPLE_NAMES):
        letter = xl_col_to_name(1 + 2 * j)
        count = sum(index.entry(cik, multiple) is not None for cik, _ in companies[1:])
        ws.write_formula(row, 1 + 2 * j, f"=COUNT({letter}6:{letter}{first_stat})", style(num_format="0"), count)
    ws.freeze_panes(4, 1)
    ws.repeat_rows(3)

    # --- Quellen ---
    ws = sheets["Quellen"]
    page_title(ws, "Quellen")
    heading(ws, _SOURCE_HEAD, [c for c, _ in _SOURCE_COLUMNS])
    ws.write_string(_SOURCE_HEAD, 5, "Wert", style(bold=True, font_color="#FFFFFF", bg_color=_NAVY, align="right"))
    for row, e in enumerate(index.entries, start=_SOURCE_HEAD + 1):
        fact = e.fact
        line = {"bottom": 1, "bottom_color": _LINE}
        cells = [e.id, e.ticker or "Peers", e.cik, _label(e.metric), _KINDS[e.kind], None,
                 _unit(e.metric) if e.kind == "derived" else {"shares": "Stück", "USD/share": "USD je Aktie"}.get(e.unit, e.unit),
                 *([fact.concept, fact.period_start, fact.period_end, fact.form_type,
                    fact.accession_number, fact.filed_date, fact.retrieved_at.strftime("%Y-%m-%d %H:%M UTC")]
                   if fact else [None] * 7),
                 f"{e.provider}, {e.price_date}" if e.provider else None, derivation(e)]
        for col, value in enumerate(cells):
            if value:
                ws.write_string(row, col, value, style(text_wrap=col == 15, **line))  # lange Rechenwege umbrechen
            else:
                ws.write_blank(row, col, None, style(**line))  # Linie über alle Spalten
        if e.kind == "derived":
            ws.write_formula(row, 5, "=" + ref(e, "Quellen"),
                             style(num_format=_number_format(e), font_color=_GREEN, **line), e.value / _scale(e.metric))
        else:
            ws.write_number(row, 5, e.value, style(num_format=_number_format(e, raw=True), font_color=_BLUE, **line))
        if e.url:
            ws.write_url(row, 16, e.url, style(font_color=_NAVY, underline=1, **line), "SEC")
        else:
            ws.write_blank(row, 16, None, style(**line))
    ws.freeze_panes(_SOURCE_HEAD + 1, 1)
    ws.repeat_rows(_SOURCE_HEAD)

    # --- Übersicht ---
    ws = sheets["Übersicht"]
    page_title(ws, f"Comparable Company Analysis: {table['target']['ticker']}")
    target = table["target"]
    facts = (("Ziel", f"{target['name']} ({target['ticker']}), CIK {target['cik']}"),
             ("Basis", basis_line(table, "de").removeprefix("Basis: ")),
             ("Peers bestätigt", peer_set.confirmed_at.strftime("%d.%m.%Y %H:%M UTC")),
             ("Erstellt", stored.table.created_at.strftime("%d.%m.%Y %H:%M UTC")))
    row = 3
    for label, value in facts:
        ws.write_string(row, 0, label, bold)
        paragraph(ws, row, 1, 4, value, 140)
        row += 1
    ws.write_string(row + 1, 0, "Peers", section)
    heading(ws, row + 2, ("Ticker", "Name", "CIK", "Herkunft", "Begründung (Modell-Einschätzung, nicht belegt)"))
    row += 3
    rationales = {p["cik"]: p["rationale"] for p in proposal.peers}
    for peer in peer_set.peers:
        line = style(text_wrap=True, bottom=1, bottom_color=_LINE)
        rationale = rationales.get(peer.cik)
        for col, value in enumerate((peer.ticker, peer.name, peer.cik,
                                     "vom Nutzer genannt" if rationale is None else "Vorschlag")):
            ws.write_string(row, col, value, line)
        ws.write_string(row, 4, rationale or "–", line)
        ws.set_row(row, 14 * max(math.ceil(len(peer.name) / 44), math.ceil(len(rationale or "–") / 75)))
        row += 1
    if stored.skipped_peers:
        ws.write_string(row + 1, 0, "Übersprungene Peers", section)
        row += 2
        for skipped in stored.skipped_peers:
            ws.write_string(row, 0, skipped["ticker"], text)
            paragraph(ws, row, 1, 4, skipped["reason"], 140)
            row += 1
    ws.write_string(row + 1, 0, "Lesehilfe", section)
    row += 2
    for mark, meaning, color in (("Blau", "Eingabewert aus der Quelle", _BLUE), ("Schwarz", "Formel", "#000000"),
                                 ("Grün", "Verweis auf ein anderes Blatt", _GREEN),
                                 ("≥", "Schuld möglicherweise unvollständig, kann Leasing enthalten", "#000000"),
                                 ("*", "angenähert (EBITDA als EBIT + D&A)", "#000000"),
                                 ("Q-Nummer", "Herkunft der Zahl im Blatt Quellen", _GREY)):
        ws.write_string(row, 0, mark, style(bold=True, font_color=color))
        ws.write_string(row, 1, meaning, text)
        row += 1

    sheets["Übersicht"].activate()
    book.close()
    return buffer.getvalue()
