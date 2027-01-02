"""L3 — Seiten der Oberfläche (TA-7): reine Funktionen → HTML-Text.

Jeder Wert geht durch `html.escape`; keine Inline-Styles und keine Inline-Skripte (CSP). Zahlen kommen allein aus dem
`SourceIndex` (`source_value`, wie im Anhang des One-Pagers), jede verlinkt auf ihre Quelle; fail-closed mit
`ProvenanceError`.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

from scout_research.domain.multiples import MULTIPLE_NAMES
from scout_research.export.excel import LABELS, STATISTIC_LABELS, _SEVERITIES, _label, derivation, readable
from scout_research.export.onepager import commentary_paragraphs, source_value
from scout_research.export.sources import ProvenanceError, SourceEntry, SourceIndex
from scout_research.tools.commentary import basis_line, table_legend
from scout_research.tools.sanitize import clean_text
from scout_research.tools.session import ConfirmedPeerSet, Proposal, StoredCommentary, StoredTable, ToolContext
from scout_research.tools.slots import fmt_date, fmt_value

RATIONALE_HEAD = "Begründung des Modells, nicht belegt"
MAX_PATH = 8
_COLUMNS = ("revenue", "enterprise_value", *MULTIPLE_NAMES)
_STEPS = (("/peers", "Peer-Gruppe"), ("/analyse", "Analyse"), ("/export", "Export"))
_NUMBER_WORDS = {1: "eine Firma", 2: "zwei Firmen", 3: "drei Firmen", 4: "vier Firmen", 5: "fünf Firmen"}
# Beispiel der Startseite: feste Texte, weil dort keine Sitzung läuft; test_ui prüft sie gegen die Demo-Analyse.
_EXAMPLE = (
    ("top", "ZZNV, EV/EBITDA*", "42,3x", "Enterprise Value / EBITDA*"),
    ("l1", "Enterprise Value", "148.000 Mio. USD", "Marktkapitalisierung + Gesamtschuld − Kasse"),
    ("l1", "EBITDA*", "3.500 Mio. USD", "EBIT + Abschreibungen (D&A)"),
    ("l2", "EBIT", "3.000 Mio. USD", "10-K, Geschäftsjahr 2025, Konzept OperatingIncomeLoss"),
    ("l2", "Abschreibungen (D&A)", "500 Mio. USD",
     "10-K, Geschäftsjahr 2025, Konzept DepreciationDepletionAndAmortization"),
)


@dataclass(frozen=True)
class Head:
    """Stand der Kopfzeile: aktueller Schritt, erreichte Schritte, läuft eine Sitzung."""

    current: str = ""
    reached: tuple[str, ...] = ()
    running: bool = False


def _esc(value: object) -> str:
    return html.escape(str(value))


def layout(title: str, body: str, head: Head) -> str:
    steps = []
    for i, (path, name) in enumerate(_STEPS, 1):
        mark = ' aria-current="step"' if path == head.current else ""
        label = f"{i}&ensp;{name}"
        steps.append(f'<a href="{path}"{mark}>{label}</a>' if path in head.reached else f"<span{mark}>{label}</span>")
    again = '<a class="again" href="/start">Neue Analyse</a>' if head.running else ""
    return f"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)} · Scout Research</title>
<link rel="stylesheet" href="/static/app.css">
<script src="/static/app.js" defer></script>
</head>
<body>
<header>
<div class="brand">Scout Research</div>
<nav aria-label="Ablauf">{"".join(steps)}</nav>
<div class="demo">{again}<span>Demo: Firmen und Zahlen sind erfunden</span></div>
</header>
{body}
</body>
</html>
"""


def message_page(title: str, text: str) -> str:
    """Fehlerseiten des Servers (403, 404, …): fester Text, nichts aus der Anfrage."""
    return layout(title, f'<main class="page"><h1>{_esc(title)}</h1><p class="sub">{_esc(text)}</p></main>', Head())


def _hidden(name: str, value: str) -> str:
    return f'<input type="hidden" name="{name}" value="{_esc(value)}">'


def _alert(message: str) -> str:
    return f'<p class="alert" role="alert">{_esc(message)}</p>' if message else ""


