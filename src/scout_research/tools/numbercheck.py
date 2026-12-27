"""L3 — Backstop gegen nackte Zahlen (Phase-3-Plan, Abschnitt 11.1/11.2; Schritt 6).

Reine Funktionen ohne Sitzungszugriff: Normalisierung des Modelltexts (mit Rückabbildung auf die Rohtext-Positionen),
die Ausnahmen der Klassen 1–6 (Formnamen, Warnungs-IDs, Listennummern, Namen der Sitzung, Fachbegriffe, Kennungen)
und der Scan nach Ziffern, Zahlwörtern und Größenordnungen in Worten (eine Grammatik, `_SIZE_RULES`). Kein typisierter Abgleich: seit Entscheidung O1 B darf in keinem Modelltext
eine Zahl stehen, die nicht aus einem Slot kommt.

Leitgedanke (Plan 11.2): Ein Durchlass (erfundene oder falsch zugeordnete Zahl) ist teuer und unsichtbar, ein
Fehlalarm kostet eine Korrekturrunde. Im Zweifel wird blockiert, außer die Ausnahme ist eng, geschlossen und häufig
nötig.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

PLACEHOLDER = ""
"""Ersatzzeichen für maskierte Bereiche (Slots, Ausnahmen): trennt Wörter und Zahlenfolgen, ist weder Ziffer noch
Buchstabe noch Leerraum."""


def hides(ch: str) -> bool:
    """Zeichen, das für den Leser nichts Trennendes zeigt: kombinierend (M*), Kategorie C* außer Zeilenumbruch und Tab,
    Braille-Leerzeichen U+2800, U+FFFC und U+1D159 (leer). Bei N2 und Listennummern verdeckt es keine Einheit."""
    return ch not in "\n\t" and (unicodedata.category(ch)[0] in "MC" or ch in "\u2800\ufffc\U0001d159")


# --- Normalisierung ----------------------------------------------------------------------------------------------


@dataclass
class Normalized:
    raw: str
    clean: str
    """Rohtext ohne unsichtbare Formatzeichen (Kategorie `Cf`, die unsichtbaren `Mn` aus `_INVISIBLE_MARKS`) und ohne
    Steuerzeichen (Kategorie `Cc` außer `\\n` und `\\t`); daraus wird gerendert."""
    clean_to_raw: list[int]
    norm: str
    """Für den Scan: NFKC, Ziffern aller Schriften als ASCII, andere Zahlzeichen als `9`."""
    norm_start: list[int]
    norm_end: list[int]
    format_chars: int
    foreign_digits: frozenset[int] = frozenset()
    """`norm`-Indizes der ASCII-Ziffern, die aus einem Nicht-ASCII-Zeichen entstanden sind (Plan 11.2, Klasse 17 geht
    vor: eine Ausnahme gilt nie für so eine Stelle)."""
    breaks: frozenset[int] = frozenset()
    """`norm`-Indizes, vor denen ein unsichtbares Zeichen oder Steuerzeichen entfernt wurde (TA-20.1, M1). Der Wortscan
    prüft zusätzlich eine Fassung, in der jede dieser Stellen eine Wortgrenze ist (`zwei\\rPeers`)."""

    def raw_span(self, a: int, b: int) -> tuple[int, int]:
        """Norm-Bereich [a, b) → Rohtext-Bereich."""
        start = self.clean_to_raw[self.norm_start[a]]
        last = self.norm_end[b - 1] - 1
        return start, self.clean_to_raw[last] + 1

    def clean_span(self, a: int, b: int) -> tuple[int, int]:
        return self.norm_start[a], self.norm_end[b - 1]


_MARK_DIGITS = frozenset({*range(0xA8E0, 0xA8EA), *range(0x11366, 0x1136D)})
"""Sichtbare Ziffern der Kategorie `Mn` (kombinierende Devanagari- und Grantha-Ziffern, die 17 `M*`-Zeichen mit `DIGIT`
im Namen). Sie hängen am Vorzeichen davor und ergeben dennoch eine Ziffer (Plan 11.1 Punkt 2, Klasse 17)."""

_PICTOGRAPH_NUMBERS = frozenset({
    0x1F51F,                    # Emoji „10“ (keine Unicode-Zahl, aber eine)
    0x1F4AF, 0x1F51E, 0x1F522,  # 💯, 🔞, 🔢
    *range(0x2680, 0x2686),     # Würfelflächen ⚀–⚅
    0x1F19B, *range(0x1F19D, 0x1F1A5),  # 🆛 3D … 🆤 120P (Namen mit Zahl; 1F19C, 1F1A5–1F1AC nennen keine)
})
"""Geschlossene Liste von Bildzeichen mit sichtbarer Zahl (Plan 11.1 Punkt 2, Klasse 17, Erweiterung). Sie zählen wie
`🔟` als Zahlzeichen und falten zu `9`."""


def _is_number_char(ch: str) -> bool:
    """Nicht-ASCII-Zeichen, das für den Leser eine Zahl zeigt."""
    return not ch.isascii() and (ch.isnumeric() or ord(ch) in _MARK_DIGITS or ord(ch) in _PICTOGRAPH_NUMBERS)


def _norm_char(ch: str) -> str:
    if ch.isascii():
        return ch
    if ord(ch) in _MARK_DIGITS or ord(ch) in _PICTOGRAPH_NUMBERS:
        return "9"
    if ch.isdecimal():  # arabisch-indisch, Devanagari, Fullwidth …
        return str(unicodedata.decimal(ch))
    if ch.isnumeric():  # Hoch-/Tiefstellung, Brüche, ①, Ⅻ, CJK …
        folded = unicodedata.normalize("NFKC", ch)
        return folded if folded.isascii() and folded.isdigit() else "9"
    if ch == "٫":
        return ","
    if ch == "٬":
        return "."
    return unicodedata.normalize("NFKC", ch)


_INVISIBLE_MARKS = frozenset(
    {*range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0), 0x034F, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x180F}
)
"""Unsichtbare Zeichen der Kategorie `Mn` ohne Zahlwert (Variantenzeichen U+FE00–U+FE0F und U+E0100–U+E01EF,
COMBINING GRAPHEME JOINER U+034F, Khmer U+17B4/U+17B5, mongolische Variantenzeichen U+180B–U+180D und U+180F). Sie werden wie `Cf` entfernt
und gezählt (Plan 11.1 Punkt 1): sonst zerreißen sie Zahlwörter und Ziffernfolgen und täuschen ein anderes Cluster vor."""


_INVISIBLE_LETTERS = frozenset({0x115F, 0x1160, 0x3164, 0xFFA0})
"""Unsichtbare Buchstaben der Kategorie `Lo` (Hangul-Füllzeichen, Default_Ignorable_Code_Point; TA-20.1, N-2)."""


def _is_unassigned_ignorable(cp: int) -> bool:
    """Nicht zugewiesene Default_Ignorable_Code_Points (Kategorie `Cn`): U+2065, U+FFF0–U+FFF8, U+E0000–U+E0FFF."""
    return cp == 0x2065 or 0xFFF0 <= cp <= 0xFFF8 or 0xE0000 <= cp <= 0xE0FFF


def _is_invisible(ch: str) -> bool:
    """Zeichen, das beim Lesen nichts zeigt oder die Ausgabe verändert: `Cf`, `_INVISIBLE_MARKS`, unsichtbare Buchstaben
    (`_INVISIBLE_LETTERS`), nicht zugewiesene Default-Ignorable-Zeichen und Steuerzeichen (`Cc`: C0, DEL, C1) außer
    Zeilenumbruch und Tab (TA-20, O-33; TA-20.1, N-2). Steuerzeichen werden entfernt, nicht durch Leerzeichen
    ersetzt: so wachsen zerrissene Zahlwörter (`zw\\x00ei`) wieder zusammen, und `\\r`, `\\x1b[K` oder `\\b` können im
    gezeigten Text keine Zeile überschreiben."""
    category = unicodedata.category(ch)
    return (category == "Cf" or ord(ch) in _INVISIBLE_MARKS or ord(ch) in _INVISIBLE_LETTERS
            or (category == "Cc" and ch not in "\n\t") or (category == "Cn" and _is_unassigned_ignorable(ord(ch))))


def normalize(raw: str) -> Normalized:
    clean_chars: list[str] = []
    clean_to_raw: list[int] = []
    format_chars = 0
    gap_before: set[int] = set()  # `clean`-Indizes, vor denen etwas entfernt wurde
    previous = -1
    for i, ch in enumerate(raw):
        if _is_invisible(ch):
            format_chars += 1
            continue
        if i > previous + 1:
            gap_before.add(len(clean_chars))
        previous = i
        clean_chars.append(ch)
        clean_to_raw.append(i)
    clean = "".join(clean_chars)

    norm: list[str] = []
    norm_start: list[int] = []
    norm_end: list[int] = []
    foreign_digits: set[int] = set()
    breaks: set[int] = set()
    i = 0
    while i < len(clean):
        if i in gap_before and norm:
            breaks.add(len(norm))
        j = i + 1
        while j < len(clean) and unicodedata.category(clean[j]).startswith("M"):
            j += 1
        cluster = clean[i:j]
        base = cluster[0]
        # Zahlzeichen mit angehängtem Zeichen laufen über `_norm_char` (Plan 11.1 Punkt 2, Klasse 17); NFKC faltet
        # sie nicht, und der Anhang würde sonst die Fundstelle verdecken. Die angehängten Zeichen entfallen im `norm`.
        if len(cluster) == 1 or _is_number_char(base):
            # sichtbare Ziffern unter den angehängten Zeichen (Mn) bleiben Ziffern
            folded = _norm_char(base) + "".join("9" for m in cluster[1:] if ord(m) in _MARK_DIGITS)
        else:
            folded = unicodedata.normalize("NFKC", cluster)
        for ch in folded:
            foreign = not base.isascii()
            if _is_number_char(ch):  # auch, was erst NFKC zum Zahlzeichen macht (`⼆` → `二`)
                ch, foreign = _norm_char(ch), True
            if foreign and "0" <= ch <= "9":
                foreign_digits.add(len(norm))
            norm.append(ch)
            norm_start.append(i)
            norm_end.append(j)
        i = j
    return Normalized(raw, clean, clean_to_raw, "".join(norm), norm_start, norm_end, format_chars,
                      frozenset(foreign_digits), frozenset(breaks))


# --- Ausnahmen (Klassen 1–6) --------------------------------------------------------------------------------------

_DASH = "-‐‑–"
FORM_NAMES = re.compile(
    rf"(?<![A-Za-z0-9])(?:10[{_DASH}]KT|10[{_DASH}]K|10[{_DASH}]Q|8[{_DASH}]K|6[{_DASH}]K|20[{_DASH}]F|40[{_DASH}]F|"
    rf"11[{_DASH}]K|S[{_DASH}][14]|DEF\s14A|Form\s[345])(?:/A)?(?![A-Za-z0-9])", re.IGNORECASE)
"""Klasse 1: geschlossene Liste, **mit** Bindestrich. „10K“ ohne Bindestrich ist eine Zahl (10.000)."""

_ID_TOKEN = re.compile(r"(?<![A-Za-z0-9])[WP][0-9]{1,3}(?![A-Za-z0-9])")
DOMAIN_TERMS = re.compile(r"(?<![A-Za-z0-9])(?:B2B2C|B2B|B2C|D2C|P2P|2D|3D|4G|5G)(?![A-Za-z0-9])")
"""Klasse 5 (O7): feste Liste, nur per Code erweiterbar. Produktnamen mit Ziffern gehören nicht dazu."""

_LIST_NUMBER = re.compile(r"[ \t]*(?:[-*+•][ \t]+)?(?P<n>[1-9][0-9]?)(?P<sep>[.)])(?=[ \t])")
"""Listennummer am Anfang einer Zeile; wird mit `match(norm, zeilenanfang)` benutzt (Zeilengrenzen: `_LINE_BREAKS`)."""
_LINE_BREAKS = "\n\u2028\u2029"
_LIST_BULLET = re.compile(r"[ \t]*[-*+•][ \t]+")
_SENTENCE_END = ".!?:"
_HEADING_WORDS = 3
"""Eine Überschrift als Vorzeile ist höchstens so lang; eine längere `#`-Zeile ist ein Satz und braucht ein Satzende."""
_CURRENCY_CODES = r"usd|eur|gbp|chf|jpy|cad|aud|sgd|hkd|cny"
_UNIT_CORE = (
    rf"(?:mio|mrd|tsd|us[\s\-]?(?:dollar|\$)|{_CURRENCY_CODES}|bn|mn|prozent|percent|million|billion|milliard|trillion|thousand|tausend|dollar|euro|cents?|"
    r"u\.s|x(?![^\W\d_])|(?:-?fach|mal|times)(?![^\W\d_])|[%$€£])")
"""Einheiten, Skalen, Währungen, Faktoren: gelten für die Listennummer **und** für N2."""
_COUNT_WORDS = (
    r"(?:(?:peers?|unternehmen|firmen|werte|companies|company)(?![^\W\d_])|"
    r"(?:quartal|halbjahr|jahr|platz|rang|quarter|place)(?:e|en|s)?(?![^\W\d_]))")
"""Mengen-, Zeit- und Rangwörter: nur für die Listennummer. Für N2 nicht: „3M Company“, „3M-Unternehmen“ sind Namensnennungen
(TA-20.5 Runde 3)."""
_UNIT_WORDS = rf"(?:{_UNIT_CORE}|{_COUNT_WORDS})"
_SLOT_UNIT = (
    r"(?:(?:mio|mrd|tsd|bn|mn|usd|eur|gbp|chf|jpy|cad|aud|sgd|hkd|cny|x|-?mal|times|cents?|euros?)(?!-?[^\W\d_])|"
    r"-?(?:fach|stellig|ziffrig)(?:e[mnrs]?)?(?![^\W\d_])|-?fold(?![^\W\d_])|"
    r"prozent(?!ual|satz|ang)|percent|million|billion|milliard|trillion|thousand|tausend|"
    r"(?:u\.?s\.?[\s\-]?)?dollar|us[\s\-]?\$|[%$€£]|"
    r"(?:teur|musd|mia|pp|(?-i:bps?|BPS))(?!-?[^\W\d_])|t€|bio\.|basis[\s\-]?(?:punkt|points?)|promille|"
    # einzelne Skalenbuchstaben, ohne „m. E.“, „M&A“, „B-Aktien“ und die Aufzählung „b)“ (nur klein: „(5 M)“ zählt)
    r"[kmb](?![^\W_]|-|&|(?<=(?-i:b))\)|\.[ \t]?\w\.))")
"""Einheiten hinter einem Wert ohne eigene Einheit: wie `_UNIT_CORE`, aber Kürzel nur als ganzes Wort („S Cadence“,
„S x-beliebige“, „S U.S. peers“, „S prozentual“ bleiben), dazu „-stellig“."""
_UNIT_AFTER_LIST_NUMBER = re.compile(rf"[ \t]+(?:{_UNIT_WORDS}|[*_`]+{_SLOT_UNIT})", re.IGNORECASE)
"""Einheit, Skala, Faktor oder Mengenwort hinter der Nummer: dann ist es eine Menge („3. Mal“, „12) Peers“), keine Listennummer."""
_ENDS_IN_NUMBER = re.compile(r"[0-9](?:[KkMmBbTt]|x|st|nd|rd|th)?$", re.IGNORECASE)
_QUANTITY_AFTER = re.compile(rf"(?:[\s\-]*{_UNIT_CORE}|(?:[^\w.,;:!?|]|_)*{_SLOT_UNIT})", re.IGNORECASE)
"""Hinter einem Namen: über Leerraum und Strich jede Einheit („3M Mio-Umsatz“), über andere Zeichen nur ganze Wörter
(„3M & Cadence“, „3M (U.S.)“ bleiben)."""
_SLOT_UNIT_AFTER = re.compile(
    rf"(?:[^\w.,;:!?(|]|_)*(?:{_SLOT_UNIT}|(?:mio|mrd|tsd|bn|mn|teur|musd|usd|eur|gbp|chf|jpy)-)", re.IGNORECASE)
"""Hinter einem Wert zählt das Kürzel auch vor einem Bindestrich („5 Mio-USD-Deal“); „CAD-Anbieter“ bleibt. Nicht für
Namen: „3M (USD-Basis)“."""
_CURRENCY_BEFORE = re.compile(rf"(?<![A-Za-z])(?:{_CURRENCY_CODES}|us-?\$|us-?dollars?|dollars?|euros?)$", re.IGNORECASE)
_CURRENCY_ANY = re.compile(
    rf"(?<![^\W\d_])(?:(?:{_CURRENCY_CODES})(?=(?:bn|mn|m|k|b)?(?![^\W\d_]))|euros?(?![^\W\d_])|"
    rf"(?:u\.?s\.?[\s\-]?)?dollars?(?![^\W\d_]))|(?:u\.?s\.?[\s\-]?)?\$|(?<![tT])€|£", re.IGNORECASE)
"""Währungen, die hinter einem Kurs stehen dürfen; „T€“ bleibt, es ist eine Skala."""
_MINUS_WORD = re.compile(r"(?<![^\W\d_])minus$", re.IGNORECASE)
_SIGNS_BEFORE = "+−±≈~≥≤<>="
_WRAP = "*_`\"'“”„‚‘’«»‹›([{"
"""Formatierung, Anführungszeichen und öffnende Klammern: verdecken weder Vorzeichen noch Währung."""
_COLON_BREAK = re.compile(r":[ \t*_`]*[\n\u2028\u2029]")
_WINDOW_ALNUM, _WINDOW_MAX = 24, 200
"""N2 liest je Seite nur ein Fenster: bis 24 Buchstaben oder Ziffern (kein Einheitenwort ist länger). Braucht das mehr als
200 Zeichen, gilt der Treffer als Menge."""
"""N2: Einheit, Skala, Währung, „x“ oder „%“ hinter einem Namenstreffer mit Ziffer, eine Währung davor („$3M“, „USD: 3M“)
oder ein Vorzeichen direkt davor. Zwischen Name und Einheit bzw. Währung zählen alle Zeichen außer Buchstaben, Ziffern und
Satz- und Tabellengrenzen (auch „:“ am Zeilenende davor, „:“ dahinter); Mengenwörter zählen hier nicht (HOCH 2, Runde 2 und 3)."""


def _currency_before(prefix: str) -> bool:
    """Währungszeichen oder -wort vor dem Namen, über die erlaubte Lücke hinweg."""
    prefix = _COLON_BREAK.split(prefix)[-1]  # nur was hinter der letzten Grenze steht
    i = len(prefix)
    while i and not (prefix[i - 1].isalnum() or prefix[i - 1] in ".,;!?|"):
        i -= 1
    return any(ch in "$€£" for ch in prefix[i:]) or bool(_CURRENCY_BEFORE.search(prefix[max(0, i - 12):i]))


def _currency_directly(prefix: str, dated: bool) -> bool:
    """Währung vor einem Slot: dazwischen weder Buchstabe noch Ziffer noch Satz- oder Tabellengrenze; bei Jahr und Datum
    (`dated`) trennt auch „(“ („in USD (2025)“)."""
    i, stop = len(prefix), ".,;:!?|(" if dated else ".,;:!?|"
    while i and not (prefix[i - 1].isalnum() or prefix[i - 1] in stop):
        i -= 1
    return any(ch in "$€£" for ch in prefix[i:]) or bool(_CURRENCY_BEFORE.search(prefix[max(0, i - 12):i]))


def _signed(prefix: str) -> bool:
    """Vorzeichen direkt vor dem Namen. „-“ zählt nur angeklebt („-3M“, nicht „- 3M“ und nicht „Nicht-3M“)."""
    head = prefix.rstrip(_WRAP)
    if head.endswith("-"):
        lead = head[:-1].rstrip(_WRAP)
        return not lead or lead[-1].isspace()
    return head.endswith(tuple(_SIGNS_BEFORE))


def _window(norm: str, i: int, step: int) -> str | None:
    """Fenster ab `i` nach rechts (`step` 1) oder links (-1); `None`, wenn es zu lang würde."""
    j, seen, end = i, 0, len(norm) if step > 0 else 0
    while j != end and seen < _WINDOW_ALNUM:
        seen += norm[j if step > 0 else j - 1].isalnum()
        j += step
        if abs(j - i) > _WINDOW_MAX:
            return None
    return norm[min(i, j):max(i, j)]


def _reads_as_quantity(norm: str, a: int, b: int) -> bool:
    """N2 für einen Namenstreffer `[a, b)`."""
    before, after = _window(norm, a, -1), _window(norm, b, 1)
    return (before is None or after is None
            or any(_QUANTITY_AFTER.match(rest) for rest in _readings(after))
            or any(_currency_before(head) or _signed(head) for head in _readings(before)))


def minus_before(norm: str, a: int) -> bool:
    """„minus“ vor `a`, nur durch Leerraum, Formatierung, Anführungszeichen oder öffnende Klammer getrennt."""
    while a and (norm[a - 1].isspace() or norm[a - 1] in _WRAP or hides(norm[a - 1])):
        a -= 1
    return any(_MINUS_WORD.search(rest) for rest in _readings(norm[max(0, a - 12):a]))


def unit_beside(norm: str, a: int, b: int, dated: bool = False, priced: bool = False) -> bool:
    """Ob neben `[a, b)`, einem Wert ohne eigene Einheit, eine Einheit dahinter oder eine Währung davor steht. Bei einem
    Kurs (`priced`, „USD 350.00“) zählt nur, was dahinter steht und keine Währung ist: Skala, Faktor, Prozent."""
    before, after = _window(norm, a, -1), _window(norm, b, 1)
    if priced:
        return after is None or any(_SLOT_UNIT_AFTER.match(_CURRENCY_ANY.sub(" ", rest)) for rest in _readings(after))
    return (before is None or after is None
            or any(_SLOT_UNIT_AFTER.match(rest) for rest in _readings(after))
            or any(_currency_directly(head, dated) for head in _readings(before)))


_CIK = re.compile(r"(?<![A-Za-z0-9])CIK[  ]+(?P<v>[0-9]{10})(?![0-9])")
_SIC = re.compile(r"(?<![A-Za-z0-9])SIC(?:-Code)?[  ]+(?P<v>[0-9]{4})(?![0-9])")
_ACCESSION = re.compile(r"(?<![0-9])[0-9]{10}-[0-9]{2}-[0-9]{6}(?![0-9])")


@dataclass(frozen=True)
class Identifiers:
    """Kennungen, die in Tool-Ergebnissen der Sitzung vorkommen (Klasse 6)."""

    ciks: frozenset[str] = frozenset()
    sic_codes: frozenset[str] = frozenset()
    accessions: frozenset[str] = frozenset()


def _list_number_spans(norm: str) -> list[tuple[int, int]]:
    """Listennummern (Klasse 3): „1.“/„1)“ am Zeilenanfang, auch hinter einem Aufzählungszeichen. Eine Nummer gilt nur, wenn
    (1) die Zeile davor fehlt (Textanfang), leer ist, auf `. ! ? :` endet, eine Überschrift (`#`) ist oder selbst eine
    Listenzeile ist, UND (2) die Nummern eine Folge bilden: die erste eines Blocks ist 1, jede weitere die vorige + 1
    (TA-20.5, Fable-Review). Fett- und Kursivzeichen (`*`, `_`) und `#` zählen bei der Vorzeile nicht mit
    („**Einordnung:**“). Ein Block besteht aus aufeinanderfolgenden Listenzeilen (nummeriert oder mit Aufzählungszeichen);
    Leerzeilen und eingerückte Fortsetzungszeilen halten ihn offen, jede andere Textzeile beendet ihn. Eingerückte Nummern
    bilden einen eigenen Unterblock je Einrückung, die äußere Folge läuft danach weiter. Fortsetzungszeilen ersetzen die
    Vorzeilen-Bedingung nicht (im Zweifel keine Ausnahme). Eine Einheit, ein Faktor oder ein Mengenwort hinter der Nummer
    („17. Peers“) nimmt ihr die Ausnahme; eine solche Zeile beendet alle Blöcke. Zeilengrenzen sind `\\n`, U+2028 und
    U+2029. Hinter der Nummer zählt auch die Einheit, die erst ohne verdeckende Zeichen (`hides`) sichtbar wird.
    Gedeckt wird nur der ASCII-Text der Nummer; Nicht-ASCII-Ziffern nimmt der Aufrufer aus (Klasse 17)."""
    spans: list[tuple[int, int]] = []
    expected: dict[int, int] = {}  # Einrückung -> nächste Nummer des offenen Blocks
    prev = ""  # vorige Zeile
    starts = [0] + [i + 1 for i, ch in enumerate(norm) if ch in _LINE_BREAKS]
    for k, start in enumerate(starts):
        end = starts[k + 1] - 1 if k + 1 < len(starts) else len(norm)
        line = norm[start:end]
        m = _LIST_NUMBER.match(norm, start)
        if m is not None and m.end() <= end:
            n = int(m.group("n"))
            indent = len(line) - len(line.lstrip(" \t"))
            plain = re.sub(r"[*_#\s]", "", prev)
            heading = prev.lstrip().startswith("#") and len(prev.lstrip("# \t").split()) <= _HEADING_WORDS
            prev_ok = k == 0 or not plain or plain[-1] in _SENTENCE_END or heading or _is_list_line(prev)
            if n <= 20 and prev_ok and n == expected.get(indent, 1) and not _unit_follows(norm, m.end()):
                spans.append((m.start("n"), m.end("sep")))
                expected = {i: v for i, v in expected.items() if i < indent}  # tiefere Unterblöcke enden
                expected[indent] = n + 1
            else:
                expected = {}
        elif _LIST_BULLET.match(line):
            pass  # Aufzählungszeile: hält den Block offen, ändert die Folge nicht
        elif line.strip() and not line[0].isspace():
            expected = {}  # gewöhnliche Textzeile beendet den Block (Leerzeilen und Einrückungen halten ihn offen)
        prev = line
    return spans


def _unit_follows(norm: str, i: int) -> bool:
    """Einheit hinter einer Listennummer, auch über das Zeilenende hinaus („1. US\nDollar“)."""
    part = _window(norm, i, 1)
    return part is None or any(_UNIT_AFTER_LIST_NUMBER.match(rest) for rest in _readings(part))


def _readings(part: str) -> tuple[str, str, str]:
    """Ein Ausschnitt, wie er gelesen werden kann (N2, Listennummer): wie er ist, ohne Diakritika („EUŔ“) und dazu ohne
    die verdeckenden Zeichen (`hides`, „Mi\u2800o“). Weitere Währungs- und Anteilszeichen erscheinen als „$“ und „%“.
    Jede Fassung zählt, also nur strenger."""
    plain = "".join("$" if unicodedata.category(ch) == "Sc" else "%" if ch in "‰‱٪" else ch
                    for ch in strip_diacritics(part))
    return (part, plain, "".join(ch for ch in plain if not hides(ch)))


def _is_list_line(line: str) -> bool:
    return bool(_LIST_BULLET.match(line) or _LIST_NUMBER.match(line))


def exempt_spans(
    norm: str, warning_ids: frozenset[str], identifiers: Identifiers, trigger_terms: tuple[str, ...]
) -> list[tuple[int, int]]:
    """Bereiche der normalisierten Zeichenkette, die keine Zahlen im Sinne des Backstops sind."""
    spans: list[tuple[int, int]] = []
    for m in FORM_NAMES.finditer(norm):
        spans.append(m.span())
    for m in _ID_TOKEN.finditer(norm):
        if m.group(0) in warning_ids:
            spans.append(m.span())
    spans.extend(_list_number_spans(norm))
    for m in DOMAIN_TERMS.finditer(norm):
        spans.append(m.span())
    for m in _CIK.finditer(norm):
        if m.group("v") in identifiers.ciks:
            spans.append(m.span())
    for m in _SIC.finditer(norm):
        if m.group("v") in identifiers.sic_codes:
            spans.append(m.span())
    for m in _ACCESSION.finditer(norm):
        if m.group(0) in identifiers.accessions:
            spans.append(m.span())
    for term in trigger_terms:
        # Namen mit Ziffer („3M“) gelten in jeder Schreibweise; Namen mit Zahlwort nur so, wie die Daten sie führen
        flags = re.IGNORECASE if any(ch.isdigit() for ch in term) else 0
        for m in re.finditer(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", norm, flags):
            # N2 (TA-20.5): ein Treffer, der auf eine Ziffer (oder Ziffer + Skalenbuchstabe, „3M“) endet, ist mit Einheit,
            # Währung, Skala, „x“ oder „%“ dahinter (`_UNIT_CORE`), einer Währung davor oder einem Vorzeichen direkt davor
            # eine Menge („Umsatz von 3M USD“, „$3M“, „≈3M“); Mengenwörter zählen hier nicht („3M Company“ ist eine Namensnennung,
            # Runde 3)
            if _ENDS_IN_NUMBER.search(m.group(0)) and _reads_as_quantity(norm, m.start(), m.end()):
                continue
            spans.append(m.span())
    return spans


class BreakText(str):
    """Maskierter Text mit den Wortgrenzen aus `Normalized.breaks` (TA-20.1, M1). Ein `str`, damit `scan_numbers` seine
    Signatur behält; `scan_words` liest `breaks` per `getattr`."""

    breaks: frozenset[int] = frozenset()

    def __new__(cls, text: str, breaks: frozenset[int] = frozenset()) -> "BreakText":
        obj = super().__new__(cls, text)
        obj.breaks = breaks
        return obj


def mask(text: str, spans: list[tuple[int, int]]) -> str:
    chars = list(text)
    for a, b in spans:
        for i in range(a, b):
            chars[i] = PLACEHOLDER
    return "".join(chars)


# --- Ziffern -----------------------------------------------------------------------------------------------------

_DIGIT_RUN = re.compile(r"[0-9](?:[  '’_.,:/\-–]*[0-9])*")
"""Eine Zahl, auch auseinandergezogen („1 2 . 5“), mit Daten („28.11.2025“, „2025-11-28“) und Brüchen („1/2“)."""
_LEFT = re.compile(r"[^\W\d_]|[$€£#+−±~≈]")
_RIGHT = re.compile(r"[^\W\d_]|[%×²³]")


@dataclass(frozen=True)
class Finding:
    start: int
    end: int
    kind: str
    """digits | number_word | magnitude_word | ordinal | fraction_word | multiplicative"""


def scan_digits(masked: str, invalid_slots: list[tuple[int, int]] = ()) -> list[Finding]:
    """Jede Ziffernfolge außerhalb von Ausnahmen und gültigen Slots. In ungültigen Slots zählen nur reine Zahlen
    (nicht Kennungen wie „W9“): Der ungültige Slot wird ohnehin abgewiesen."""
    found: list[Finding] = []
    for m in _DIGIT_RUN.finditer(masked):
        a, b = m.span()
        if a > 0 and any(s <= a < e for s, e in invalid_slots):
            before = masked[a - 1]
            if before.isalpha() or before == "_":
                continue
        left = a
        while left > 0 and a - left < 6 and _LEFT.fullmatch(masked[left - 1]):
            left -= 1
        right = b
        while right < len(masked) and right - b < 12 and _RIGHT.fullmatch(masked[right]):
            right += 1
        found.append(Finding(left, right, "digits"))
    return found


# --- Zahlwörter, Größenordnungen, Ränge, Vergleiche ---------------------------------------------------------------

_DE_NUM = ("anderthalb", "eineinhalb", "einhalb", "zwölf", "zwolf", "zwoelf", "zwanzig", "dreißig", "dreissig", "vierzig", "fünfzig", "funfzig", "sechzehn", "siebzehn",
           "sechzig", "siebzig", "achtzig", "neunzig", "hundert", "tausend", "dutzend", "zwei", "zwo", "drei", "vier", "fünf",
           "funf", "sechs", "sieben", "acht", "neun", "zehn", "elf", "null", "eins")
_DE_GLUE = ("ein", "und", "komma")
_DE_ENDINGS = ("", "e", "en", "er", "es", "em", "s", "ern", "ers")
_DE_DERIVATIONS = ("", "mal", "malig", "fach", "fältig", "faltig", "stellig", "ziffrig", "jährig", "jahrig", "monatig",
                   "tägig", "tagig", "prozentig")
"""Gebeugtes Zahlwort (E-11): Kardinalzahl + Ableitung (Stamm, ohne und mit Umlaut) + Endung. „ein“ ist keine
Kardinalzahl, „einfach“, „einmal“, „einmalig“ bleiben frei."""
_EN_NUM = frozenset("""two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen
seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred hundreds thousand thousands
zero dozen dozens million millions billion billions trillion trillions""".split())
_ENUM_ADVERBS = frozenset("""erstens zweitens drittens viertens fünftens funftens sechstens siebtens achtens neuntens zehntens
firstly secondly thirdly fourthly""".split())
_ORDINAL_STEMS = ("zweit", "dritt", "viert", "fünft", "funft", "sechst", "siebt", "neunt", "zehnt", "elft", "zwölft", "zwolft",
                  "zwanzigst", "hundertst", "tausendst")
_ORDINAL_EXCEPTIONS = re.compile(r"dritt(?:anbieter|land|länder|staat|staaten|mittel|partei|parteien|kunden|verkäufer|verkaufer)")
_EN_ORDINALS = frozenset("""third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth
fifteenth sixteenth seventeenth eighteenth nineteenth twentieth thirtieth fortieth fiftieth sixtieth seventieth eightieth
ninetieth hundredth thousandth""".split())
_FRACTION = re.compile(
    r"(?:ein|zwei|drei|vier|fünf|funf|sechs|sieben|acht|neun|zehn)?(?:drittel|viertel|fünftel|funftel|sechstel|siebtel|"
    r"achtel|neuntel|zehntel|zwanzigstel|hundertstel|tausendstel)[ns]?")
_FRACTION_STEM_ENDINGS = ("zehn", "elf", "zwölf", "zwolf", "zwoelf")
_FRACTION_ST_ENDINGS = ("zig", "ßig", "ssig", "hundert", "tausend")
_FRACTION_VERB = re.compile(
    r"(?:ge|ver)?(?:drittel|viertel|fünftel|funftel|sechstel|siebtel|achtel|neuntel|zehntel)(?:n|t|te|ten|tes|ter|tem|ung)")
_EN_FOLD = re.compile(r"(?P<n>[a-z]+)fold")
_UNIT_COMPOUND = re.compile(r"(?P<n>[a-zäöüß]+?)(?:prozent|promill|basispunkt)")

_UNIT_END = r"(?![^\W\d_])"  # Wortende: „Prozentsatz“, „Prozentangabe“ sind keine Einheit
_UNIT_END_CURRENCY = r"(?![\w]|-\w)"  # Währungen auch nicht vor Bindestrich + Wort: „Dollar-Kurs“, „Euro-Staat“
_W = r"[^\W\d_]+"
_W2 = (r"(?!(?:in|im|von|vom|an|am|um|auf|bei|für|fur|fuer|mit|pro|per|zwischen|aus|ohne|nach|über|uber|ueber|unter|zu|zum|"
       r"zur|der|des|dem|den|die|das|of|by|for|at|to|on|without|with|between|over|under|from|into|than|the)\b)[^\W\d_]+")
"""Wort für das Zweiwortfenster vor Prozent-Einheiten (TA-20.1, N-4): keine Präposition und kein Artikel, damit „eine Kennzahl in Prozent“
und „a measure in percent“ frei bleiben."""
_SEP = r"[\s\-]+"
_CURRENCY = rf"(?:u\.?s\.?[\s\-]?)?dollars?|euros?|cents?"
_DE_PCT_UNITS = (rf"(?:prozent(?:e[ns]?|s)?{_UNIT_END}|prozentpunkt\w*|promillepunkt\w*|basis[\s\-]?punkt\w*|"
                 rf"%[\s\-]?punkt\w*|promill(?:e[ns]?|s)?{_UNIT_END})")
_DE_CLOSED_UNITS = rf"(?:(?:{_CURRENCY}){_UNIT_END_CURRENCY})"
_DE_MAL = rf"mal{_UNIT_END}"
_DE_UNITS = rf"(?:{_DE_PCT_UNITS}|{_DE_CLOSED_UNITS}|{_DE_MAL})"
_DE_CLOSED_ADJECTIVE = r"(?:weiter|zus(?:ä|a)tzlich|einzig|knapp|gut|ganz|voll)(?:e[mnrs]?)?"
_DE_MAL_ADJECTIVE = r"(?:knapp|gut|ganz|voll)(?:e[mnrs]?)?"  # „ein weiteres Mal“ (Redewendung) bleibt frei
_DE_ART = r"\bein(?:e[mnrs]?)?"
_DE_ONE_UNIT = re.compile(
    rf"{_DE_ART}{_SEP}(?:{_W}{_SEP})?{_DE_PCT_UNITS}"  # ein beliebiges Wort: „um einen weiteren Prozentpunkt“
    rf"|{_DE_ART}{_SEP}{_W2}{_SEP}{_W2}{_SEP}{_DE_PCT_UNITS}"  # zwei: „um einen ganzen weiteren Prozentpunkt“
    rf"|{_DE_ART}{_SEP}(?:{_DE_CLOSED_ADJECTIVE}{_SEP})?{_DE_CLOSED_UNITS}"  # Mal, Währungen: geschlossene Liste
    rf"|{_DE_ART}{_SEP}(?:{_DE_MAL_ADJECTIVE}{_SEP})?{_DE_MAL}"
    rf"|\bein-(?:mal|(?:{_CURRENCY})){_UNIT_END}",  # „Ein-Dollar-Aktie“
    re.I)
_DE_HALF_UNIT = re.compile(rf"\bhalb(?:e[mnrs]?)?\s+{_DE_UNITS}", re.I)
_EN_PCT = (rf"(?:per[\s\-]?cent{_UNIT_END}|percentage[\s\-]+points?{_UNIT_END}|basis[\s\-]+points?{_UNIT_END}|"
           rf"(?-i:bps?){_UNIT_END})")
_EN_CLOSED_ADJECTIVE = r"(?:additional|extra|further|single|whole|more|full)"
_EN_AFTER_A_CURRENCY = r"(?=[.,;:)!?]|$|\s+(?:per|a|an|each|more|less|higher|lower|above|below|apiece)\b)"
_EN_ONE_UNIT = re.compile(
    rf"\b(?:one|an?){_SEP}(?:{_W}{_SEP})?{_EN_PCT}"  # „an additional percentage point“, „one more percent“
    rf"|\b(?:one|an?){_SEP}{_W2}{_SEP}{_W2}{_SEP}{_EN_PCT}"  # „an additional full percentage point“
    rf"|\bone{_SEP}(?:{_EN_CLOSED_ADJECTIVE}{_SEP})?(?:{_CURRENCY}){_UNIT_END_CURRENCY}"  # Währungen nur nach „one“
    rf"|\ban?{_SEP}(?:{_EN_CLOSED_ADJECTIVE}{_SEP})?(?:{_CURRENCY}){_EN_AFTER_A_CURRENCY}"  # „gained a dollar.“
    rf"|\b(?:one|an?){_SEP}(?-i:times)\b",  # „trades at one times sales“; „one-time charge“ bleibt frei
    re.I)
_EN_QUARTER_UNIT = re.compile(
    rf"\bquarter{_SEP}(?:points?{_UNIT_END}|percent{_UNIT_END}|percentage{_SEP}points?|per{_SEP}cent|basis{_SEP}points?)",
    re.I)
"""Einheiten nach „ein“/„halb“/„one“/„a“/„an“ (Klasse 11/14). Der Artikel steht in jedem Fall (`ein`, `eine`, `einem`, …),
Trenner ist Leerraum oder Bindestrich (`Ein-Prozent-Hürde`). Vor Prozent, Prozentpunkt, Basispunkt, Promille und den
englischen Gegenstücken darf genau EIN beliebiges Wort stehen (TA-20.1, H1); „Mal“ und Währungen kennen nur eine
geschlossene Liste von Zwischenwörtern („ein starker Dollar“ bleibt frei). Englische Währungen zählen nur nach „one“ (bekanntes
Restrisiko „a dollar“; Fehlalarme wie „on a dollar basis“ wären sonst häufig). Einheiten nur am Wortende (`Prozentsatz`,
`Prozentangabe` bleiben frei), Währungen nicht vor Bindestrich + Wort (`Dollar-Kurs`), außer der Artikel hängt mit Bindestrich
dran (`Ein-Dollar-Aktie`). Bekannter Fehlalarm: „mit einem Mal“ (Redewendung)."""

_DASHES = ("\\-\u058a\u05be\u1400\u1806\u2010-\u2015\u2212\u2e17\u2e1a\u2e3a\u2e3b\u2e40\u2e5d\u301c\u3030\u30a0"
           "\ufe31\ufe32\ufe58\ufe63\uff0d\U00010d6e\U00010ead")
_SEPS = (rf"(?:[^\S\n\u2028\u2029]|[*_~`{_DASHES}]|"
         r"[\n\u2028\u2029](?![^\S\n\u2028\u2029]*(?:[\n\u2028\u2029#]|(?:[-*+•]|[0-9]{1,2}[.)])[ \t])))")
"""Trenner zwischen den Teilen einer Größenangabe: Leerraum, jedes Strichzeichen (Kategorie Pd und −) und Hervorhebung.
Ein Zeilenumbruch vor Leerzeile, Aufzählung oder Überschrift trennt, ein einfacher im Satz verbindet. Je Schritt genau
ein Zeichen; nur mit `*`/`+` wiederholen."""
_EMPHASIS = "*_~`"
_START, _END = r"(?<![^\W\d_])", r"(?![^\W\d_])"  # Wortgrenzen; anders als `\b` trennen „_“ und Ziffern
_DE_STUFE = r"(?:ober|unter|hoch|mittel|mittler|niedrig|tief|früh|fruh|spät|spat)"
_EN_STUFE = r"(?:low|middle|mid|high|upper|lower|early|late)"
_EN_DIGIT_HEADS = "|".join(sorted(_EN_NUM | {"one", "single", "double", "triple", "multi"}, key=len, reverse=True))
_TEEN_STUFE = rf"(?!unter[^\S\n])(?:{_EN_STUFE}|{_DE_STUFE}\w*?)"  # „unter Teens“ ist die Präposition
_SIZE_WORDS = (r"(?:growth|rate|range|level|percent|percentage|margins?|multiples?|cagr|returns|increases?|gains?|"
               r"expansion|rise|decline)")
_SIZE_WORD = re.compile(_SIZE_WORDS, re.I)
_WINDOW = rf"(?:{_SEPS}+{_W}){{0,2}}?"
"""Höchstens zwei Wörter dazwischen („HSD organic revenue growth“, „single figure organic revenue growth“)."""
_CODE_WORD = rf"{_SEPS}+(?:codes?|coded|codiert|kodiert){_END}"
_PEOPLE_BEFORE = re.compile(
    rf"{_START}(?:for|among|f(?:ü|ue?)r|unter|bei|(?:kids|children|tweens|adults|parents|women|men){_SEPS}+(?:and|or))"
    rf"[\s*_~`]+$", re.I)
"""„Teens“ als Menschen („apps for teens“): nur direkt nach diesen Wörtern, ohne Artikel oder Strich dazwischen."""
_TEEN_PEOPLE = re.compile(
    rf"{_SEPS}+(?:apparel|retailers?|users?|audiences?|customers?|consumers?|shoppers?|fashion|brands?|drivers?|safety|"
    rf"accounts?|apps?|content|market|segment|mode|marken?|kunden|nutzer){_END}", re.I)
"""„teen“ (Einzahl) ist nur direkt vor diesen Wörtern für Menschen und Produkte frei."""
_CLAUSE_END = r"(?=[*_~`]*[^\S\n]*(?:[.,;:!?)\n]|$))"
_DE_AREA = (r"(?:bereich(?:es|en|s|e)?|spektr(?:ums|um|en)|segment(?:es|en|s|e)?|korridor(?:es|en|s|e)?|region(?:en)?|"
            r"zonen?|niveaus?|b(?:a|ä)nd(?:ern|er|es|s|e)?)")
_DE_SHARE = (rf"(?:prozentsatz|prozentpunkt(?:es|en|e|s)?|prozent|promille|basis{_SEPS}*punkt(?:es|en|e|s)?)")
_EN_POINTS = rf"basis{_SEPS}*points?"
_DE_ORDER = r"gr(?:ö|o)(?:ß|ss)enordnung(?:en)?"
_ORDER_REFERENCE = re.compile(
    rf"{_START}(?:der|die|dieser|diese|welcher|in{_SEPS}+einer|derselben|dieselbe|(?:gleiche|(?:ä|a)hnliche|vergleichbare)[nr]?)"
    rf"{_SEPS}+$", re.I)
_ORDER_SINGULAR = re.compile(rf"{_START}(?:in|nach|zur|und|ihrer|seiner){_SEPS}+$", re.I)
"""Weitere Bezugswörter, nur vor der Einzahl („nach Größenordnung sortiert“)."""
_ORDER_SAME = re.compile(rf"{_START}(?:same|similar|comparable){_SEPS}+$", re.I)
_ORDER_COMPARED = re.compile(
    rf"{_SEPS}+(?:(?:ü|u)ber|unter|oberhalb|unterhalb|mehr|dar(?:ü|u)ber|darunter|"
    rf"(?:h[oö]her|gr[oö](?:ß|ss)er|kleiner|niedriger|teurer|billiger|profitabler)(?:e[mnrs]?)?){_END}", re.I)


def _german_digit_count(m: re.Match) -> bool:
    """b) Stellenzahl: vor „stellig“/„ziffrig“ nichts, „ein“, „mehr“, „viel“ oder eine Kardinalzahl. Ausnahme j):
    „einstellig codiert“ ohne Stufe."""
    head = m.group("n").lower()
    if not head and re.search(rf"{PLACEHOLDER}{_SEPS}*$", m.string[max(0, m.start() - 4):m.start()]):
        return False  # „[[…]]-stellige“: Sache der Slot-Prüfung (`_SLOT_UNIT`)
    if head == "ein" and not m.group("stufe") and re.match(_CODE_WORD, m.string[m.end():], re.I):
        return False
    return head in ("", "ein", "mehr", "viel") or _is_german_cardinal(head)


def _english_digit_count(m: re.Match) -> bool:
    """b) englisch. „one/single figure“ (Einzahl) nur mit Strich oder vor einem Größenwort; Ausnahme j):
    „single-digit code“ und „a single digit can …“."""
    head, rest = m.group("n").lower(), m.string[m.end():]
    sep = m.string[m.end("n"):m.start("unit")]
    if (head in ("one", "single") and m.group(0).lower().endswith("figure") and re.search(r"\s", sep)
            and not re.search(rf"[{_DASHES}]", sep) and not re.match(rf"{_WINDOW}{_SEPS}+{_SIZE_WORDS}{_END}", rest, re.I)):
        return False
    if head != "single":
        return True
    if re.search(r"\s", sep) and re.search(rf"{_START}no{_SEPS}+$", m.string[max(0, m.start() - 8):m.start()], re.I):
        return False
    if re.match(_CODE_WORD, rest, re.I):
        return False
    article = re.search(rf"{_START}a{_SEPS}+$", m.string[max(0, m.start() - 8):m.start()], re.I)
    return not (article and re.match(rf"{_SEPS}+(?:can|could|may|might){_END}", rest, re.I))


def _order_as_size(m: re.Match) -> bool:
    """„Größenordnung(en)“ ist eine Größe, außer direkt nach Artikel oder Vergleichbarkeitswort und ohne Vergleich
    dahinter („in der Größenordnung der Peers“); „um eine …“ ist immer eine."""
    before = m.string[max(0, m.start() - 30):m.start()]
    refers = _ORDER_REFERENCE.search(before) or (not m.group(0).lower().endswith("en") and _ORDER_SINGULAR.search(before))
    return bool(m.group("um")) or not refers or bool(_ORDER_COMPARED.match(m.string, m.end()))


def _magnitude_as_size(m: re.Match) -> bool:
    """„the same order of magnitude“ ist ein Bezug, keine Größe."""
    return m.group(0).lower().startswith("orders") or not _ORDER_SAME.search(m.string[max(0, m.start() - 20):m.start()])


def _teens_as_size(m: re.Match) -> bool:
    """d) „teens“ ist eine Größe: immer mit Stufe davor; ohne Stufe nur dann nicht, wenn direkt davor Menschen erkennbar
    sind, kein Strich folgt und in den nächsten drei Wörtern desselben Satzteils kein Größenwort steht."""
    if m.group("stufe") or not _PEOPLE_BEFORE.search(m.string[max(0, m.start() - 30):m.start()]):
        return True
    rest = m.string[m.end():m.end() + 80]
    if re.match(rf"[*_~`]*[{_DASHES}]", rest):
        return True
    clause = re.split(r"[.,;:!?()]|\n\s*\n", rest)[0]
    return any(_SIZE_WORD.fullmatch(w) for w in re.findall(r"[^\W\d_]+", clause)[:3])


def _teen_as_size(m: re.Match) -> bool:
    return bool(m.group("stufe")) or not _TEEN_PEOPLE.match(m.string, m.end())


def _always(m: re.Match) -> bool:
    return True


_SIZE_RULES: list[tuple[re.Pattern, Callable[[re.Match], bool]]] = [
    *((re.compile(pattern, re.I), applies) for pattern, applies in (
        # b) Stellenzahl; dahinter beliebig („-keit“, „-prozentig“, Beugung)
        (rf"{_START}(?:(?P<stufe>{_DE_STUFE}){_SEPS}*)?(?P<n>[^\W\d_]*?)(?:stellig|ziffrig)[^\W\d_]*", _german_digit_count),
        (rf"{_START}(?P<n>{_EN_DIGIT_HEADS}){_SEPS}*(?P<unit>digit|figure)s?{_END}", _english_digit_count),
        # d) „teens“, „teen“, „singles“, „single“
        (rf"{_START}(?:(?P<stufe>{_TEEN_STUFE}){_SEPS}*)?teens{_END}", _teens_as_size),
        (rf"{_START}(?:(?P<stufe>{_TEEN_STUFE}){_SEPS}*)?teen{_END}", _teen_as_size),
        (rf"{_START}(?:{_DE_STUFE})?teen(?:bereich|niveau|zone|region|spektr|wachstum)[^\W\d_]*", _always),
        # „singles-day“ ist ein Kompositum; „low single-supplier dependence“ keine Größe
        (rf"{_START}{_EN_STUFE}{_SEPS}*singles{_END}(?![*_~`]*[{_DASHES}](?!{_SIZE_WORDS}{_END})[^\W\d_])", _always),
        (rf"{_START}{_EN_STUFE}{_SEPS}*single(?:{_CLAUSE_END}|(?={_SEPS}+(?:digit|figure|percent|{_SIZE_WORDS}{_END})))",
         _always),
        # e) Bereich
        (rf"{_DE_SHARE}{_SEPS}*{_DE_AREA}{_END}", _always),
        (rf"{_START}(?:mio|mrd|tsd|mn|bn)\.?{_SEPS}+bereich(?:es|en|s|e)?{_END}", _always),
        (rf"{_START}einerbereich[^\W\d_]*", _always),
        (rf"{_START}(?:percent(?:age)?(?:{_SEPS}+points?)?|{_EN_POINTS}){_SEPS}+"
         rf"(?:ranges?|areas?|territor(?:y|ies)|zones?|bands?){_END}", _always),
        (rf"{_START}{_EN_STUFE}{_SEPS}+(?:{_EN_POINTS}|percentages?(?!{_SEPS}+(?:of|than){_END})){_END}", _always),
        # Zehnergruppen und Größenordnung
        (rf"{_START}orders?{_SEPS}+of{_SEPS}+magnitude{_END}", _magnitude_as_size),
        (rf"{_START}(?P<um>um{_SEPS}+(?:eine|zwei|mehrere){_SEPS}+)?{_DE_ORDER}{_END}", _order_as_size),
        (rf"{_START}(?:magnitudes|a{_SEPS}+magnitude){_SEPS}+(?:above|below|higher|lower|larger|smaller|greater|more|less){_END}", _always),
        # „Teenssegment“, „teenshoch“
        (rf"{_START}(?:(?:{_TEEN_STUFE}){_SEPS}*)?teens[^\W\d_]+", _always),
    )),
    # nur groß: „HSD growth“
    (re.compile(rf"{_START}(?:LSD|MSD|HSD|LDD|MDD){_WINDOW}{_SEPS}+(?i:{_SIZE_WORDS}){_END}"), _always),
]
"""Klasse 12, Größenordnungen über die Wortgrenze hinweg (E-11, SG-48): Muster und Bedingung für den Treffer. Die
Größenordnungen innerhalb eines Worts (Zehnergruppen, Null, Million …) stehen in `_is_size_token`."""

_PHRASES = [
    # (Muster, Art) — Vergleiche und Rechnungen in Worten (Klasse 14)
    # „doppelt“ und „halb“ sind immer eine Rechnung, außer vor den Wörtern der geschlossenen Liste (samt Umschrift und
    # deren Faltung: „besteuert“ → „bestüert“)
    (re.compile(rf"{_START}doppelt{_END}(?!{_SEPS}+(?:gez(?:ä|a|ae)hlt(?:e\w*)?|(?:zu{_SEPS}+)?z(?:ä|a|ae)hlen|z(?:ä|a|ae)hlt|gezahlt|erfasst|gebucht|"
                rf"gepr(?:ü|u|ue)ft|pr(?:ü|u|ue)fen|ber(?:ü|u|ue)cksichtigt|beste(?:ue|ü|u)rt|vorhanden|belegt|einbezogen|angerechnet){_END})"
                r"(?:\s+(?:so\b|viel\w*|hoch\w*|gro(?:ß|ss)\w*|teuer\w*|stark\w*))?", re.I), "multiplicative"),
    (re.compile(r"\bdoppelte[nrsm]?\b", re.I), "multiplicative"),
    (re.compile(r"\bhalbier\w*|\bverdoppel\w*|\bverdreifach\w*|\bvervierfach\w*|\bverzehnfach\w*|\bh(?:ä|a)lfte\b|\bh(?:ä|a)lftig\w*|(?<![^\W\d_])quartered\b", re.I),
     "multiplicative"),
    (re.compile(r"\btwice\b|\bthrice\b|\bhalf\b|\bhalve[sd]?\b|\bdoubly\b|\bquadrupl\w*|\btripl(?:e|ed|es|ing)\b", re.I),
     "multiplicative"),
    (re.compile(r"\bdoubl(?:e|ed|es|ing)\b(?!-?\s?(?:check|count))", re.I), "multiplicative"),
    (re.compile(r"\bquarters?\s+of\b", re.I), "fraction_word"),
    (re.compile(r"\bverdopp(?:el|l)\w*|\bhalving\b|\bquintupl\w*|\bsextupl\w*|\btrebl\w*", re.I), "multiplicative"),
    # „quarter“ als Anteil; das Fiskalquartal („in a quarter“, „last quarter“) bleibt frei
    (re.compile(rf"{_START}one[{_DASHES}]quarter{_END}", re.I), "fraction_word"),
    (re.compile(rf"{_START}(?:another|a{_SEPS}+further|an{_SEPS}+additional){_SEPS}+quarter{_END}"
                rf"(?={_SEPS}+(?:lower|higher|below|above|less|more|cheaper|richer){_END})", re.I), "fraction_word"),
    # „ein Prozent“, „einem halben Prozentpunkt“, „one percent“, „a single basis point“, „one-percent“, „halbes Prozent“:
    # die Zahl 1 (bzw. ½) als Artikel in jedem Fall, mit optionalem Adjektiv dazwischen (TA-20, Fable 02 Befund 3)
    (_DE_ONE_UNIT, "number_word"),
    (_EN_ONE_UNIT, "number_word"),
    (_DE_HALF_UNIT, "fraction_word"),
    (_EN_QUARTER_UNIT, "fraction_word"),
    (re.compile(r"\b(?:erst|zweit|dritt|viert)\w*\s+(?:quartal|halbjahr)\w*", re.I), "ordinal"),
]

_APPROX = r"(?:about|around|roughly|nearly|almost|approximately|over|under|only|just|barely|up|down|another)"
_HALBER_BEFORE = re.compile(rf"{_START}(?:der|des){_SEPS}+{_W}{_SEPS}+$", re.I)
_QUARTER_AFTER_BY = re.compile(rf"{_START}by(?:{_SEPS}+{_APPROX})?{_SEPS}+$", re.I)
_QUARTER_AFTER_VERB = re.compile(
    rf"{_START}(?:up|down|fell|rose|grew|dropped|declined|gained|lost|shed|slipped|climbed|jumped|shrank)"
    rf"(?:{_SEPS}+(?:{_APPROX}|[a-z]+ly))?{_SEPS}+$", re.I)
_QUARTER_AFTER_TIME = re.compile(rf"{_START}(?:in|per|every|each|within|during|after){_SEPS}+$", re.I)
_QUARTER_BEFORE_TIME = re.compile(
    rf"{_SEPS}+(?:ago|old|apart|(?P<end>end\w*)|to{_SEPS}+quarter|to{_SEPS}+the{_SEPS}+next){_END}", re.I)


def _halb_as_share(m: re.Match) -> bool:
    """Nachgestelltes „halber“ („der Ordnung halber“) ist eine Präposition."""
    return m.group(0).lower() != "halber" or not _HALBER_BEFORE.search(m.string[max(0, m.start() - 60):m.start()])


def _quarter_as_share(m: re.Match) -> bool:
    """„a quarter“ ist immer ein Anteil, außer im geschlossenen Zeitkontext; „by“ davor schlägt den
    Kontext, ein Größenverb oder up/down die Zeitangabe „end…“."""
    before = m.string[max(0, m.start() - 40):m.start()]
    if _QUARTER_AFTER_BY.search(before):
        return True
    if _QUARTER_AFTER_TIME.search(before):
        return False
    time = _QUARTER_BEFORE_TIME.match(m.string, m.end())
    # nach Größenverb oder up/down ist „ending …“ keine Zeitangabe („fell a quarter ending in May“)
    return not time or bool(time.group("end") and _QUARTER_AFTER_VERB.search(before))


_CONDITIONAL_PHRASES = [
    (re.compile(rf"{_START}halb(?:e[nrsm]?)?{_END}(?!{_SEPS}+(?:sachen?|fertig\w*|automatisch\w*|offiziell\w*){_END})"
                r"(?:\s+so\b)?", re.I), _halb_as_share, "multiplicative"),
    (re.compile(rf"{_START}(?:a|one)(?:{_SEPS}+(?:full|whole|good|mere))?{_SEPS}+quarter{_END}", re.I),
     _quarter_as_share, "fraction_word"),
]
_WORD = re.compile(r"[^\W\d_]+")
_SPACED_LETTERS = re.compile(r"(?<![^\W\d_])(?:[^\W\d_][ .\-]){2,}[^\W\d_](?![^\W\d_])")
"""„z w e i“, „e.i.n.s“: ein Zahlwort, Buchstabe für Buchstabe auseinandergezogen."""


@lru_cache(maxsize=4096)
def _is_german_cardinal(stem: str) -> bool:
    """Ganzes Wort aus Zahlbausteinen (`_DE_NUM`) und Bindegliedern (`_DE_GLUE`), mindestens ein Zahlbaustein."""
    if len(stem) < 3:
        return False
    reachable: list[set[bool]] = [set() for _ in range(len(stem) + 1)]
    reachable[0].add(False)
    for i in range(len(stem)):
        if not reachable[i]:
            continue
        for morpheme in (*_DE_NUM, *_DE_GLUE):
            if stem.startswith(morpheme, i):
                reachable[i + len(morpheme)] |= {has or morpheme in _DE_NUM for has in reachable[i]}
    return True in reachable[len(stem)]


@lru_cache(maxsize=4096)
def _is_german_number_word(token: str) -> bool:
    for ending in _DE_ENDINGS:
        for derivation in _DE_DERIVATIONS:
            suffix = derivation + ending
            if token.endswith(suffix) and _is_german_cardinal(token[: len(token) - len(suffix)]):
                return True
    return False


_ORDINAL_PREFIX = re.compile(r"zehnt|zigst|ßigst|ssigst|hundertst|tausendst")


def _has_ordinal_prefix(token: str) -> bool:
    """Wort beginnt mit einer Ordinalzahl ab 13 aus zusammengesetzter Kardinalzahl (TA-20.1, M2): Kardinalzahl auf -zehn + `t`
    (`dreizehntgrößte`, `siebzehnte`) oder auf -zig/-hundert/-tausend + `st` (`einundzwanzigstbeste`, `dreizehntens`); der
    Rest ist beliebig (Endung, Superlativ, Adverb). Der Anfang muss als Ganzes eine Kardinalzahl sein: „Jahrzehnt“ bleibt
    frei, weil „jahrzehn“ keine ist. Die Sonderformen bis „zwölft“ stehen in `_ORDINAL_STEMS`."""
    for m in _ORDINAL_PREFIX.finditer(token):
        if _is_german_cardinal(token[: m.end() - (1 if m.group().endswith("zehnt") else 2)]):
            return True
    return False


def _is_compound_fraction(token: str) -> bool:
    """Bruchwort aus zusammengesetzter Kardinalzahl (TA-20.1): Kardinalzahl auf -zehn/-elf/-zwölf + `tel`
    (`sechzehntel`, `elftel`) oder auf -zig/-hundert/-tausend + `stel` (`einundzwanzigstel`, `fünfzigstel`), mit
    optionalem `n` (Mehrzahl) oder `s` (Genitiv). Der Stamm muss als Ganzes eine Kardinalzahl sein; Drittel bis Zehntel stehen in `_FRACTION`."""
    t = token[:-1] if token[-1:] in ("n", "s") else token  # Mehrzahl (-n) und Genitiv (-s)
    if t.endswith("tel") and t[:-3].endswith(_FRACTION_STEM_ENDINGS):
        return _is_german_cardinal(t[:-3])
    if t.endswith("stel") and t[:-4].endswith(_FRACTION_ST_ENDINGS):
        return _is_german_cardinal(t[:-4])
    return False


def _is_number_unit_compound(token: str) -> bool:
    """Zahlwort und Einheit in einem Wort (TA-20.1): `einprozentig`, `Fünfprozentmarke`, `halbprozentig`,
    `sechzehnprozentige`, `zweibasispunkt…`. Der Teil vor `prozent`/`promill`/`basispunkt` muss `ein`, `halb` oder
    ein Kardinalzahlwort sein; `Prozentsatz` und `Promillegrenze` ohne Zahl davor bleiben frei."""
    for m in _UNIT_COMPOUND.finditer(token):
        head = m.group("n")
        if head in ("ein", "halb") or _is_german_cardinal(head):
            return True
    return False


_EN_PLURALS = frozenset(
    w[:-1] + "ies" if w.endswith("y") else w + ("es" if w.endswith("x") else "s") for w in _EN_NUM)
"""„tens“, „twenties“, „fives“ (ohne „ones“, ein gewöhnliches Wort)."""
_EN_TENS_ONES = re.compile(
    rf"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:one|two|three|four|five|six|seven|eight|nine)s?"
    rf"|(?:{_EN_STUFE})?(?P<n>[a-z]+)")
_EN_TENS_VAGUE = re.compile(
    rf"(?:{_EN_STUFE})?(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:ish|something|odd|plus)s?")
_MAGNITUDE_PREFIXES = ("milliard", "million", "billion", "trillion", "billiard", "trilliard")
_MAGNITUDE_ANYWHERE = re.compile("|".join(_MAGNITUDE_PREFIXES))
_MANY = re.compile(r"(?:zig|aber|mehr|viel)(?:hundert|tausend)")
_DE_GROUP_STUFE = re.compile(rf"(?:{_DE_STUFE}|mitt|end|anfang)")
_NOT_A_GROUP = "achterbahn"
_LOANWORDS = ("nullify", "nullifi", "nullit", "nullabl", "nullsummen")
_NULL_IDIOMS = re.compile(r"null(?:tarif|toleranz|serie|zins(?:phase|politik|umfeld|ära|ara|aera|zeit|welt))")


def _is_german_tens_group(t: str) -> bool:
    """c) Kardinalzahl + „er“ am Wortanfang, Rest beliebig („Dreißigern“, „Zehnerschritte“, „Mittzwanziger“)."""
    stufe = _DE_GROUP_STUFE.match(t)
    for start in {0, stufe.end() if stufe else 0}:
        word = t[start:]
        if not word.startswith(_NOT_A_GROUP) and any(
                _is_german_cardinal(word[: m.start()]) for m in re.finditer("er", word[:80])):
            # shortcut: Kardinalzahlen über 80 Zeichen zählen hier nicht; hält überlange Wörter linear
            return True
    return False


def _is_size_token(t: str) -> bool:
    """Größenordnung in einem Wort: c), Zehnergruppen en (d), Null-Komposita (f), „zigtausend“ (g)."""
    if t.startswith("null"):
        return len(t) >= 7 and not t.startswith(_LOANWORDS) and not _NULL_IDIOMS.match(t)
    if t.startswith("zero") and t not in ("zero", "zeroed", "zeroing"):
        return True
    m = _EN_TENS_ONES.fullmatch(t)
    if t in _EN_PLURALS or m and (m.group("n") is None or m.group("n") in _EN_PLURALS):
        return True
    return bool(_MANY.match(t) or _EN_TENS_VAGUE.fullmatch(t)) or _is_german_tens_group(t)


def _is_multiplied(t: str) -> bool:
    """Klasse 14 als Regel: (ver +) Kardinalzahl + „fach“ („verfünffacht“, „dreifacht“); „vervielfacht“ und
    „vereinfacht“ bleiben frei, weil „viel“ und „ein“ keine Kardinalzahlen sind."""
    stem = t.removeprefix("ver")
    return any(_is_german_cardinal(stem[:m.start()]) for m in re.finditer("fach", stem[:80]))


def _classify_token(token: str, following: str) -> str | None:
    t = token.lower()
    if t in _ENUM_ADVERBS or t in ("ein", "eine", "einen", "einem", "einer", "eines", "one", "single", "einzig",
                                   "beide", "beiden", "both", "kein", "keine", "none"):
        return None
    if _MAGNITUDE_ANYWHERE.search(t) and t.rstrip("s") not in ("vermillion", "vermilion"):
        return "magnitude_word"
    if t in _EN_NUM or _is_german_number_word(t):
        return "number_word"
    if _is_multiplied(t):
        return "multiplicative"
    if _FRACTION.fullmatch(t) or _is_compound_fraction(t):
        return "fraction_word"
    if _FRACTION_VERB.fullmatch(t):
        return "multiplicative"
    if _is_number_unit_compound(t):
        return "number_word"
    fold = _EN_FOLD.fullmatch(t)
    if fold and fold.group("n") in _EN_NUM:
        return "number_word"
    if t.startswith(_ORDINAL_STEMS) and not _ORDINAL_EXCEPTIONS.match(t) or _has_ordinal_prefix(t):
        return "ordinal"
    if t == "second" and not re.match(r"\s*[,;:]", following):
        return "ordinal"
    if t == "third" and re.match(r"-party|\s+part(?:y|ies)", following, re.I):
        return None
    if t in _EN_ORDINALS:
        return "ordinal"
    if _is_size_token(t):
        return "magnitude_word"
    return None


@lru_cache(maxsize=4096)
def _strip_diacritic(ch: str) -> str:
    """Grundbuchstabe eines Buchstabens mit Diakritikum (NFKD, kombinierende Zeichen `Mn` weg), nur wenn genau ein
    Zeichen übrig bleibt; sonst das Zeichen selbst (`ß`, `æ`, `ø`, `ł`, Ligaturen …)."""
    if ch.isascii():
        return ch
    decomposed = unicodedata.normalize("NFKD", ch)
    base = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    if len(base) == 1 and base != ch and len(base) < len(decomposed) and base.isalpha():
        return base
    return ch


def strip_diacritics(masked: str) -> str:
    """Zeichengenaue Kopie von `masked` ohne Diakritika (`zwéi` → `zwei`); Positionen bleiben 1:1 (Plan 11 Restrisiko
    `zwéi`, TA-17). `norm` selbst behält das `é`, weil Slots, Sitzungsbegriffe („Nestlé“) und Ausnahmen daran hängen."""
    return "".join(_strip_diacritic(ch) for ch in masked)


def _scan_words_in(masked: str) -> list[Finding]:
    found: list[Finding] = []
    phrase_spans: list[tuple[int, int]] = []
    for pattern, applies, kind in [*((p, _always, k) for p, k in _PHRASES), *_CONDITIONAL_PHRASES]:
        for m in pattern.finditer(masked):
            if applies(m):
                found.append(Finding(m.start(), m.end(), kind))
                phrase_spans.append(m.span())
    for pattern, applies in _SIZE_RULES:
        for m in pattern.finditer(masked):
            if applies(m):
                found.append(Finding(m.start(), m.end(), "magnitude_word"))
                phrase_spans.append(m.span())
    for m in _SPACED_LETTERS.finditer(masked):
        joined = re.sub(r"[ .\-]", "", m.group(0))
        if _classify_token(joined, "") == "number_word":
            found.append(Finding(m.start(), m.end(), "number_word"))
            phrase_spans.append(m.span())
    for m in _WORD.finditer(masked):
        if any(a <= m.start() < b for a, b in phrase_spans):
            continue
        kind = _classify_token(m.group(0), masked[m.end(): m.end() + 12])
        if kind is not None:
            found.append(Finding(m.start(), m.end(), kind))
    return found


@dataclass
class _Variant:
    """Eine Fassung von `masked` für den Wortscan; `spans[i]` ist die Spanne in `masked`, aus der `text[i]` entstand."""

    text: str
    spans: list[tuple[int, int]]
    extend_marks: bool = False  # Fundstellen über angehängte kombinierende Zeichen hinaus verlängern


def _drop_marks(v: _Variant) -> _Variant:
    kept = [i for i, ch in enumerate(v.text) if not unicodedata.category(ch).startswith("M")]
    return _Variant("".join(v.text[i] for i in kept), [v.spans[i] for i in kept], True)


def _drop_emphasis(v: _Variant) -> _Variant:
    """Ohne Hervorhebungszeichen („zw**ei**“, „ein**stellig**“, „_twice_“)."""
    bullets = {m.end() - 1 for m in re.finditer(r"(?m)^[ \t]*\*(?=[ \t])", v.text)}
    kept = [i for i, ch in enumerate(v.text) if ch not in _EMPHASIS or i in bullets]
    return _Variant("".join(v.text[i] for i in kept), [v.spans[i] for i in kept], v.extend_marks)


def _split_at_breaks(v: _Variant, breaks: frozenset[int]) -> _Variant:
    """Vor jeder Stelle, an der ein unsichtbares Zeichen entfernt wurde, ein Leerzeichen einfügen (TA-20.1, M1)."""
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    for ch, span in zip(v.text, v.spans):
        if span[0] in breaks and chars and chars[-1] != " ":
            chars.append(" ")
            spans.append((span[0], span[0]))
        chars.append(ch)
        spans.append(span)
    return _Variant("".join(chars), spans, v.extend_marks)


_UMSCHRIFT = {"u": "ü", "o": "ö", "a": "ä"}


def _fold_umschrift(v: _Variant) -> _Variant:
    """`ue`/`oe`/`ae` → `ü`/`ö`/`ä` (TA-20.1, M3: `fuenf`, `zwoelfte`); die Länge ändert sich, `spans` hält die Rohstellen."""
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(v.text):
        ch = v.text[i]
        if ch.lower() in _UMSCHRIFT and v.text[i + 1: i + 2].lower() == "e":
            folded = _UMSCHRIFT[ch.lower()]
            chars.append(folded.upper() if ch.isupper() else folded)
            spans.append((v.spans[i][0], v.spans[i + 1][1]))
            i += 2
        else:
            chars.append(ch)
            spans.append(v.spans[i])
            i += 1
    return _Variant("".join(chars), spans, v.extend_marks)


def scan_words(masked: str) -> list[Finding]:
    """Zahlwörter ab „zwei“, Größenordnungswörter, Ränge und Vergleiche in Worten (Klassen 11–14).

    Der Abgleich läuft auf `masked` (damit `fünf`, `zwölf`, `dreißig` über ihre Umlaut-Formen gefunden werden) und auf
    Fassungen davon, deren Fundstellen vereinigt werden (TA-17, TA-20.1): ohne Diakritika (`zwéi`, `dréißig`), ohne
    kombinierende Zeichen, ohne Hervorhebung (`_EMPHASIS`), mit einer Wortgrenze an jeder Stelle, an der ein unsichtbares Zeichen entfernt wurde
    (`zwei\\rPeers`, nur bei `BreakText`) und mit aufgelöster Umschrift (`fuenf` → `fünf`)."""
    breaks: frozenset[int] = getattr(masked, "breaks", frozenset())
    text = str(masked)
    base = _Variant(text, [(i, i + 1) for i in range(len(text))])
    variants = [base]
    if not text.isascii():  # ohne Nicht-ASCII-Zeichen gibt es nichts zu entfernen
        folded = strip_diacritics(text)
        if folded != text:
            variants.append(_Variant(folded, base.spans))
        core = variants[-1]
        if any(unicodedata.category(ch).startswith("M") for ch in core.text):
            core = _drop_marks(core)
            variants.append(core)
    else:
        core = base
    extra = [core]
    if breaks:
        extra.append(_split_at_breaks(core, breaks))
    if re.search(r"[uoa]e", core.text, re.I):
        extra += [_fold_umschrift(v) for v in extra]
    variants += extra[1:]
    variants += [_drop_emphasis(v) for v in variants if any(ch in v.text for ch in _EMPHASIS)]
    found: list[Finding] = []
    for variant in variants:
        for f in _scan_words_in(variant.text):
            start, end = variant.spans[f.start][0], variant.spans[f.end - 1][1]
            if variant.extend_marks:
                while end < len(text) and unicodedata.category(text[end]).startswith("M"):
                    end += 1
            mapped = Finding(start, end, f.kind)
            if mapped not in found:
                found.append(mapped)
    return _merge_adjacent_numbers(text, sorted(found, key=lambda f: (f.start, f.end)))


def _merge_adjacent_numbers(text: str, findings: list[Finding]) -> list[Finding]:
    """Wortfundstellen, die nur durch Bindestrich, Leerraum oder „und/and“ getrennt sind, bilden eine Fundstelle
    („Three quarters“, „doppelt so hoch“)."""
    merged: list[Finding] = []
    for f in findings:
        if merged:
            last = merged[-1]
            gap = text[last.end: f.start]
            if f.start < last.end or re.fullmatch(r"[\s\-]*(?:und|and)?[\s\-]*", gap, re.I):
                merged[-1] = Finding(last.start, max(last.end, f.end), last.kind)
                continue
        merged.append(f)
    return merged


def scan_numbers(masked: str, invalid_slots: list[tuple[int, int]] = ()) -> list[Finding]:
    """Alle Fundstellen nackter Zahlen in einem maskierten Text, zusammengeführt bei Überlappung."""
    findings = sorted([*scan_digits(masked, invalid_slots), *scan_words(masked)], key=lambda f: (f.start, f.end))
    merged: list[Finding] = []
    for f in findings:
        if merged and f.start < merged[-1].end:
            last = merged[-1]
            merged[-1] = Finding(last.start, max(last.end, f.end), last.kind)
        else:
            merged.append(f)
    return merged


def has_trigger(term: str) -> bool:
    """Ob ein Name der Sitzung selbst nach einer Zahl aussieht („3M“, „Twenty-First …“) und deshalb als Ausnahme
    gebraucht wird."""
    return bool(scan_numbers(normalize(term).norm))
