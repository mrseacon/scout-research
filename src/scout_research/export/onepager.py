"""L3 — One-Pager als eigenständige, druckbare HTML-Datei mit Quellenanhang (TA-6c; Foundation Doc 8.4, 8.6).

Reine Funktion: Zahlen kommen aus `stored.compact` über `fmt_value` (dieselbe Darstellung wie im Chat), jede mit der
Q-Nummer des `SourceIndex`; der Anhang zeigt die Rohwerte aus dem Index, gerundet mit den Funktionen der Payloads. Jeder
Text geht durch `html.escape`, verlinkt werden nur Anker und die SEC-URL des Index.
"""

from __future__ import annotations

import html
import re

from scout_research.domain.multiples import MULTIPLE_NAMES
from scout_research.export.excel import (LABELS, STATISTIC_LABELS, _KINDS, _SEVERITIES, _label, _unit, commentary_lines,
                                         derivation, readable)
from scout_research.export.sources import STATISTIC_NAMES, ProvenanceError, SourceEntry, SourceIndex
from scout_research.tools import payloads
from scout_research.tools.commentary import _TEXTS, basis_line, table_legend
from scout_research.tools.session import StoredCommentary, StoredTable
from scout_research.tools.slots import fmt_date, fmt_value

_BAR = (("revenue", "money"), ("revenue_yoy", "pct"), ("ebitda", "money"), ("ebit_margin", "pct"),
        ("enterprise_value", "money"), ("net_income", "money"))
_LEAD_ORDER = ("ev_ebitda", "ev_revenue", "ev_ebit", "pe")
_DISPLAY = {"x": ("multiple", payloads.one_decimal), "%": ("pct", payloads.pct), "USD je Aktie": ("price", payloads.price),
            "Mio. USD": ("money", payloads.musd), "Mio. Stück": ("shares", payloads.mio_shares)}
"""Einheit → Darstellung und Rundung der Payloads: Der Anhang zeigt dieselbe Zahl wie Seite 1."""

_CSS = """
@page { size: A4 portrait; margin: 13mm; }
* { box-sizing: border-box; }
body { margin: 0; color: #1a1d23; background: #fff; font: 9pt/1.4 -apple-system, "Segoe UI", Helvetica, Arial, sans-serif;
  font-variant-numeric: tabular-nums; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
main { max-width: 210mm; margin: 0 auto; padding: 13mm; }
header { display: flex; justify-content: space-between; gap: 8mm; border-bottom: 1.5pt solid #1F3A5F; padding-bottom: 3mm; }
h1 { margin: 0; font-size: 17pt; font-weight: 600; color: #1F3A5F; }
h2 { margin: 5mm 0 2mm; font-size: 10pt; color: #1F3A5F; }
p { margin: 0 0 1.5mm; }
.meta, .notice, .basis, .footnotes, dt, sup { color: #5F6B7A; }
.meta { text-align: right; white-space: nowrap; }
.company { font-size: 11pt; }
.notice, .basis, .footnotes { font-size: 7.5pt; }
.notice { margin-top: 1.5mm; }
.lead { margin: 5mm 0 4mm; font-size: 12pt; color: #1F3A5F; }
dl { display: grid; grid-template-columns: repeat(6, 1fr); gap: 3mm; margin: 0; padding: 2.5mm 0;
  border-top: .5pt solid #c9ced6; border-bottom: .5pt solid #c9ced6; }
dt { font-size: 7.5pt; }
dd { margin: 0; font-size: 10pt; white-space: nowrap; }
sup { font-size: 6pt; line-height: 0; margin-left: 1pt; }
a { color: inherit; text-decoration: none; }
.scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 1mm 1.5mm; border-bottom: .5pt solid #dde1e7; text-align: left; vertical-align: top; }
thead { display: table-header-group; }
thead th { color: #1F3A5F; border-bottom: 1pt solid #1F3A5F; font-weight: 600; }
tr { break-inside: avoid; }
.multiples th, .multiples td { white-space: nowrap; }
.multiples th:nth-child(2), .multiples td:nth-child(2) { white-space: normal; }
.multiples th:nth-child(n+3), .multiples td:nth-child(n+3) { text-align: right; }
.target { background: #eef2f8; }
.first-stat th, .first-stat td { border-top: 1pt solid #1F3A5F; }
.median { font-weight: 700; }
ul { margin: 0; padding-left: 4mm; }
.appendix { break-before: page; margin-top: 12mm; font-size: 7.5pt; }
.appendix th, .appendix td:nth-child(-n+2), .appendix a { white-space: nowrap; }
.appendix td:nth-child(5) { overflow-wrap: anywhere; }
.appendix th:nth-child(4), .appendix td:nth-child(4) { white-space: nowrap; text-align: right; }
.appendix a { color: #1F3A5F; }
@media screen and (max-width: 700px) { main { padding: 4mm; } dl { grid-template-columns: repeat(2, 1fr); } }
@media print { main { max-width: none; padding: 0; } .appendix { margin-top: 0; } .scroll { overflow: visible; } }
"""