def start_page(head: Head, token: str, message: str, ticker: str) -> str:
    example = "".join(f'<div class="{cls}"><dt>{_esc(name)}</dt><dd>{_esc(value)}</dd><dd class="muted">{_esc(how)}</dd></div>'
                      for cls, name, value, how in _EXAMPLE)
    return layout("Start", f"""<main class="home">
<section class="ask">
<h1>Welche Firma willst du bewerten?</h1>
<p class="lead">Scout vergleicht sie mit ähnlichen börsennotierten Firmen und zeigt zu jeder Zahl, woher sie kommt.</p>
{_alert(message)}
<form method="post" action="/start">
{_hidden("token", token)}
<label for="tk">Ticker</label>
<div class="line"><input id="tk" name="ticker" type="text" value="{_esc(ticker)}" autocomplete="off">
<button class="primary" type="submit">Peers suchen</button></div>
<p class="muted hint">In der Demo gibt es {_esc(ticker)}, eine erfundene Firma.</p>
</form>
<ol class="steps">
<li><b>1</b><span>Scout schlägt Vergleichsfirmen vor, du entscheidest, wer dabei ist.</span></li>
<li><b>2</b><span>Gerechnet wird erst nach deiner Bestätigung.</span></li>
<li><b>3</b><span>Das Ergebnis nimmst du als One-Pager oder Excel mit.</span></li>
</ol>
</section>
<section class="trace"><h2>Beispiel: eine Zahl bis zur Quelle</h2><dl>{example}</dl>
<p class="muted">* EBITDA angenähert als EBIT + D&amp;A. Zahlen der Demo, erfunden.</p></section>
</main>""", head)


def failure_page(head: Head, title: str, texts: list[str]) -> str:
    body = "".join(f'<p class="notice">{_esc(t)}</p>' for t in texts)
    return layout(title, f"""<main class="page narrow failure">
<h1>{_esc(title)}</h1>
<div class="panelled">{body}<a class="button" href="/start">Neu beginnen</a></div>
</main>""", head)


# --- Peers ----------------------------------------------------------------------------------------------------------


def peers_page(head: Head, ctx: ToolContext, proposal: Proposal, peer_set: ConfirmedPeerSet | None, token: str,
               message: str, form: tuple[list[str], str] | None) -> str:
    """Offen: Auswahl mit Knöpfen; bestätigt (`peer_set`): schreibgeschützt."""
    candidates = ctx.candidate_sets.get(proposal.candidate_set_id)
    target = candidates.target if candidates else {}
    revenue = {c["cik"]: c.get("revenue_musd") for c in candidates.candidates} if candidates else {}
    offered = [*proposal.peers, *proposal.user_additions]
    if peer_set is not None:  # beim Bestätigen über den Ticker Ergänzte stehen nicht im Vorschlag
        known = {p["cik"] for p in offered}
        offered += [{"cik": p.cik, "ticker": p.ticker, "name": p.name} for p in peer_set.peers if p.cik not in known]
    chosen = {p.cik for p in peer_set.peers} if peer_set else set(form[0]) if form else {p["cik"] for p in offered}
    proposed = {p["cik"] for p in proposal.peers}

    rows = []
    for i, peer in enumerate(offered):
        cik, value = peer["cik"], revenue.get(peer["cik"])
        name = f'<b>{_esc(peer.get("ticker", "?"))}</b>&ensp;{_esc(peer.get("name", ""))}'
        if peer_set:
            mark = f'<span class="muted">{"bestätigt" if cik in chosen else "nicht dabei"}</span>'
        else:
            checked = " checked" if cik in chosen else ""
            mark = f'<input id="p{i}" type="checkbox" name="keep" value="{_esc(cik)}"{checked}>'
            name = f'<label for="p{i}">{name}</label>'
        note = peer.get("rationale", "") if cik in proposed else "vom Nutzer genannt"  # Regel wie excel.py
        shown = "n. v." if value is None else fmt_value("money", value, "de").removesuffix(" Mio. USD")
        rows.append(f'<tr><td>{mark}</td><th scope="row">{name}</th><td class="num">{shown}</td>'
                    f"<td>{_esc(note)}</td></tr>")

    year = target.get("fiscal_year")
    revenue_head = f"Umsatz {year}, Mio. USD" if year else "Umsatz, Mio. USD"
    table = (f'<div class="scroll"><table class="peers"><thead><tr><th scope="col">Dabei</th><th scope="col">Firma</th>'
             f'<th scope="col" class="num">{_esc(revenue_head)}</th><th scope="col">{RATIONALE_HEAD}</th></tr></thead>'
             f"<tbody>{''.join(rows)}</tbody></table></div>")

    excluded = "".join(
        f"<li><b>{_esc(x.get('ticker', '?'))}</b>&ensp;{_esc(x.get('name', ''))}"
        + (f'<br><span class="muted">{RATIONALE_HEAD}: {_esc(x["reason"])}</span>' if x.get("reason") else "") + "</li>"
        for x in proposal.exclusions)
    if excluded:
        table += f"<h2>Ausgeschlossen</h2><ul>{excluded}</ul>"
    warnings = "".join(f"<li>{_esc(clean_text(w.get('text', ''), 300))}</li>" for w in candidates.warnings) \
        if candidates else ""
    warnings = f'<ul class="warnings">{warnings}</ul>' if warnings else ""
    counts = candidates.counts if candidates else {}
    keys = ("sic_matches", "without_ticker", "not_in_revenue_frame", "outside_size_range")
    searched = ""
    if all(isinstance(counts.get(k), int) for k in keys):
        searched = (f"<details><summary>So wurde gesucht</summary><p>{counts['sic_matches']} Firmen mit demselben SIC-Code "
                    f"gefunden. {counts['without_ticker']} ohne Ticker, {counts['not_in_revenue_frame']} nicht im "
                    f"Umsatzvergleich, {counts['outside_size_range']} außerhalb der Größenspanne.</p></details>")

    if peer_set is None:
        n = len(chosen)
        label = "Peer-Gruppe bestätigen" if n == 0 or (form and form[1].strip()) else f"{n} {'Peer' if n == 1 else 'Peers'} bestätigen"
        body = f"""<form method="post" action="/confirm" id="peers">
{_hidden("token", token)}{_hidden("proposal_id", proposal.id)}
{table}
<div class="add"><label for="add">Weitere Firma ergänzen</label>
<input id="add" name="add" type="text" placeholder="Ticker" value="{_esc(form[1] if form else "")}" autocomplete="off"></div>
<div class="actions"><button class="primary" type="submit" id="confirm">{label}</button>
<button type="submit" formaction="/reject">Vorschlag verwerfen</button></div>
</form>"""
        word = _NUMBER_WORDS.get(len(proposal.peers), f"{len(proposal.peers)} Firmen")
        title = f"Mit wem vergleichen wir {target.get('name') or 'das Ziel'}?"
        sub = f"Scout schlägt {word} derselben Branche und ähnlicher Größe vor. Gerechnet wird erst, wenn du die Gruppe bestätigst."
    else:
        body = table
        count = len(peer_set.peers)
        title = f"Verglichen mit {count} {'Peer' if count == 1 else 'Peers'}"
        sub = "Du hast diese Gruppe bestätigt. Für eine andere Gruppe starte eine neue Analyse."
    return layout("Peer-Gruppe", f"""<main class="page">
<h1>{_esc(title)}</h1>
<p class="sub">{_esc(sub)}</p>
{_alert(message)}{warnings}
{body}
{searched}
</main>""", head)


