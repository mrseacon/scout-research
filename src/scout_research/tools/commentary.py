"""L3 — `submit_commentary`: Prüfung, Slot-Rendering und Pflichtbestandteile (Phase-3-Plan, Abschnitt 11; Schritt 6).

Ablauf einer Einreichung: Der Modelltext wird normalisiert (`numbercheck`), Slots werden aufgelöst (`slots`), alles
übrige wird nach nackten Zahlen abgesucht. Es gibt **alle** Probleme auf einmal zurück, damit eine Korrekturrunde
reicht. Bei Erfolg setzt der Code die Werte ein und hängt die festen Bestandteile an (Basiszeile, Fußnoten, nicht
angesprochene Warnungen); angezeigt wird nie der Modelltext. Zwei Korrekturrunden: bei der dritten Abweisung wird der
Kommentar zurückgehalten.

`check_text` ist dieselbe Prüfung für jeden anderen Modelltext (Rückfragen, Einleitung, Antworten); sie gilt seit
Entscheidung O1 B in jeder Sitzung, mit oder ohne Tabelle. Profile: `slot_text` (Slots erlaubt, Zahlen nur dort) und
`rationale` (Peer-Begründungen: weder Slots noch Zahlen).
"""

from __future__ import annotations

import bisect
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel

from scout_research.tools import payloads
from scout_research.tools.errors import fail
from scout_research.tools.numbercheck import (
    BreakText,
    Identifiers,
    Normalized,
    exempt_spans,
    has_trigger,
    hides,
    mask,
    minus_before,
    normalize,
    scan_numbers,
    unit_beside,
)
from scout_research.tools.schemas import SubmitCommentaryInput
from scout_research.tools.session import CommentaryState, StoredCommentary, StoredTable, ToolContext
from scout_research.tools.slots import (
    CheckSession,
    SlotFail,
    SlotOk,
    fmt_date,
    fmt_value,
    resolve_slot,
    ticker_pattern,
)

Profile = Literal["slot_text", "rationale"]
MAX_REJECTIONS = 3
"""Bei der dritten Abweisung (zwei Korrekturrunden, Q2) wird der Kommentar zurückgehalten."""
MARK_ORDER = "*†‡§"
REQUIRED_SEVERITIES = ("warning", "critical")
_CODE_ORDER = ("SLOT_UNKNOWN", "SLOT_VALUE_UNAVAILABLE", "NAKED_NUMBER", "INVALID_ARGUMENTS")


# --- Ergebnisse der Prüfung --------------------------------------------------------------------------------------


@dataclass
class Problem:
    code: str
    kind: str
    start: int
    end: int
    """Bereich im **Rohtext**, wie ihn das Modell geschrieben hat."""
    match: str
    hint: str
    reason: str | None = None

    def as_detail(self) -> dict[str, Any]:
        detail: dict[str, Any] = {"code": self.code, "kind": self.kind, "match": self.match[:80], "hint": self.hint}
        if self.reason:
            detail["reason"] = self.reason
        return detail


@dataclass
class CheckResult:
    problems: list[Problem]
    body: str | None
    """Gerenderter Text (Slots ersetzt); `None`, wenn es Probleme gibt oder das Profil keine Slots kennt."""
    marks: list[str] = field(default_factory=list)
    slots: list[dict[str, str]] = field(default_factory=list)
    """Je Slot: Rohtext und Feldpfad (Provenance, Trace)."""
    warning_markers: set[str] = field(default_factory=set)
    format_chars: int = 0
    extracted: list[dict[str, Any]] = field(default_factory=list)
    """Nur für den Trace (Plan 6, „Backstop“): je Zahl, die der Scan sieht, `start`/`end` im **Rohtext**, `kind`, `match`
    `status` (`violation` = Fundstelle der Prüfung, `exempt` = Zahl innerhalb einer Ausnahme, Klassen 1–6) und
    `exempt_span` (bei `exempt` der Rohtext der ganzen Ausnahmespanne, sonst `None`). Gültige Slots zählen nicht. Geht nie an das Modell, in Korrektur-Fakten, `Shown` oder Fehlerdetails."""

    @property
    def ok(self) -> bool:
        return not self.problems

    def primary_code(self) -> str:
        return min((p.code for p in self.problems), key=_CODE_ORDER.index)


# --- Slot-Konstrukte im Text -------------------------------------------------------------------------------------


@dataclass
class Construct:
    a: int
    b: int
    kind: str
    """slot | nested | unclosed | stray | alt"""
    inner: str = ""


_ALT_SINGLE = re.compile(r"\[(?:co|stat|basis|warn|fin|mkt)\s*:[^\[\]]*\]", re.IGNORECASE)
_ALT_BRACES = re.compile(r"\{\{[^{}]*\}\}")


