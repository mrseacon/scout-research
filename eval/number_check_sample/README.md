# Näherungsmessung der Zahlenprüfung an Kommentartexten

**NÄHERUNG: Texte von Subagenten, nicht vom Modell im Betrieb; kein Messergebnis des Prompts.**

## Herkunft

135 Kommentare zu einer synthetischen Tabelle (Sitzung `base`/`base_en` des Prüfkorpus), geschrieben am 2026-12-26 von drei
Subagenten (Sonnet), die nur Systemprompt v1.1.0 und Tool-Ergebnisse kannten, nicht die Prüfung. Danach wurden die Texte
gemischt und anonymisiert, und ein weiterer Subagent (Opus) hat sie nach dem Wortlaut des Prompts eingestuft, bevor die
Prüfung zum ersten Mal über die Texte lief. Eine Einstufung ohne Zweitbewertung. Texte und Einstufungen werden nicht geändert.

## Format

- `texts.jsonl`: eine Zeile je Text mit `id`, `group` (`frei`, `gezielt`, `falsch`), `lang`, `kind` (Fehlerklasse bei `falsch`,
  Fokus bei `gezielt`, sonst `null`), `error` (Fehlerstelle bei `falsch`), `label` (`korrekt`, `verstoss`, `unklar`),
  `passages`, `reason`, `text`.
- `baseline.json`: Ergebnis eines Stands: `counts` (Zählungen), `aside` (Texte außerhalb der Nenner), `results` je Text
  (`ok`, `findings` als `code, kind, match, start, end`).

## Aufruf

    python -m eval.number_check_sample [--compare eval/number_check_sample/baseline.json] [--write PFAD]

Ein Test hält `baseline.json` gegen den aktuellen Code. Nach einer gewollten Änderung der Prüfung die Datei bewusst neu
schreiben (`--compare` und `--write` auf dieselbe Datei) und den Vergleich mit prüfen.

## Zählweise

- Fehlalarm: Text mit `korrekt` wird abgewiesen. `frei` und `gezielt` werden nie zusammengezählt; `gezielt` ist absichtlich
  knifflig und keine Rate.
- Übersehen (`falsch` mit `verstoss`): Text angenommen, oder abgewiesen, ohne dass ein Befund die Fehlerstelle berührt.
- `unklar` und Einstufungen gegen die Gruppe stehen einzeln und in keinem Nenner.

## Grenzen

Eine Tabelle, wenige Autoren (Texte einander ähnlich), Subagent statt Betriebsmodell. Die Verstöße sind absichtlich
geschrieben: Die Verteilung der Klassen ist gewählt, also keine Rate im Betrieb. Sachlich falsche Zuordnungen und
Richtungsaussagen werden nicht gemessen.