# --- Analyse --------------------------------------------------------------------------------------------------------


def _gaps(index: SourceIndex) -> dict[str, object]:
    """Dieselben H-Nummern wie im One-Pager."""
    return {f"H{i}": m for i, m in enumerate(index.missing, 1)}


def _path(index: SourceIndex, target_cik: str, q: str) -> list[str]:
    known = {e.id for e in index.entries} | set(_gaps(index))
    path = q.split(",")
    if len(path) <= MAX_PATH and all(p in known for p in path):
        return path
    default = index.entry(target_cik, "ev_ebitda")
    return [default.id if default else index.entries[0].id]


def _name(ticker: str | None, metric: str) -> str:
    return f"{ticker}, {_label(metric)}" if ticker else _label(metric)


def _entry_name(e: SourceEntry) -> str:
    return _name(e.ticker, e.metric)


def _value(e: SourceEntry) -> str:
    return _esc(source_value(e))


def _kind(e: SourceEntry) -> str:
    if e.fact:
        return f"aus dem {e.fact.form_type}"
    return "Kurs" if e.kind == "market" else "berechnet"


def _panel(index: SourceIndex, path: list[str]) -> str:
    current = path[-1]
    gaps = _gaps(index)
    back = ""
    if len(path) > 1:
        previous = gaps.get(path[-2]) or index.by_id(path[-2])
        back = (f'<a class="p" href="/analyse?q={",".join(path[:-1])}">Zurück zu '
                f"{_esc(_name(previous.ticker, previous.metric))}</a>")

    if current in gaps:
        gap = gaps[current]
        return (f'{back}<p class="muted">Warum hier kein Wert steht</p><p class="name">{_esc(_name(gap.ticker, gap.metric))}</p>'
                f'<p class="value">n. v.</p><p class="rule">{_esc(gap.reason)}</p>'
                f'<p class="muted">Fehlender Wert {current}, gleiche Nummer im One‑Pager</p>')

    e = index.by_id(current)
    head = "So ist die Zahl entstanden" if e.inputs else "Hier endet der Weg: die Quelle"
    out = [back, f'<p class="muted">{head}</p><p class="name">{_esc(_entry_name(e))}</p><p class="value">{_value(e)}</p>']
    if e.inputs:
        inputs = [index.by_id(i) for i in e.inputs]
        if e.cik is None:  # Statistik: die Eingaben sind die Peers
            rule = f"{STATISTIC_LABELS[e.operation]}({', '.join(i.ticker for i in inputs)})"
        else:
            names = {i.id: _label(i.metric) for i in inputs}
            rule = re.sub(r"Q\d+", lambda m: names[m[0]], derivation(e))
        out.append(f'<p class="rule">= {_esc(rule)}</p><div class="inputs">')
        for i in inputs:
            label = _entry_name(i) if e.cik is None else _label(i.metric)
            out.append(f'<a class="r" href="/analyse?q={",".join([*path, i.id])}"><span>{_esc(label)}<br>'
                       f'<span class="muted">{_esc(_kind(i))}, {i.id}</span></span><span class="rv">{_value(i)}</span></a>')
        out.append("</div>")
    else:
        if e.fact:
            f = e.fact
            end = fmt_date(f.period_end, "de")
            period = (("Periode", f"{fmt_date(f.period_start, 'de')} bis {end}") if f.period_start else ("Stichtag", end))
            facts = (("XBRL-Konzept", f.concept), period, ("Formular", f.form_type), ("Accession", f.accession_number),
                     ("CIK", f.cik))
        else:
            facts = (("Herkunft", "Kursanbieter (Demo, erfunden)"), ("Kurs vom", fmt_date(e.price_date, "de")))
        out.append('<dl class="facts">' + "".join(f"<div><dt>{k}</dt><dd>{_esc(v)}</dd></div>" for k, v in facts) + "</dl>")
        if e.fact:  # kein Link zur SEC: die Einreichung ist erfunden
            out.append('<p class="muted">Bei echten Firmen führt von hier ein Link zum Original bei der SEC. '
                       "Die Demo-Einreichung ist erfunden.</p>")
    out.append(f'<p class="muted">Quelle {e.id}, gleiche Nummer im One‑Pager und in Excel</p>')
    return "".join(out)