def _esc(value: object) -> str:
    return html.escape(str(value))


def _ref(anchor: str) -> str:
    return f'<sup><a href="#{anchor.lower()}">{anchor}</a></sup>'


def _table(head: tuple[str, ...], rows: list[str], cls: str) -> str:
    cells = "".join(f"<th>{_esc(h)}</th>" for h in head)
    return f'<div class="scroll"><table class="{cls}"><thead><tr>{cells}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'


def source_value(e: SourceEntry) -> str:
    """Der Wert eines Quelleneintrags, gerundet wie in den Payloads; dieselbe Regel in Anhang und Oberfläche."""
    kind, rounded = _DISPLAY[_unit(e.metric)]
    value = ("≥ " if "lower_bound" in e.flags else "") + fmt_value(kind, rounded(e.value), "de")
    return value


def commentary_paragraphs(commentary: StoredCommentary | None, basis: str, legend: list[str]) -> list[str]:
    """Kommentarzeilen ohne Basiszeile und Fußnoten, die schon neben der Tabelle stehen."""
    # Basiszeile und Fußnoten stehen schon auf der Seite. Die Fußnoten des Kommentars (auch kürzere Fassungen) stehen hinter
    # seinem Text, vor den ergänzten Warnungen; nur dort wird gestrichen.
    lines = commentary_lines(commentary)
    unaddressed = _TEXTS["de"]["unaddressed"]
    cut = lines.index(unaddressed) if unaddressed in lines else len(lines)
    body, tail = lines[:cut], lines[cut:]
    # kürzere Fassungen gibt es nur bei Fußnoten mit Doppelpunkt; die übrigen zählen nur als ganze Zeile
    prefixes = tuple(line.split(":")[0] + ":" for line in legend if ":" in line)
    while body and (not body[-1].strip() or body[-1] in legend or body[-1].startswith(prefixes)):
        body.pop()
    return [line for line in (*body, *tail) if line.strip() and line != basis]


