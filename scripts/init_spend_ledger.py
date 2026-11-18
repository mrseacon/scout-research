"""Legt das Kostenbuch des Live-Modus einmalig und ausdrücklich an (Schritt 9b-1a, TA-2; Fable L-21, N-2).

    python scripts/init_spend_ledger.py

Der Ort ist fest: `<Home>/.scout-research/spend_ledger.json` (Home aus der Benutzerdatenbank). Das Skript legt den Ordner mit 0700
an (ein vorhandener, unsicherer Ordner wird nie umgebaut: Link, fremder Besitzer, andere Rechte) und darin ein leeres Buch im
Format 2 mit 0600 (`O_EXCL`). Ein vorhandenes Buch wird nie überschrieben. Ohne dieses Buch verweigert der Live-Modus den Lauf: ein
fehlendes Buch zählt nie als null. Kein Netzwerk, kein Modellaufruf.

Neuanlage nur mit Spur-Prüfung und Mensch: Enthält der Ordner schon irgendeine Datei (Sperrdateien, alte temp-Dateien: Spur eines
früheren Buchs, das jemand gelöscht haben könnte), verweigert das Skript. Stdin muss ein Terminal sein, und der Nutzer tippt `NEU`;
keine Bestätigung aus Argumenten, Umgebung oder Pipe.

Exit-Codes: 0 angelegt, 2 Ordner unsicher oder nicht anlegbar, 3 das Buch gibt es schon (nichts geändert), 4 der Ordner enthält
Spuren eines früheren Buchs, 5 kein Terminal, 6 nicht mit `NEU` bestätigt.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from scout_research.agent import spend  # noqa: E402
from scout_research.agent.spend import LedgerError, LedgerExistsError  # noqa: E402

CREATED_TEXT = "Kostenbuch angelegt: {path}"
EXISTS_TEXT = "Das Kostenbuch existiert bereits; nichts geändert."
TRACES_TEXT = "Der Ordner des Kostenbuchs enthält schon Dateien (Spur eines früheren Buchs); nichts angelegt. Nur von Hand klären."
NO_TTY_TEXT = "Die Neuanlage verlangt ein Terminal als Eingabe; nichts angelegt."
NOT_CONFIRMED_TEXT = "Nicht mit NEU bestätigt; nichts angelegt."
PROMPT = "Neues Kostenbuch anlegen? Zur Bestätigung exakt 'NEU' eingeben: "
INSECURE_TEXT = "Der Ordner des Kostenbuchs ist unsicher oder nicht anlegbar (Rechte 0700, kein Link, Besitzer = Nutzer); nichts angelegt."

EXIT_OK, EXIT_INSECURE, EXIT_EXISTS, EXIT_TRACES, EXIT_NO_TTY, EXIT_NOT_CONFIRMED = 0, 2, 3, 4, 5, 6


def main(argv: list[str] | None = None, *, directory: Path | None = None, isatty: Callable[[], bool] | None = None,
         input_fn: Callable[[str], str] | None = None) -> int:
    """`argv` ist leer (das Skript hat keine Optionen; der Ort ist fest). `directory`, `isatty` und `input_fn` ersetzen Ort, Terminal
    und Eingabe nur in Tests."""
    if argv:
        print("Das Skript hat keine Optionen; der Ort des Kostenbuchs ist fest.", file=sys.stderr)
        return EXIT_INSECURE
    if not (isatty or (lambda: sys.stdin is not None and sys.stdin.isatty()))():
        print(NO_TTY_TEXT, file=sys.stderr)
        return EXIT_NO_TTY
    try:
        base = Path(directory) if directory is not None else spend.ledger_dir()
        if base.exists() or base.is_symlink():
            spend.check_ledger_dir(base)  # ein vorhandener unsicherer Ordner wird nie umgebaut
            if (base / spend.LEDGER_FILE_NAME).exists() or (base / spend.LEDGER_FILE_NAME).is_symlink():
                raise LedgerExistsError("Kostenbuch existiert bereits")
            if any(base.iterdir()):
                print(TRACES_TEXT, file=sys.stderr)
                return EXIT_TRACES
        try:
            answer = (input_fn or input)(PROMPT)
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer != "NEU":
            print(NOT_CONFIRMED_TEXT, file=sys.stderr)
            return EXIT_NOT_CONFIRMED
        spend.create_ledger_dir(base)
        book = spend.create_book(base / spend.LEDGER_FILE_NAME)
    except LedgerExistsError:
        print(EXISTS_TEXT, file=sys.stderr)
        return EXIT_EXISTS
    except (LedgerError, OSError):
        print(INSECURE_TEXT, file=sys.stderr)
        return EXIT_INSECURE
    print(CREATED_TEXT.format(path=book))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