def analysis_page(head: Head, stored: StoredTable, index: SourceIndex, commentary: StoredCommentary | None,
                  q: str) -> str:
    table = stored.compact
    target = table["target"]
    statistics = {s["multiple"]: s for s in table["statistics"]}
    path = _path(index, target["cik"], q)
    gap_ids = {(m.cik, m.metric): key for key, m in _gaps(index).items()}

    def number(cik: str | None, metric: str, present: bool) -> str:
        entry = index.entry(cik, metric) if present else None
        if present and entry is None:
            raise ProvenanceError(f"{metric}: Wert ohne Quelle")
        if not present and (cik, metric) not in gap_ids:
            raise ProvenanceError(f"{metric}: fehlender Wert ohne Grund")
        key = entry.id if entry else gap_ids[cik, metric]
        text = _value(entry).removesuffix(" Mio. USD") if entry else "n. v."
        cls = "n" if entry else "n nv"
        mark = ' aria-current="true"' if key == path[0] else ""
        return f'<a class="{cls}" href="/analyse?q={key}"{mark}>{text}</a>'

    # Marken der Fußnoten am Spaltenkopf wie im One-Pager
    columns = [LABELS["revenue"], LABELS["enterprise_value"],
               *(LABELS[m] + ("†" if statistics[m]["lower_bound"] else "") + ("‡" if statistics[m]["excluded"] else "")
                 for m in MULTIPLE_NAMES)]
    thead = '<th scope="col">Firma</th>' + "".join(f'<th scope="col">{_esc(c)}</th>' for c in columns)
    rows = []
    for i, row in enumerate((target, *table["peers"])):
        cells = "".join(f"<td>{number(row['cik'], m, row[m] is not None)}</td>" for m in _COLUMNS)
        mark = ' class="target"' if i == 0 else ""
        rows.append(f'<tr{mark}><th scope="row"><b>{_esc(row["ticker"])}</b><span class="muted">&ensp;'
                    f"{_esc(row['name'])}</span></th>{cells}</tr>")
    foot = []
    for name, label in (("median", "Peer-Median"), ("mean", "Mittel"), ("min", "Min"), ("max", "Max")):
        cells = "".join(f"<td>{number(None, f'{m}.{name}', statistics[m][name] is not None)}</td>" for m in MULTIPLE_NAMES)
        mark = ' class="median"' if name == "median" else ""
        foot.append(f'<tr{mark}><th scope="row">{label}</th><td></td><td></td>{cells}</tr>')
    counts = "".join(f"<td>{int(statistics[m]['n'])}</td>" for m in MULTIPLE_NAMES)
    foot.append(f'<tr class="count"><th scope="row">Anzahl Peers</th><td></td><td></td>{counts}</tr>')

    basis, legend = basis_line(table, "de"), table_legend(table, "de")
    text = "".join(f"<p>{_esc(line)}</p>" for line in commentary_paragraphs(commentary, basis, legend))
    if commentary is not None and commentary.status == "accepted":
        text += '<p class="muted">Text vom Modell. Die Zahlen hat der Code eingesetzt und geprüft, die Aussage selbst nicht.</p>'

    def warning(w: dict) -> str:
        full = w["full"]
        return (f'<li><b>{_esc(full["company"])}</b>&ensp;<span class="muted">{_esc(_SEVERITIES[full["severity"]])} '
                f'{_esc(w["id"])}</span><br>{_esc(readable(full["message"]))}</li>')

    loud = "".join(warning(w) for w in stored.warnings if w["full"]["severity"] != "info")
    quiet = [warning(w) for w in stored.warnings if w["full"]["severity"] == "info"]
    notes = f"<ul>{loud}</ul>" if loud else ""
    if quiet:
        notes += (f"<details><summary>{len(quiet)} {'Hinweis' if len(quiet) == 1 else 'Hinweise'}</summary>"
                  f"<ul>{''.join(quiet)}</ul></details>")
    notes = notes or "<p>Keine Warnungen.</p>"
    notes += "".join(f'<p class="muted">{_esc(line)}</p>' for line in legend)

    period = table["basis"]
    price = period.get("price_as_of")
    prices = f"Kurse vom {fmt_date(price, 'de')}" if price else "Kurse von verschiedenen Tagen"
    skipped = ", ".join(s["ticker"] for s in table.get("skipped_peers", []))
    sub = (f"Geschäftsjahr {period['target_fiscal_year']}, Periodenende {fmt_date(period['target_period_end'], 'de')}. "
           f"{prices}. Peer-Gruppe von dir bestätigt." + (f" Übersprungen: {skipped}." if skipped else ""))
    return layout("Analyse", f"""<div class="split">
<main>
<h1>{_esc(target['name'])} <span class="muted">{_esc(target['ticker'])}</span></h1>
<p class="muted">{_esc(sub)}</p>
<div class="caption"><h2>Bewertung im Vergleich</h2><span class="muted">Umsatz und Enterprise Value in Mio. USD. Jede Zahl ist anklickbar.</span></div>
<div class="scroll"><table class="comps"><thead><tr>{thead}</tr></thead><tbody>{"".join(rows)}</tbody><tfoot>{"".join(foot)}</tfoot></table></div>
<div class="below"><section class="comment"><h2>Einordnung</h2>{text}</section>
<section class="hints"><h2>Hinweise</h2>{notes}</section></div>
</main>
<aside id="panel" data-table="{_esc(stored.id)}" aria-label="Quelle der gewählten Zahl" aria-live="polite" tabindex="-1">{_panel(index, path)}</aside>
</div>""", head)


# --- Export ---------------------------------------------------------------------------------------------------------


def export_page(head: Head, entries: int) -> str:
    return layout("Export", f"""<main class="export">
<div class="choices">
<h1>Ergebnis mitnehmen</h1>
<p class="sub">Beide Dateien zeigen dieselben Zahlen mit denselben Quellennummern wie die Analyse.</p>
<section><h2>One-Pager</h2><p>Eine Seite zum Drucken oder als PDF, dahinter der Quellenanhang mit {entries} Einträgen.</p>
<a class="button primary" href="/export/one-pager" target="_blank" rel="noopener">One-Pager öffnen</a></section>
<section><h2>Excel</h2><p>Fünf Blätter: Übersicht, Kennzahlen, Multiples, Quellen, Hinweise. Die Formeln rechnen mit, wenn du Werte änderst.</p>
<a class="button" href="/export/excel" download>Excel herunterladen</a></section>
</div>
<div class="preview"><div class="frame"><iframe src="/export/one-pager" sandbox title="Vorschau des One-Pagers"></iframe></div></div>
</main>""", head)