def build_onepager(stored: StoredTable, index: SourceIndex, commentary: StoredCommentary | None, notice: str) -> str:
    table = stored.compact
    target = table["target"]
    companies = (target, *table["peers"])
    statistics = {s["multiple"]: s for s in table["statistics"]}
    gaps = {(m.cik, m.metric): f"H{i}" for i, m in enumerate(index.missing, 1)}

    def number(cik: str | None, metric: str, kind: str, value: float | None) -> str:
        """Eine Zahl von Seite 1 mit Q-Nummer, ohne Wert „n. v.“ mit dem Verweis auf den Grund; sonst fail-closed."""
        if value is None:
            if (cik, metric) not in gaps:
                raise ProvenanceError(f"{metric}: fehlender Wert ohne Grund")
            return "n. v." + _ref(gaps[cik, metric])
        entry = index.entry(cik, metric)
        if entry is None:
            raise ProvenanceError(f"{metric}: Wert ohne Quelle")
        bound = "≥ " if "lower_bound" in entry.flags else ""
        return _esc(bound + fmt_value(kind, value, "de")) + _ref(entry.id)

    def lead() -> str:
        for multiple in _LEAD_ORDER:
            stat = statistics.get(multiple)
            if stat is None or target[multiple] is None or stat["median"] is None:
                continue
            value, median = target[multiple], stat["median"]
            shown = number(target["cik"], multiple, "multiple", value)
            peers = number(None, f"{multiple}.median", "multiple", median)
            head = f"{_esc(target['ticker'])} wird mit {shown} {_esc(LABELS[multiple])} bewertet"
            if any("lower_bound" in index.entry(cik, metric).flags
                   for cik, metric in ((target["cik"], multiple), (None, f"{multiple}.median"))):
                return (f"{head}, Peer-Median {peers} (n = {stat['n']}); der Vergleich ist nicht eindeutig, weil Werte "
                        "Untergrenzen sind.")
            # verglichen werden die angezeigten (gerundeten) Werte
            compared = (f"auf Höhe des Peer-Medians von {peers}" if value == median
                        else f"{'über' if value > median else 'unter'} dem Peer-Median von {peers}")
            return f"{head}, {compared} (n = {stat['n']})."
        return "Für kein Multiple liegen Zielwert und Peer-Median vor."

    bar = "".join(f"<div><dt>{_esc(LABELS[m])}</dt><dd>{number(target['cik'], m, kind, target[m])}</dd></div>"
                  for m, kind in _BAR)

    rows = []
    for i, row in enumerate(companies):
        cells = "".join(f"<td>{number(row['cik'], m, 'multiple', row[m])}</td>" for m in MULTIPLE_NAMES)
        mark = ' class="target"' if i == 0 else ""
        rows.append(f"<tr{mark}><th>{_esc(row['ticker'])}</th><td>{_esc(row['name'])}</td>{cells}</tr>")
    for i, name in enumerate(STATISTIC_NAMES):
        cells = "".join(f"<td>{number(None, f'{m}.{name}', 'multiple', statistics[m][name])}</td>" for m in MULTIPLE_NAMES)
        mark = " ".join([*(["first-stat"] if i == 0 else []), *(["median"] if name == "median" else [])])
        rows.append(f'<tr class="{mark}"><th>{STATISTIC_LABELS[name]}</th><td></td>{cells}</tr>')
    rows.append("<tr><th>n</th><td></td>" + "".join(f"<td>{statistics[m]['n']}</td>" for m in MULTIPLE_NAMES) + "</tr>")
    # Marken der Fußnoten am Spaltenkopf
    head = ("Ticker", "Name", *(LABELS[m] + ("†" if statistics[m]["lower_bound"] else "")
                                + ("‡" if statistics[m]["excluded"] else "") for m in MULTIPLE_NAMES))

    basis, legend = basis_line(table, "de"), table_legend(table, "de")
    text = "".join(f"<p>{_esc(line)}</p>" for line in commentary_paragraphs(commentary, basis, legend))

    def warning(w: dict) -> str:
        full = w["full"]
        return (f'<li class="warning">{_esc(w["id"])}, {_esc(_SEVERITIES[full["severity"]])}, {_esc(full["company"])}: '
                f'{_esc(readable(full["message"]))}</li>')

    loud = [warning(w) for w in stored.warnings if w["full"]["severity"] != "info"]
    info = len(stored.warnings) - len(loud)
    notes = f"<ul>{''.join(loud)}</ul>" if loud else ""
    if info:
        notes += f"<p>{'Dazu ' if loud else ''}{info} {'Hinweis' if info == 1 else 'Hinweise'} im Anhang.</p>"
    notes = notes or "<p>Keine Warnungen.</p>"

    price = table["basis"].get("price_as_of")
    prices = f"Kurse vom {fmt_date(price, 'de')}" if price else "Kurse von verschiedenen Tagen"

    def source(e: SourceEntry) -> str:
        value = source_value(e)
        if e.fact:
            f = e.fact
            end = fmt_date(f.period_end, "de")
            period = f"{fmt_date(f.period_start, 'de')} bis {end}" if f.period_start else f"zum {end}"
            origin = (f'{_esc(f.concept)}, {_esc(period)}, {_esc(f.form_type)}, CIK {_esc(f.cik)}, Accession '
                      f'<a href="{_esc(e.url)}">{_esc(f.accession_number)}</a>')
        elif e.provider:
            origin = _esc(f"{_KINDS[e.kind]}: {e.provider}, {fmt_date(e.price_date, 'de')}")
        else:
            origin = f"{_KINDS[e.kind]}: " + re.sub(r"Q\d+", lambda m: f'<a href="#{m[0].lower()}">{m[0]}</a>',
                                                   _esc(derivation(e)))
        return (f'<tr id="{e.id.lower()}"><td>{e.id}</td><td>{_esc(e.ticker or "Peers")}</td><td>{_esc(_label(e.metric))}</td>'
                f"<td>{_esc(value)}</td><td>{origin}</td></tr>")

    missing = [f'<tr id="h{i}"><td>H{i}</td><td>{_esc(m.ticker or "Peers")}</td><td>{_esc(_label(m.metric))}</td>'
               f"<td>n. v.</td><td>{_esc(m.reason)}</td></tr>" for i, m in enumerate(index.missing, 1)]
    columns = ("Nr.", "Firma", "Kennzahl", "Wert", "Herkunft")
    all_warnings = "".join(map(warning, stored.warnings))

    return f"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Comparable Company Analysis: {_esc(target['ticker'])}</title>
<style>{_CSS}</style>
</head>
<body>
<main>
<header>
<div><h1>Comparable Company Analysis</h1><p class="company">{_esc(target['name'])} ({_esc(target['ticker'])})</p></div>
<div class="meta"><p>{_esc(prices)}</p><p>Erstellt {stored.table.created_at.strftime('%d.%m.%Y')}</p></div>
</header>
<p class="notice">{_esc(notice)}</p>
<p class="basis">{_esc(basis)}</p>
<p class="lead">{lead()}</p>
<dl>{bar}</dl>
<h2>Multiples</h2>
{_table(head, rows, "multiples")}
<h2>Einordnung</h2>
{text}
<h2>Warnungen</h2>
{notes}
<div class="footnotes">{"".join(f"<p>{_esc(line)}</p>" for line in legend)}</div>
<section class="appendix">
<h2>Quellenanhang</h2>
{_table(columns, [source(e) for e in index.entries], "sources")}
<h2>Fehlende Werte</h2>
{_table((*columns[:4], "Grund"), missing, "gaps") if missing else "<p>Keine.</p>"}
<h2>Alle Warnungen</h2>
{f"<ul>{all_warnings}</ul>" if all_warnings else "<p>Keine Warnungen.</p>"}
</section>
</main>
</body>
</html>
"""