def find_constructs(norm: str) -> list[Construct]:
    found: list[Construct] = []
    stack: list[list[Any]] = []
    i, n = 0, len(norm)
    while i < n - 1:
        pair = norm[i: i + 2]
        if pair == "[[":
            if stack:
                stack[-1][1] = True
            stack.append([i, False])
            i += 2
        elif pair == "]]":
            if stack:
                a, nested = stack.pop()
                if not stack:
                    found.append(Construct(a, i + 2, "nested" if nested else "slot", norm[a + 2: i]))
            else:
                found.append(Construct(i, i + 2, "stray"))
            i += 2
        else:
            i += 1
    if stack:
        a = stack[0][0]
        end = a + 2
        while end < n and not norm[end].isspace():
            end += 1
        found.append(Construct(a, end, "unclosed"))
    covered = [(c.a, c.b) for c in found]
    for pattern in (_ALT_SINGLE, _ALT_BRACES):
        for m in pattern.finditer(norm):
            if not any(a <= m.start() < b for a, b in covered):
                found.append(Construct(m.start(), m.end(), "alt"))
    return sorted(found, key=lambda c: c.a)


# --- Prüfung -----------------------------------------------------------------------------------------------------

_HINTS = {
    "digits": "Schreibe keine Zahl aus (auch Jahre, Daten und Quartale nicht); setze einen Slot oder lass sie weg.",
    "number_word": "Ein Zahlwort ist eine Zahl; nenne stattdessen die Unternehmen oder setze einen Slot.",
    "magnitude_word": "Größenordnungen wie „Milliarden“ sind Mengenangaben; setze einen Slot oder lass sie weg.",
    "ordinal": "Ränge wie „zweitgrößte“ sind gezählt; formuliere ohne Rang oder setze einen Slot.",
    "fraction_word": "Anteile in Worten sind Rechnungen; formuliere ohne Anteil.",
    "multiplicative": "Vergleiche wie „doppelt so hoch“ sind Rechnungen; formuliere ohne Faktor.",
}
_SYNTAX_HINT = ("Slots haben die Form [[co:<TICKER>:<feld>]], [[stat:<multiple>:<aggregat>]], [[basis:<feld>]], "
                "[[warn:<W-ID>]], [[fin:<financials_id>:<metrik>]] oder [[mkt:<TICKER>:<feld>]]: doppelte eckige "
                "Klammern, Doppelpunkte, keine Leerzeichen und nicht verschachtelt.")
# Erlaubnisliste neben einem Slot (Plan 11.4, O-55), zusätzlich zu Leerraum und Textanfang bzw. -ende
_ALLOWED_BEFORE = set("([„\"'“”‚‘’«»‹›:/*_|•`")
_ALLOWED_AFTER = set(")],;.:!?“\"'”‘’«»‹›-‐–—/*_|`")
_LONE_X = re.compile(r"(?<![^\W\d_])(?:[xX]|(?i:komma|comma|punkt|point|dot))(?![^\W\d_])")
"""„S x S“, „S Komma S“: Malzeichen und gesprochene Trenner sind zwischen zwei Slots kein Wort."""
_NARROW_SPACES = dict.fromkeys([*range(0x2000, 0x200B), 0x202F, 0x205F, 0x3000], " ")
"""Schmale Leerzeichen werden als normales gezeigt, sonst liest sich „5 5“ fast wie „5,5“. Längengleich."""
_MARKUP = "*_`"
"""Formatierung neben einem Slot verdeckt nichts: Geprüft wird das Zeichen dahinter („-**5**“ liest sich als Minus)."""


@lru_cache(maxsize=64)
def _trigger_terms(terms: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(t for t in dict.fromkeys(terms) if t and has_trigger(t))



def _is_space(ch: str) -> bool:
    return ch.isspace() and ch != "\u1680"  # das Ogham-Leerzeichen sieht wie ein Strich aus


def _adjacency_problems(norm: str, valid: list[tuple[Construct, SlotOk]]) -> list[tuple[int, int, str]]:
    """Slots dürfen mit ihrer Umgebung keine neue Zahl bilden (Plan 11.4): Direkt davor und dahinter steht nur Leerraum
    oder ein Zeichen der Erlaubnisliste. Zwischen zwei Slots braucht es einen Buchstaben, einen Zeilenwechsel, „|“ oder
    Leerraum mit Satzzeichen („44“, „5,5“ aus zweimal „5“). Erlaubte Zeichen verdecken nichts: Hinter ihnen darf weder
    davor ein Vorzeichen, Vergleichszeichen oder eine Währung noch dahinter ein Anteils- oder Währungszeichen stehen."""
    out: list[tuple[int, int, str]] = []
    paired_before: set[int] = set()
    paired_after: set[int] = set()
    for i in range(len(valid) - 1):
        left, right = valid[i][0], valid[i + 1][0]
        gap = norm[left.b: right.a]
        words = _LONE_X.sub("", gap)
        if not (any(ch.isalpha() or ch in "\n\u2028\u2029|" for ch in words)
                or (any(map(_is_space, gap)) and any(ch in ",;:.!?()/-–—•→·&" for ch in gap))):
            out.append((left.a, right.b, "Zwischen zwei Slots muss ein Wort, ein Zeilenwechsel, ein senkrechter Strich "
                                         "oder ein Satzzeichen mit Leerraum stehen."))
            paired_after.add(i)
            paired_before.add(i + 1)
    for i, (c, _) in enumerate(valid):
        k = c.a - 1  # Indizes statt `rstrip`: keine Textkopie je Slot
        while k >= 0 and norm[k] in _MARKUP:
            k -= 1
        if i not in paired_before and k >= 0:
            bad = not (_is_space(norm[k]) or norm[k] in _ALLOWED_BEFORE)
            if not bad:
                while k >= 0 and (norm[k] in _ALLOWED_BEFORE or hides(norm[k])):
                    k -= 1
                bad = k >= 0 and (unicodedata.category(norm[k]) in ("Sm", "Pd", "Sc"))
            if bad:
                out.append((k, c.b, "Vor einem Slot darf nur Leerraum, eine Klammer, ein Anführungszeichen, "
                                    "Doppelpunkt, Schrägstrich oder Formatierung stehen, dahinter kein Vorzeichen und "
                                    "keine Währung."))
            elif minus_before(norm, c.a):
                out.append((c.a, c.b, "Schreibe kein „minus“ vor einen Slot; das Vorzeichen steht im Wert."))
        k = c.b
        while k < len(norm) and norm[k] in _MARKUP:
            k += 1
        if i not in paired_after and k < len(norm):
            bad = not (_is_space(norm[k]) or norm[k] in _ALLOWED_AFTER)
            if not bad:
                while k < len(norm) and (norm[k] in _ALLOWED_AFTER or hides(norm[k])):
                    k += 1
                bad = k < len(norm) and (unicodedata.category(norm[k]) == "Sc" or norm[k] in "%‰‱٪")
            if bad:
                out.append((c.a, k + 1, "Nach einem Slot darf nur Leerraum, ein Satzzeichen, eine Klammer, ein "
                                        "Anführungszeichen, Strich oder Formatierung stehen, dahinter kein Anteils- "
                                        "oder Währungszeichen."))
    return out


def _unit_problems(norm: str, valid: list[tuple[Construct, SlotOk]],
                   reported: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Werte, die auf eine Ziffer enden (Anzahlen, Jahre, Daten), und Kurse jeder Sprache („350,00 USD“) dürfen durch den
    Text keine Einheit bekommen; beim Kurs steht die Währung schon im Wert, eine weitere ist erlaubt."""
    dated = re.compile(r"fiscal_year|price_as_of|period_end")  # Jahr oder Datum, keine Anzahl
    return [(c.a, c.b, "Schreibe hinter diesen Wert weder Skala noch Faktor noch Prozent." if "USD" in ok.text else
             "Dieser Wert hat keine Einheit: Schreibe weder Einheit noch Faktor dahinter und keine Währung davor.")
            for c, ok in valid
            if (ok.text[-1].isdigit() or ok.path.endswith(".price"))
            and not any(a <= c.a and c.b <= b for a, b, _ in reported) and unit_beside(norm, c.a, c.b, bool(dated.search(norm, c.a, c.b)),
                                                                          "USD" in ok.text)]


def _glued_zones(norm: str, slots: list[Construct]) -> list[tuple[int, int]]:
    """Je Slot der Bereich, in dem weder Leerraum noch Buchstabe noch „|“ vom Slot trennt."""
    def glued(ch: str) -> bool:
        return not (_is_space(ch) or ch.isalpha() or ch == "|")

    zones = []
    for c in slots:
        lo, hi = c.a, c.b
        while lo > 0 and glued(norm[lo - 1]):
            lo -= 1
        while hi < len(norm) and glued(norm[hi]):
            hi += 1
        zones.append((lo, hi))
    return zones


def _extracted_entry(n: Normalized, text: str, a: int, b: int, kind: str, status: str,
                     span: tuple[int, int] | None = None) -> dict[str, Any]:
    """Eintrag für `CheckResult.extracted`. `exempt_span` ist bei `exempt` der Rohtext der ganzen Ausnahmespanne
    („10-K“ zur Zahl „10“), damit der Trace ohne Bezugstext zeigt, ob die Ausnahme zu Recht griff."""
    ra, rb = n.raw_span(a, b)
    exempt_span = None if span is None else text[slice(*n.raw_span(*span))]
    return {"start": ra, "end": rb, "kind": kind, "match": text[ra:rb], "status": status, "exempt_span": exempt_span}


def _exempt_entries(n: Normalized, text: str, exempt: list[tuple[int, int]],
                    slots: list[tuple[int, int]]) -> list[dict[str, Any]]:
    """Zahlen innerhalb der Ausnahmen (Klassen 1–6) für den Trace. Jede Spanne wird für sich gescannt, damit die
    Zusammenführung benachbarter Funde in `scan_numbers` die Fundstellen der Prüfung nicht berührt; überlappende Spannen
    ergeben denselben Fund nur einmal, mit der längsten Spanne als `exempt_span`. Funde in gültigen Slots (etwa
    `[[warn:W1]]`) zählen nicht."""
    entries: dict[tuple[int, int], dict[str, Any]] = {}
    for a, b in sorted(set(exempt), key=lambda s: (s[0] - s[1], s[0])):
        for f in scan_numbers(n.norm[a:b]):
            fa, fb = a + f.start, a + f.end
            if any(sa < fb and fa < sb for sa, sb in slots):
                continue
            entries.setdefault((fa, fb), _extracted_entry(n, text, fa, fb, f.kind, "exempt", (a, b)))
    return list(entries.values())


def check_text(session: CheckSession, text: str, profile: Profile = "slot_text") -> CheckResult:
    n = normalize(text)
    norm = n.norm
    problems: list[Problem] = []

    def add(code: str, kind: str, a: int, b: int, hint: str, reason: str | None = None) -> None:
        ra, rb = n.raw_span(a, b)
        problems.append(Problem(code, kind, ra, rb, text[ra:rb], hint, reason))

    constructs = find_constructs(norm)
    valid: list[tuple[Construct, SlotOk]] = []
    invalid_spans: list[tuple[int, int]] = []
    adjacent: list[tuple[int, int, str]] = []
    if profile == "rationale":
        for c in constructs:
            add("INVALID_ARGUMENTS", "slot_markers_not_allowed", c.a, c.b, "In Begründungen sind weder Slots noch Zahlen erlaubt.")
    else:
        for c in constructs:
            outcome = resolve_slot(c.inner, session) if c.kind == "slot" else SlotFail("SLOT_UNKNOWN", c.kind, _SYNTAX_HINT)
            if isinstance(outcome, SlotOk):
                valid.append((c, outcome))
            else:
                invalid_spans.append((c.a, c.b))
                add(outcome.code, outcome.kind, c.a, c.b, outcome.hint, outcome.reason)
        adjacent = _adjacency_problems(norm, valid)
        for a, b, hint in [*adjacent, *_unit_problems(norm, valid, adjacent)]:
            add("SLOT_UNKNOWN", "slot_adjacent", a, b, hint)

    # Klasse 17 geht vor (Plan 11.2): eine Ausnahme gilt nie für eine Stelle, die aus einem Nicht-ASCII-Zeichen entstand
    exempt = [(a, b) for a, b in exempt_spans(norm, session.warning_ids, session.identifiers, _trigger_terms(tuple(session.terms)))
              if not any(a <= i < b for i in n.foreign_digits)]
    # Eine Ausnahme mit Ziffer, die am Slot klebt („S,5G“), ergäbe mit dem Wert eine neue Zahl: Dann gilt sie nicht.
    # Slots, die schon als `slot_adjacent` abgewiesen sind, brauchen keinen zweiten Befund.
    zones = _glued_zones(norm, [c for c, _ in valid if not any(a <= c.a and c.b <= b for a, b, _ in adjacent)])
    exempt = [(a, b) for a, b in exempt
              if not (any(ch.isdigit() for ch in norm[a:b]) and any(b >= lo and a <= hi for lo, hi in zones))]
    masked = BreakText(mask(norm, [*exempt, *[(c.a, c.b) for c, _ in valid]]), n.breaks)
    extracted: list[dict[str, Any]] = []
    for finding in scan_numbers(masked, invalid_spans):
        add("NAKED_NUMBER", finding.kind, finding.start, finding.end, _HINTS[finding.kind])
        extracted.append(_extracted_entry(n, text, finding.start, finding.end, finding.kind, "violation"))
    extracted += _exempt_entries(n, text, exempt, [(c.a, c.b) for c, _ in valid])
    extracted.sort(key=lambda e: (e["start"], e["end"], e["status"]))
    problems.sort(key=lambda p: (p.start, p.end, p.code))

    slots = [{"slot": text[n.raw_span(c.a, c.b)[0]: n.raw_span(c.a, c.b)[1]], "path": ok.path} for c, ok in valid]
    markers = {ok.warning_id for _, ok in valid if ok.warning_id}
    if problems or profile != "slot_text":
        return CheckResult(problems, None, slots=slots, warning_markers=markers, format_chars=n.format_chars,
                           extracted=extracted)
    body, marks = _render_body(n, valid, session)
    return CheckResult([], body, marks, slots, markers, n.format_chars, extracted)


def _render_body(n: Normalized, valid: list[tuple[Construct, SlotOk]], session: CheckSession) -> tuple[str, list[str]]:
    lang = session.language
    outside = mask(n.norm, [(c.a, c.b) for c, _ in valid])
    bounds = [(m.start(), m.end()) for m in re.finditer(r"[.!?](?=\s|$)|\n", outside)]
    ends = [e for _, e in bounds]
    starts = [s for s, _ in bounds]
    used: set[str] = set()
    pieces: list[str] = []
    pos = 0
    clean = n.clean.translate(_NARROW_SPACES)
    for c, ok in valid:
        lo = ends[bisect.bisect_right(ends, c.a) - 1] if bisect.bisect_right(ends, c.a) else 0
        k = bisect.bisect_left(starts, c.b)
        hi = starts[k] if k < len(starts) else len(outside)
        sentence = outside[lo:hi]
        text = ok.text + ok.marks
        used.update(ok.marks)
        extras: list[str] = []
        if ok.firm and not re.search(ticker_pattern(ok.firm), sentence):
            extras.append(ok.firm)
        if ok.price_date:
            extras.append(("Kurs vom " if lang == "de" else "price as of ") + fmt_date(ok.price_date, lang))
        if extras:
            text += f" ({', '.join(extras)})"
        ca, cb = n.clean_span(c.a, c.b)
        pieces += [clean[pos:ca], text]
        pos = cb
    pieces.append(clean[pos:])
    return "".join(pieces), [m for m in MARK_ORDER if m in used]


# --- Sitzungssicht für die Prüfung ------------------------------------------------------------------------------


_QUANTITY_TOKEN = re.compile(r"[0-9]+(?:[.,/][0-9]+)*(?:x|%|st|nd|rd|th|k|bn)?|(?:[QH]|FY|CY)[0-9]{1,4}", re.IGNORECASE)
"""Wort, das vollständig eine Menge, Ordnungszahl, ein Quartal oder Halbjahr ist. Die Skalenbuchstaben m/b/t fehlen mit Absicht:
„3M“ bleibt als Name Ausnahme und verliert sie über N2, wenn eine Einheit folgt."""


def _is_quantity(word: str) -> bool:
    """Ob ein Wort nach Abzug aller Randzeichen, die weder Buchstabe noch Ziffer noch „%“ sind („#1“, „-21“, „(Q3)“), ein
    Mengen-Token ist; „20/20“ gilt wie eine Ziffernfolge."""
    return bool(_QUANTITY_TOKEN.fullmatch(re.sub(r"^[^\w%]+|[^\w%]+$", "", word)))


def exempt_terms(strings: list[str | None]) -> list[str]:
    """Namen und Ticker der Sitzung, die selbst nach Zahlen aussehen („3M“, „1-800-Flowers“, „Five Below“): Sie sind
    Namen aus Tool-Ergebnissen, keine Mengen (Review F18). Ausgenommen wird der ganze Name, ein Einzelwort mit Ziffer,
    das selbst keine Menge ist (`_QUANTITY_TOKEN`; „3M“ ja, „21“, „10x“, „Q3“ nein), und jede Wortfolge aus mindestens zwei Wörtern, die einen Zahlwort-Treffer enthält („Five Below“). Ein
    einzelnes Zahlwort („five“) wird **nie** ausgenommen — sonst schaltete der Name einer Firma („Five Below“, Ticker
    FIVE) das Zahlwort im ganzen Text frei."""
    terms: list[str] = []
    for text in strings:
        if not text:
            continue
        words = [w.strip(".,;:()") for w in text.split()]
        if len(words) == 1 and _is_quantity(text):
            continue  # ein Name, der selbst nur eine Menge ist („21“, „Q3“), ist nie Ausnahme (TA-20.5 Runde 3, NIEDRIG a)
        terms.append(text)
        # Ein Einzelwort eines mehrteiligen Namens fällt weg, wenn es selbst eine Menge ist („21“, „7“, „10x“, „1st“, „Q3“):
        # „P/E liegt bei 21“, „rund 10x“ sind keine Namensnennung (TA-20.5, I-1, HOCH 1). Solche Wörter gelten nur in der
        # Wortfolge („10x Genomics“). Einzelwörter, die kein reines Mengen-Token sind („3M“, „Five9“, „8x8“,
        # „1-800-FLOWERS.COM“), bleiben (Korpus RA-02, RA-03); hinter oder vor einer Einheit verlieren sie die Prüfung in
        # `exempt_spans` (N2).
        if len(words) > 1:
            terms += [w for w in words if any(ch.isdigit() for ch in w) and not _is_quantity(w)]
        terms += [" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 2, len(words) + 1)
                  if has_trigger(" ".join(words[i:j]))]
    return [t for t in dict.fromkeys(terms) if t and has_trigger(t)]


def build_check_session(ctx: ToolContext, stored: StoredTable | None = None) -> CheckSession:
    """Die Sitzungsdaten, gegen die ein Modelltext geprüft wird. Ohne `stored` gilt die jüngste Tabelle der Sitzung."""
    if stored is None and ctx.tables:
        stored = next(reversed(ctx.tables.values()))
    table = stored.compact if stored is not None else None
    warning_ids = {w["id"] for w in table["warnings"]} if table else set()
    ciks: set[str] = {*ctx.mentions, *ctx.ambiguous_candidates}  # Kandidaten einer Rückfrage (V5), ohne Freigabe
    sics: set[str] = set(ctx.known_sic)
    names: list[str | None] = list(ctx.resolved_names.values())
    for cs in ctx.candidate_sets.values():
        warning_ids |= {w["id"] for w in cs.warnings}
        ciks |= {cs.target_cik, *[c["cik"] for c in cs.candidates]}
        sics |= {x for x in [cs.target.get("sic_code"), *[c.get("sic_code") for c in cs.candidates]] if x}
        names += cs.terms
    if table:
        for row in [table["target"], *table["peers"]]:
            ciks.add(row["cik"])
            names += [row["name"], row["ticker"]]
    accessions: set[str] = set()
    for fin in ctx.financials.values():
        ciks.add(fin.cik)
        for entry in fin.payload.get("values", {}).values():
            accessions |= {a for a in str(entry.get("accession_number", "")).split("+") if a}
    for result in ctx.market_data.values():
        src = result.get("shares_source") or {}
        accessions |= {a for a in str(src.get("accession_number", "")).split("+") if a}
    return CheckSession(
        language=ctx.output_language,
        table=table,
        table_id=stored.id if stored else None,
        financials={fid: f.payload for fid, f in ctx.financials.items()},
        market=dict(ctx.market_data),
        warning_ids=frozenset(warning_ids),
        # Kandidaten einer Rückfrage (V5) nur als GANZER Name, nie ihre Einzelwörter (I-1): „Group 7 Corp.“ gibt „7“ nicht frei
        terms=tuple(dict.fromkeys([*exempt_terms(names), *[n for n in ctx.ambiguous_candidates.values() if has_trigger(n)]])),
        identifiers=Identifiers(frozenset(ciks), frozenset(sics), frozenset(accessions)),
    )


# --- Feste Bestandteile (vom Code erzeugt, nie vom Modell) -------------------------------------------------------

_TEXTS = {
    "de": {
        "basis": "Basis: {target} (Ziel), GJ {fy}, Periodenende {end}; Kurse {prices}; {n} Peers, davon {m} mit EV-Multiples.",
        "prices_same": "vom {date}", "prices_mixed": "von verschiedenen Tagen",
        "skipped": " Übersprungen: {tickers}.",
        "fn_*": "* EBITDA angenähert als EBIT + D&A.",
        "fn_†": "† Schuld möglicherweise unvollständig erfasst (kann Leasing enthalten): {tickers}.",
        "fn_‡": "‡ Nicht in der Statistik enthalten: {items}.",
        "fn_‡_item": "{multiple} ohne {tickers}{reason}",
        "fn_§": "§ Die Kurse stammen von verschiedenen Tagen.",
        "unaddressed": "Im Kommentar nicht angesprochene Warnungen (vom System ergänzt):",
        "withheld": ("Kommentar zurückgehalten: Er enthielt wiederholt Zahlen oder Slots, die sich nicht prüfen ließen. "
                     "Angezeigt werden die Tabelle und die Warnungen."),
        "warnings": "Warnungen:",
        "target": "Ziel", "stat": {"min": "Min", "median": "Median", "mean": "Mittel", "max": "Max"},
        "no_warnings": "Keine Warnungen.",
    },
    "en": {
        "basis": "Basis: {target} (target), FY {fy}, period end {end}; prices {prices}; {n} peers, {m} with EV multiples.",
        "prices_same": "as of {date}", "prices_mixed": "from different dates",
        "skipped": " Skipped: {tickers}.",
        "fn_*": "* EBITDA approximated as EBIT + D&A.",
        "fn_†": "† Debt possibly incomplete (may include leases): {tickers}.",
        "fn_‡": "‡ Not included in the statistic: {items}.",
        "fn_‡_item": "{multiple} without {tickers}{reason}",
        "fn_§": "§ The prices are from different dates.",
        "unaddressed": "Warnings not addressed in the commentary (added by the system):",
        "withheld": ("Commentary withheld: it repeatedly contained numbers or slots that could not be verified. The table "
                     "and the warnings are shown instead."),
        "warnings": "Warnings:",
        "target": "Target", "stat": {"min": "Min", "median": "Median", "mean": "Mean", "max": "Max"},
        "no_warnings": "No warnings.",
    },
}


def basis_line(table: dict[str, Any], lang: str) -> str:
    """Feste Basiszeile (O5 B): Ziel, Periode, Kursdatum, Anzahl Peers — vom Code aus der Tabelle."""
    t = _TEXTS[lang]
    basis = table["basis"]
    prices = (t["prices_same"].format(date=fmt_date(basis["price_as_of"], lang)) if basis.get("price_as_of")
              else t["prices_mixed"])
    line = t["basis"].format(target=table["target"]["ticker"], fy=basis["target_fiscal_year"],
                             end=fmt_date(basis["target_period_end"], lang), prices=prices, n=basis["n_peers"],
                             m=basis["n_peers_with_ev_multiples"])
    skipped = [s["ticker"] for s in table.get("skipped_peers", [])]
    return line + (t["skipped"].format(tickers=", ".join(skipped)) if skipped else "")


def _footnotes(table: dict[str, Any], marks: list[str], used_stats: list[str], lang: str) -> list[str]:
    t = _TEXTS[lang]
    idx = 0 if lang == "de" else 1
    lines: list[str] = []
    for mark in marks:
        if mark == "†":
            tickers = sorted({x for s in table["statistics"] if s["multiple"] in used_stats for x in s["lower_bound"]})
            lines.append(t["fn_†"].format(tickers=", ".join(tickers)))
        elif mark == "‡":
            rows = {r["ticker"]: r for r in [table["target"], *table["peers"]]}
            items = []
            for s in table["statistics"]:
                if s["multiple"] in used_stats and s["excluded"]:
                    why = {rows[x]["excluded"].get(s["multiple"]) for x in s["excluded"] if x in rows} - {None}
                    reason = f" ({'; '.join(sorted(why))})" if why else ""
                    items.append(t["fn_‡_item"].format(multiple=payloads.MULTIPLE_LABELS[s["multiple"]][idx],
                                                       tickers=", ".join(s["excluded"]), reason=reason))
            lines.append(t["fn_‡"].format(items="; ".join(items)))
        else:
            lines.append(t[f"fn_{mark}"])
    return lines


def _warning_line(warning: dict[str, Any], lang: str) -> str:
    who = warning["company"] if not (warning["company"] == "Peer-Set" and lang == "en") else "peer set"
    return f"- [{warning['id']}: {who}] ({warning['severity']}) {payloads.warning_text(warning.get('kind'), warning.get('params', {}), lang)}"


def assemble_commentary(table: dict[str, Any], result: CheckResult, missing: list[str], lang: str) -> str:
    """Basiszeile, gerenderter Text, Fußnoten und der Block nicht angesprochener Pflichtwarnungen (O4 D)."""
    t = _TEXTS[lang]
    used_stats = [m.group(1) for s in result.slots if (m := re.match(r"statistics\[(\w+)\]", s["path"]))]
    parts = [basis_line(table, lang), "", result.body or ""]
    notes = _footnotes(table, result.marks, used_stats, lang)
    if notes:
        parts += ["", *notes]
    if missing:
        by_id = {w["id"]: w for w in table["warnings"]}
        parts += ["", t["unaddressed"], *[_warning_line(by_id[i], lang) for i in missing]]
    return "\n".join(parts)


def _cell(row: dict[str, Any], name: str, lang: str) -> str:
    value = row.get(name)
    if value is None:
        return "–"
    kind = "money" if name in ("revenue", "ebit", "ebitda", "enterprise_value") else "multiple"
    text = fmt_value(kind, value, lang)
    if (name == "enterprise_value" or name.startswith("ev_")) and row.get("ev_is_lower_bound"):
        text = "≥ " + text
    return text + ("*" if name in ("ebitda", "ev_ebitda") and row.get("ebitda_approximated", True) else "")


def render_table(table: dict[str, Any], lang: str) -> str:
    """Die Comps-Tabelle als deterministischer Text (Kopfzeile, Ziel, Peers, Statistikzeilen), nur aus den gespeicherten
    Werten des Codes. Gemeinsam genutzt von `render_withheld` und der CLI."""
    t = _TEXTS[lang]
    columns = ["revenue", "ebit", "ebitda", "enterprise_value", "ev_revenue", "ev_ebitda", "ev_ebit", "pe"]
    idx = 0 if lang == "de" else 1
    names = {"revenue": ("Umsatz", "Revenue")[idx], "ebit": "EBIT", "ebitda": "EBITDA", "enterprise_value": "Enterprise Value",
             **{m: labels[idx] for m, labels in payloads.MULTIPLE_LABELS.items()}}
    head = ["Ticker", ("Periodenende", "Period end")[idx], *(names[c] for c in columns)]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for label, row in [(f"{table['target']['ticker']} ({t['target']})", table["target"]), *[(p["ticker"], p) for p in table["peers"]]]:
        lines.append("| " + " | ".join([label, fmt_date(row["period_end"], lang), *[_cell(row, c, lang) for c in columns]]) + " |")
    for agg in ("min", "median", "mean", "max"):
        cells = {s["multiple"]: (fmt_value("multiple", s[agg], lang) + f" (n = {s['n']})") if s.get(agg) is not None else "–"
                 for s in table["statistics"]}
        lines.append("| " + " | ".join([t["stat"][agg], "", "", "", "", "", *[cells.get(m, "–") for m in ("ev_revenue", "ev_ebitda", "ev_ebit", "pe")]]) + " |")
    return "\n".join(lines)


def table_legend(table: dict[str, Any], lang: str) -> list[str]:
    """Fußnotenlegende zur Tabelle: nur die Marken, die in dieser Tabelle vorkommen (`*` angenähertes EBITDA, `†` Untergrenzen
    in der Statistik, `‡` ausgeschlossene Werte, `§` Kurse von verschiedenen Tagen)."""
    rows = [table["target"], *table["peers"]]
    marks = []
    if any(r.get("ebitda_approximated", True) and (r.get("ebitda") is not None or r.get("ev_ebitda") is not None) for r in rows):
        marks.append("*")
    if any(s["lower_bound"] for s in table["statistics"]):
        marks.append("†")
    if any(s["excluded"] for s in table["statistics"]):
        marks.append("‡")
    if not table["basis"].get("price_as_of"):
        marks.append("§")
    return _footnotes(table, marks, [s["multiple"] for s in table["statistics"]], lang)


def render_warnings(table: dict[str, Any], lang: str) -> list[str]:
    """Titel und Zeilen der Warnungsliste (oder „Keine Warnungen.“)."""
    return [_TEXTS[lang]["warnings"], *([_warning_line(w, lang) for w in table["warnings"]] or [_TEXTS[lang]["no_warnings"]])]


def render_withheld(table: dict[str, Any], lang: str) -> str:
    """Hinweis „Kommentar zurückgehalten“, deterministisch gerenderte Tabelle und Warnungsliste (Plan, Abschnitt 3)."""
    t = _TEXTS[lang]
    lines = [t["withheld"], "", basis_line(table, lang), "", render_table(table, lang)]
    lines += ["", *render_warnings(table, lang)]
    return "\n".join(lines)


# --- submit_commentary ------------------------------------------------------------------------------------------


class SubmitCommentaryResult(BaseModel):
    status: str
    slots_used: int
    warnings_addressed: list[str]
    warnings_not_addressed: list[str]


def submit_commentary(ctx: ToolContext, args: SubmitCommentaryInput) -> SubmitCommentaryResult:
    """Prüft und rendert den Kommentar zu einer Comps-Tabelle. Abweisungen sind normale Tool-Fehler; die dritte
    Abweisung hält den Kommentar zurück (`COMMENTARY_WITHHELD`)."""
    stored = ctx.lookup("comps_table", args.comps_table_id, ctx.tables)
    state = ctx.commentary_state.setdefault(stored.id, CommentaryState())
    if state.withheld:
        raise fail("COMMENTARY_WITHHELD")
    session = build_check_session(ctx, stored)
    result = check_text(session, args.text, "slot_text")
    attempt = state.rejections + 1
    log: dict[str, Any] = {"event": "commentary", "comps_table_id": stored.id, "attempt": attempt, "raw_text": args.text,
                           "slots": result.slots, "problems": [p.as_detail() for p in result.problems],
                           "format_chars": result.format_chars, "extracted": result.extracted}
    ctx.commentary_log.append(log)

    if result.problems:
        state.rejections += 1
        if state.rejections >= MAX_REJECTIONS:
            state.withheld = True
            log["action"] = "withheld"
            ctx.commentaries[stored.id] = StoredCommentary(
                stored.id, "withheld", render_withheld(stored.compact, session.language), args.text, attempt)
            raise fail("COMMENTARY_WITHHELD")
        log["action"] = "rejected"
        raise fail(result.primary_code(), problems=[p.as_detail() for p in result.problems[:25]])

    table = stored.compact
    required = [w["id"] for w in table["warnings"] if w["severity"] in REQUIRED_SEVERITIES]
    addressed = [i for i in (w["id"] for w in table["warnings"]) if i in result.warning_markers]
    missing = [i for i in required if i not in result.warning_markers]
    rendered = assemble_commentary(table, result, missing, session.language)
    log.update(action="accepted" if attempt == 1 else "accepted_after_n", warnings_addressed=addressed,
               warnings_not_addressed=missing, rendered=rendered)
    ctx.commentaries[stored.id] = StoredCommentary(stored.id, "accepted", rendered, args.text, attempt, addressed, missing)
    return SubmitCommentaryResult(status="accepted", slots_used=len(result.slots), warnings_addressed=addressed,
                                  warnings_not_addressed=missing)

