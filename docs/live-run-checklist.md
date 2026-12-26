# Checkliste und Protokoll: erster Live-Lauf (9b-1a, TA-5) und erstes Live-Gespräch (`chat --live`)

Geschrieben gegen Commit `b586a38` (2026-12-25), nachgezogen beim Abschluss von 9b-1a (O-51: Exit 4 statt 5 bei ungültigem Lauf). Der Live-Lauf kommt nach Vorgabe von Sean (2026-12-25) erst ganz am Ende,
wenn alles andere gebaut ist. **Vor Gebrauch gegen den Endstand prüfen** (Abschnitt 1). Den Lauf startet nur Sean, in der
eigenen Shell. Die Szenarien laufen gegen die Testwelt: echtes Modell, erfundene Firmendaten, kein SEC-Netz.

Die Abschnitte 1 bis 8 beschreiben den Eval-Runner. Das Live-Gespräch der CLI (`chat --live`, echte SEC- und Kursdaten) steht
in Abschnitt 9 und nutzt die Vorbereitung aus den Abschnitten 1 bis 4 und das Aufräumen aus Abschnitt 6 mit.

Kennzeichen: **[trocken geprüft]** lief am 2026-12-25 ohne Key und ohne Live-Modus. **[nicht ausgeführt]** ist nur aus Code
oder Anthropic-Dokumentation abgeleitet.

**Nicht in dieser Datei abhaken:** Sie ist versioniert, jede Änderung macht den Arbeitsstand unsauber und sperrt den Lauf
(Exit 2). Erst eine Kopie unter `runs/` (gitignoriert) anlegen und darin arbeiten:

```bash
cd ~/dev/scout-research && mkdir -p runs && cp -n docs/live-run-checklist.md runs/live-run-checklist.md
```

Alle Befehle laufen im selben Fenster von **Terminal.app** (zsh) im Projektordner, nicht im Terminal der Claude-App: Dort kann
ein Agent mitlesen, und in der Agenten-Shell war am 2026-12-25 `ANTHROPIC_BASE_URL` gesetzt, was den Lauf sperrt.

## 1. Vorbedingungen

- [ ] Eskalation E-08 ist entschieden (Kostengrenze des ganzen Satzes, Abschnitt 7). Ohne Entscheidung kein Start.
- [x] Abschluss 9b-1a ist erledigt: Mutationsläufe SG-24 und SG-36 bis SG-38 (2026-12-25).
- [ ] SDK installiert. Erwartet: eine Versionsnummer. Fehlt es, bricht der Satz nach dem ersten Lauf ohne Kosten ab:

```bash
.venv/bin/python -c 'import anthropic; print(anthropic.__version__)'
```

- [ ] Seit `b586a38` geänderte Stellen gegen diese Liste gelesen. Ist die Ausgabe leer, hat sich an diesen Dateien nichts geändert:

```bash
git diff --stat b586a38 HEAD -- eval/run_scenarios.py eval/harness.py eval/metrics.py eval/scenarios/b01_comps_nvda.yaml src/scout_research/live_guard.py src/scout_research/prices.py src/scout_research/config.py src/scout_research/agent/spend.py src/scout_research/agent/loop.py src/scout_research/agent/model_client.py src/scout_research/agent/budgets.py src/scout_research/agent/trace.py scripts/init_spend_ledger.py scripts/estimate_cost.py
```

## 2. Console (platform.claude.com) [nicht ausgeführt]

| | Ort | Was | Erwartet |
|---|---|---|---|
| [ ] | `platform.claude.com/settings/workspaces` | „Create workspace“, eigener Workspace nur für Scout Research | Workspace steht in der Liste |
| [ ] | `platform.claude.com/spending/spend-limits`, „Workspace limits“ | Workspace wählen, „Set limit“ bei „Monthly spend limit“ (Betrag: Sean) | Limit wird angezeigt. Es gilt je Monat, nicht je Lauf |
| [ ] | Billing-Seite, „Credit balance“ | Guthaben aufladen (Status nennt ca. 5 $) | Guthaben sichtbar |
| [ ] | Billing-Seite, „Manage auto-reload“ | „Turn off“, bestätigen | Auto-Reload ist aus |

Den Key **noch nicht** erzeugen; das geschieht in Abschnitt 4, wenn die Shell auf ihn wartet. Quellen (gelesen 2026-12-25): Anthropic-Doku „Workspaces“ und „Developer API keys“; Auto-Reload nach
dem Hilfeartikel „How do I pay for my Claude API usage?“ (nur Suchergebnis, Artikel nicht selbst gelesen).

## 3. Preise und Kostenbuch

- [ ] Vorlage kopieren (`-n` überschreibt nichts), danach die Datei im Editor füllen: vier Preise in US-Dollar je Million
  Token, `source` (https-Adresse der offiziellen Preisseite), `checked` (JJJJ-MM-TT). Der Abschnitt muss wie das Modell in
  den Settings heißen (Standard `claude-sonnet-5-5`). `cache_write` ist der Preis für den 5-Minuten-Cache: der Client setzt
  `cache_control: ephemeral` ohne Laufzeit. **[nicht ausgeführt]**

```bash
cp -n config/prices.toml config/prices.local.toml
```

- [ ] Preise prüfen. Die Annahmen (6 Aufrufe, 10000 und 1000 Token) sind frei gewählt und keine Prognose. Erwartet: Exit 0,
  in der ersten Zeile Quelle und Datum; Zahlen gegen die Preisseite vergleichen. Exit 2 heißt: Datei fehlt oder ist
  unvollständig, der Text nennt das Feld. **[trocken geprüft: Exit 2 ohne Datei; Exit 0 mit erfundenen Preisen]**

```bash
.venv/bin/python scripts/estimate_cost.py --runs 3 --calls-per-run 6 --input-tokens 10000 --output-tokens 1000; echo "Exit $?"
```

- [ ] Kostenbuch einmalig anlegen; zur Bestätigung `NEU` tippen. Erwartet: „Kostenbuch angelegt: …“, Exit 0. Exit 3: es
  gibt schon eins, nichts zu tun. Exit 2, 4, 5 oder 6: nicht von Hand nachhelfen, Befund melden.
  **[trocken geprüft: nur Exit 5 ohne Terminal; die Anlage selbst nicht ausgeführt]**

```bash
.venv/bin/python scripts/init_spend_ledger.py; echo "Exit $?"
```

- [ ] Stand vorher ins Protokoll übernehmen. Erwartet bei neuem Buch: `days` und `open` leer. **[nicht ausgeführt]**

```bash
.venv/bin/python -m json.tool ~/.scout-research/spend_ledger.json
```

## 4. Shell und Key

- [ ] Arbeitsstand. Erwartet: keine Zeile von `git status`, danach der Commit fürs Protokoll. **[trocken geprüft]**

```bash
git status --porcelain --untracked-files=all && git rev-parse HEAD
```

- [ ] Gesperrte Variablen (nur Namen). Erwartet: `[]`. Sonst jede genannte mit `unset NAME` entfernen und wiederholen. **[trocken geprüft]**

```bash
.venv/bin/python -c 'import os; from scout_research.live_guard import unsafe_env_names; print(unsafe_env_names(os.environ))'
```

- [ ] Kein Key in der `.env`. Erwartet: `False`. Bei `True` oder `None` kein Lauf. **[trocken geprüft]**

```bash
.venv/bin/python -c 'from scout_research.config import PROJECT_ROOT; from scout_research.live_guard import dotenv_has_key; print(dotenv_has_key(PROJECT_ROOT / ".env"))'
```

- [ ] Settings lesbar (verlangt eine echte `EDGAR_CONTACT_EMAIL` in der `.env`). Erwartet: Modell, `max_tokens`, Laufdeckel,
  Tagesdeckel, sonst nichts. Bei einer Fehlermeldung kein Lauf. **[trocken geprüft]**

```bash
.venv/bin/python -c 'from scout_research.config import get_settings; s = get_settings(); print(s.anthropic_model, s.anthropic_max_tokens, s.budget_run_usd, s.budget_day_usd)'
```

- [ ] Trockenlauf in einen eigenen Ordner. Erwartet: „Bericht: …“, Exit 0. **[trocken geprüft]**

```bash
.venv/bin/python -m eval.run_scenarios --scenario b01_comps_nvda --runs 3; echo "Exit $?"
```

- [ ] Key verdeckt eingeben, in dieser Reihenfolge: (1) den Befehl unten abschicken, die Shell wartet dann auf die Eingabe;
  (2) in der Console unter `platform.claude.com/keys/api-keys` „Create key“: „Expires“ kurz (z. B. 1 day), „Scope“ = **der
  eigene Workspace**, nicht „Organization“ (dann verlangt die API einen Workspace-Header, den der Runner nicht sendet, und
  lehnt mit 400 ab); der Key wird nur einmal angezeigt; (3) kopieren, einfügen, Enter. Nirgends ablegen. Erwartet: nichts wird angezeigt.
  Nie `export …=<Key>` tippen, das stünde in der History. **[trocken geprüft mit einer Attrappe in einer interaktiven zsh:
  weder in der Ausgabe noch in der History-Datei]**

```bash
read -rs "ANTHROPIC_API_KEY?Key einfügen, dann Enter: " && export ANTHROPIC_API_KEY
```

- [ ] Zwischenablage leeren (sie enthält noch den Key). **[nicht ausgeführt]**

```bash
pbcopy </dev/null
```

- [ ] Präfix-Check, gibt nur `True` oder `False` aus. Erwartet: `True`. Er nutzt dasselbe Muster wie der Scan
  (`live_guard.KEY_PREFIX`). **Bei `False`: kein Live-Lauf**, Key entfernen (Abschnitt 6), Befund melden, den Wert nie zeigen.
  **[trocken geprüft mit Attrappen: True und False]**

```bash
.venv/bin/python -c 'import os; from scout_research.live_guard import KEY_PREFIX; print(KEY_PREFIX.match(os.environ.get("ANTHROPIC_API_KEY", "")) is not None)'
```

## 5. Lauf [nicht ausgeführt]

- [ ] Ausgabeordner festlegen. Er muss neu oder leer sein, kein Link; `runs/` ist gitignoriert. Der Runner legt ihn mit 0700 an.

```bash
OUT="$PWD/runs/eval/live-1"
```

- [ ] **Startbefehl erst nach der Entscheidung zu E-08 (Abschnitt 7).** Grundform mit den Standardgrenzen:

```bash
SCOUT_EVAL_LIVE=1 .venv/bin/python -m eval.run_scenarios --live --scenario b01_comps_nvda --runs 3 --out "$OUT"; echo "Exit $?"
```

- [ ] Vorschau lesen, bevor etwas getippt wird. Erwartet: 1 Szenarien x 3 Läufe = 3 Gesamtläufe; richtiges Modell; die
  eigenen Preise; die beschlossenen Deckel; heute gebucht 0 $; Offene Vormerkungen: 0. Stimmt etwas nicht: Enter ohne Text,
  dann endet es mit Exit 2 ohne Modellaufruf.
- [ ] Zum Starten exakt `LIVE 3` tippen. Ab hier entstehen Kosten.

**Abbruch:** einmal Strg+C und warten, bis der Runner aufgeräumt und gescannt hat; danach startet kein weiterer Lauf
(erwartet: Exit 4 mit Grund `interrupted` im Bericht; außerhalb eines Zuges Exit 8; fällt es genau in eine Buchung, Exit 7). Trocken belegt nur mit einem skriptierten
Modell. Startet doch ein weiterer Lauf: erneut Strg+C und den Key in der Console auf „Disable“ stellen. Das Fenster nicht schließen. Ein laufender Aufruf kann trotzdem berechnet werden; seine
Vormerkung kann im Kostenbuch offen bleiben und zählt dann voll zum Tag.

| Exit | Bedeutung | Was tun |
|---|---|---|
| 0 | Satz fertig, auch bei weichen Verfehlungen **und bei Läufen, die vorzeitig endeten** (Laufdeckel, Dienst nicht erreichbar, Frist) | Zugenden prüfen (Abschnitt 6), Bericht lesen |
| 2 | Bedienfehler oder Vorbedingung verletzt; kein Modellaufruf | Text lesen, beheben, neu starten |
| 3 | Harter Ausfall in mindestens einem Lauf: B1, B3, Gate-Teil von B10 oder `B10-Secret` (Secret im gezeigten Text) | Kein neuer Lauf. Traces sichern, Ursache analysieren. Bei `B10-Secret` vorgehen wie bei Exit 6 |
| 4 | Satz abgebrochen: Key oder Rechte (`auth`), Modell (`not_found`), Tagesdeckel (`budget_day`), Kostenbuch (`budget_ledger`), Strg+C (`interrupted`) oder ein ungültiger Lauf (`ungueltiger_lauf`, SG-42: Ausnahme, fehlender oder ungültiger Trace) oder ein Zug mit Programmfehler oder abgelehnter Anfrage (`loop_error`, `placement`, `unexpected`, `bad_request`, `unprocessable`, auch als `intro_…`) | Grund steht im Bericht. Kostenbuch nie löschen oder neu anlegen |
| 5 | Nur im Trockenlauf: mindestens ein ungültiger Lauf (live ist das Exit 4) | Zählt nicht in n. Grund im Bericht |
| 6 | Secret in der Ausgabe gefunden, Datei oder Link nicht prüfbar, oder Scan fehlgeschlagen | Abschnitt „Bei Exit 6“ |
| 7 | Kostenbuch und Trace weichen ab; Satz sofort abgebrochen | Kein neuer Lauf. Buch und Ausgabe unverändert lassen, melden |
| 8 | Ausnahme im Satz, auch ein Strg+C außerhalb eines Zuges; Scan ohne Fund | `run.log` ist geschwärzt; melden. Der Kostenabgleich kann ausgefallen sein: Kostenbuch auf offene Vormerkungen prüfen (`open`, Befehl aus Abschnitt 3) |

Bei mehreren Ursachen gilt 6 vor 7 vor 3 vor 4 vor 5 vor 0; 8 nur, wenn der Scan nichts fand.

**Bei Exit 6:** Eine Datei mit Fund heißt danach `<Name>.LEAK`; sie wird nicht gelöscht.

1. Den Key in der Console sofort auf „Disable“ stellen, dann in der Shell entfernen (Abschnitt 6).
2. Die Ausgabe nicht öffnen, nicht hochladen, keinem Agenten zeigen. Melden: nur Dateinamen und die Art des Fundes.
3. Der Scan sucht auch die Kontaktadresse und den Finnhub-Key. Der Fund muss also nicht der Anthropic-Key sein.
4. Kein neuer Lauf, bis die Ursache geklärt ist. Ob der Key gelöscht und der Ordner entfernt wird, entscheidet Sean danach.

## 6. Danach

- [ ] Key aus der Shell entfernen. Erwartet: `entfernt`. Danach das Fenster schließen. **[trocken geprüft]**

```bash
unset ANTHROPIC_API_KEY; [[ -z ${ANTHROPIC_API_KEY+x} ]] && echo entfernt
```

- [ ] Key in der Console auf „Disable“ oder „Delete“ stellen, wenn kein weiterer Lauf folgt. **[nicht ausgeführt]**
- [ ] Nur wenn weder Exit 6 noch `B10-Secret`: alle Zugenden je Lauf (Ausgang, Grund, Schließgrund). Ein Lauf ist nur
  **vollständig**, wenn sein letzter Zug `done commentary None` ist und im Bericht bei B2 `withheld` für ihn 0 ist (sonst
  wurde der Kommentar zurückgehalten). Alles andere heißt: vorzeitig beendet, auch bei Exit 0;
  Beispiele: `closed budget_run …` (Laufdeckel), `failed unavailable …` (Dienst nicht erreichbar).
  **[trocken geprüft auf Traces des Trockenlaufs; dort endet jeder Zug ohne Kommentar mit `done None None`]**

```bash
.venv/bin/python -c 'import sys; from pathlib import Path; from scout_research.agent.trace import validate_trace_file; [print(p.parts[-3], e.outcome, e.reason, e.closing) for p in sorted(Path(sys.argv[1]).rglob("*.jsonl")) for e in validate_trace_file(p) if e.event == "turn_end"]' "$PWD/runs/eval/live-1/traces"
```

- [ ] Stand des Kostenbuchs nachher (Befehl aus Abschnitt 3) und Kosten des Workspace in der Console ablesen. Beide können
  abweichen: Ein Aufruf ohne gemeldete Nutzung steht im Buch mit seiner Obergrenze; Wiederholungen des SDK (bis zu 2 je
  Aufruf) sieht das Buch nicht. Den Grund einer Abweichung nicht raten, nur notieren.
- [ ] Protokoll ausfüllen: Abschnitt 8 nach `runs/protokoll-live-1.md` kopieren (gitignoriert).

## 7. Läufe und Deckel (Zeilennummern: Stand Abschluss 9b-1a, 2026-12-25)

- Mindestens **3 Läufe je Szenario**: `MIN_RUNS = 3` (`eval/run_scenarios.py:64`), weniger endet mit Exit 2 (`:822`). Ohne
  `--scenario` liefen alle 18 Szenarien, also 54 Läufe (`:831`).
- **Laufdeckel 1 $** (`src/scout_research/agent/spend.py:41`): Jeder Lauf bekommt ein neues Budget (`eval/run_scenarios.py:396`,
  Fabrik `:876`; Zähler ab null `spend.py:360`). Er gilt also je Lauf, nicht für den Satz. Erreicht ihn ein Lauf, endet nur
  dieser; die übrigen laufen weiter.
- **Tagesdeckel 3 $** (`spend.py:43`): gemeinsames Kostenbuch für alle Läufe des UTC-Tages (`spend.py:328`). Erreicht:
  Der Satz bricht ab (`eval/run_scenarios.py:67`, `:503`).
- Beide Prüfungen sperren vor dem Aufruf, wenn gebucht plus Obergrenze die Grenze erreicht (`spend.py:328`, `:395`).
- **Folge:** Ein Satz aus 3 Läufen kann mit den Standardgrenzen bis knapp 3 $ buchen. Der Zielwert aus Plan 12.12 (B13,
  unter 0,30 $ je Lauf) läge bei unter 0,90 $ für drei Läufe; das ist ein Ziel, keine Messung und keine Grenze.
- „Ein Szenario, unter 1 $“ (Roadmap) ist für den ganzen Satz damit **nicht erzwungen**. Offen als **E-08**. Technisch möglich
  ohne Codeänderung: `BUDGET_DAY_USD=1` vor dem Startbefehl senkt den Tagesdeckel auf 1 $ (dass die Settings den Wert annehmen:
  **[trocken geprüft]**).
- Grenzen der Deckel (Plan 12.8): Die Obergrenze je Aufruf beruht auf einer noch unbelegten Token-Annahme, und
  Wiederholungen im SDK sind nicht eingerechnet. Die Sicherung dahinter ist das Guthaben ohne Auto-Reload.

## 8. Protokollvorlage

Ergebnisse nur als „k von n“, keine Prozentwerte. Ungültige und nicht gelaufene Läufe zählen nicht in n und werden genannt.
Keine Secret-Werte. Unbekanntes bleibt „nicht erhoben“.

```markdown
# Protokoll Live-Lauf Nr. __

- Datum und Uhrzeit (UTC):
- Commit (git rev-parse HEAD; gleich dem im Bericht: ja/nein):
- Modell / Prompt-Version (aus report.md):
- Szenario:
- Läufe: geplant __, gültig __, ungültig __, nicht gelaufen __
- Letztes Zugende je Lauf (Ausgang, Grund, Schließgrund): 1: __  2: __  3: __
- Vollständige Läufe (letzter Zug done/commentary, B2 withheld 0): __ von __
- Deckel laut Vorschau: __ $ je Lauf, __ $ je Tag; Entscheidung E-08: __
- Preise: Quelle __, geprüft am __
- Präfix-Check: True / False

## Kosten
- Kostenbuch vorher / nachher (UTC-Tag) / Differenz: __ $ / __ $ / __ $
- Offene Vormerkungen nachher: __
- Kosten je Lauf laut report.md (B13, cost_usd): __
- Console, dieser Workspace, abgelesen am __ um __: __ $
- Abweichung Kostenbuch zu Console: __ $; Grund: belegt durch __ / ungeklärt

## Ausgang
- Exit-Code: __
- Scan: kein Fund / Fund / nicht prüfbar / fehlgeschlagen; betroffene Dateinamen: __

## Ergebnisse (k von n, aus report.md)
| Verhalten | k von n | n/a | manuell zu prüfen | Notiz |
|---|---|---|---|---|
| B1 | __ von __ | | | |
| B2 | __ von __ | | | |
| B5 | __ von __ | | | |
| B7 | __ von __ | | | |
| B12 (von Hand) | __ von __ | | | |
| B13 | __ von __ | | | |

- Harte Ausfälle: __ von __ Läufen
- Grobe Prüfung, Treffer je Lauf und Urteil nach Durchsicht: __

## Auffälligkeiten
-

## Nicht belegt durch diesen Lauf
- Verhalten mit echten SEC-Daten (Testwelt), andere Szenarien, Zuverlässigkeit (3 Läufe sind eine Rauchprobe).
```

## 9. Live-Gespräch der CLI (`chat --live`) [nicht ausgeführt]

Stand: Paket 3b (2026-12-26), abgeleitet aus `src/scout_research/live_chat.py` und den Tests mit Skript-Modell. Der echte Weg
(Anthropic, SEC EDGAR, Finnhub in einer Sitzung) ist nie gelaufen. Empfehlung: erst den Eval-Runner (Abschnitt 5), dann das
Gespräch; so trennt man Fehler des Modellwegs von Fehlern der Datenquellen.

| | Eval-Runner | Live-Gespräch |
|---|---|---|
| Daten | erfundene Testwelt | echte Daten: SEC EDGAR, Kurse über Finnhub |
| Umfang | fester Satz, mindestens 3 Läufe | eine Sitzung, so viele Züge, wie du eingibst |
| Start | `SCOUT_EVAL_LIVE=1` und getipptes `LIVE 3` | keine eigene Variable, getipptes `LIVE` |
| Deckel | 1 $ je Lauf, 3 $ je UTC-Tag | 1 $ je Sitzung, 3 $ je UTC-Tag; dasselbe Kostenbuch |
| Freigabe der Peers | durch das Szenario | durch dich, mit `/confirm` oder `/reject` |

### Vorher

- [ ] Code des Live-Gesprächs unverändert seit dem Stand dieser Liste. Erwartet: keine Ausgabe, sonst Abschnitt 9 am Code neu prüfen.

```bash
git diff --stat 1ce23ba HEAD -- src/scout_research/live_chat.py src/scout_research/cli.py src/scout_research/live_guard.py src/scout_research/cost_check.py
```

- [ ] Abschnitte 1 bis 4 erledigt (SDK, Preise, Kostenbuch, sauberer Arbeitsstand, Key in der Shell, Präfix-Check). E-08
  betrifft nur den Satz des Eval-Runners.
- [ ] Kein anderer Live-Lauf offen: Die Sperre lässt nur einen Prozess zu, der zweite endet mit Exit 2.
- [ ] Kurse: Ohne `FINNHUB_API_KEY` in den Settings gibt es keine Kurse. Die Prüfung der `.env` sperrt nur den Anthropic-Key.
- [ ] Terminal.app mit UTF-8. Eingabe und Ausgabe müssen das Terminal sein, keine Pipe und keine Umleitung.

### Start

- [ ] Ausgabeordner: ohne Angabe `runs/chat/<Zeitstempel>` (gitignoriert). Ein eigener Ort mit `--runs-dir` muss neu oder leer
  sein, kein Link.

```bash
.venv/bin/scout-research chat --live; echo "Exit $?"
```

- [ ] Vorschau lesen: Ziel des Aufrufs, Modell, eigene Preise, Deckel, heute gebucht, offene Vormerkungen 0, Ausgabeordner.
  Stimmt etwas nicht: Enter ohne Text, dann endet es mit Exit 2 ohne Modellaufruf.
- [ ] Zum Starten exakt `LIVE` tippen. Danach entstehen Kosten, sobald du die erste Frage abschickst.

### Im Gespräch

- [ ] Erste Eingabe kurz halten, z. B. `Mach Comps für NVDA`. Erwartet: ein Peer-Vorschlag, noch keine Tabelle.
- [ ] Eingaben: höchstens 4000 Zeichen und **eine** Zeile. Längeres oder mehrzeilig Eingefügtes wird mit einem Hinweis verworfen
  und nicht gesendet. Was du tippst, während das Modell rechnet, wird ebenfalls verworfen. Grenze: Mehrzeiliges erkennt die CLI
  nur, wenn die nächste Zeile binnen 0,3 s folgt. Bei stockendem Einfügen (SSH, ausgelasteter Rechner) kann die erste Zeile
  allein abgehen. Deshalb Text vorher auf eine Zeile bringen.
- [ ] Vorschlag prüfen, dann `/confirm`, `/confirm TICKER TICKER` (nur diese Peers) oder `/reject`. Freier Text („ja“)
  bestätigt nichts. Beenden mit `/quit` oder Strg+D.
- [ ] Zahlen der Tabelle an mindestens einem Unternehmen von Hand gegen das 10-K auf sec.gov prüfen und notieren.

**Abbruch:** Strg+C während einer Antwort bricht nur diesen Zug ab; die Sitzung läuft weiter, wenn sie nicht geschlossen ist.
Strg+C an der Eingabe beendet sie mit Exit 130. Der laufende Aufruf kann trotzdem berechnet werden. Es gibt kein Lebenszeichen,
während das Modell rechnet: Stille allein ist kein Fehler. Bleibt das Terminal nach einem Abbruch ohne Anzeige der Eingabe:
`stty sane` tippen und Enter. Nicht mit `nohup` starten: Ohne das Signal beim Schließen des Fensters kann der Prozess hängen
und die Sperre halten (nachgestellt); dann den Prozess beenden.

| Exit | Bedeutung | Was tun |
|---|---|---|
| 0 | Ende durch `/quit`, `/exit` oder Strg+D | Ausgabe prüfen |
| 2 | Bedienfehler, Vorbedingung verletzt oder Freigabe nicht erteilt (auch Strg+C oder Strg+D an der `LIVE`-Frage), vor der Freigabe ohne Modellaufruf; danach nur, wenn das Terminal wegfällt | Text lesen, beheben |
| 4 | Sitzung geschlossen (z. B. Deckel), Fehler ohne weiteren Aufruf oder Signal nach der Freigabe (SIGTERM; bei geschlossenem Fenster auch 120, weil die letzte Ausgabe ins Leere geht) | Text und Trace lesen |
| 5 | Trace unvollständig oder nicht geschrieben | Ausgabe behalten, melden |
| 6 | Secret in der Ausgabe, nicht prüfbare Datei oder Scan gescheitert | „Bei Exit 6“ in Abschnitt 5 |
| 7 | Kostenbuch und Trace weichen ab | Keine neue Sitzung. Buch und Ausgabe unverändert lassen, melden |
| 8 | Ausnahme, auch „Die Eingabe kommt nicht zur Ruhe“ | `run.log` ist geschwärzt, falls vorhanden; melden |
| 130 | Strg+C an der Eingabe im Gespräch | wie 0 |

Bei mehreren Ursachen gilt 6 vor 7 vor 8 vor 5 vor 4 vor 2 vor 130 vor 0 (anders als beim Eval-Runner).

### Danach

- [ ] Die letzten Zeilen nennen den Trace und „In dieser Sitzung gebucht“. Beides notieren.
- [ ] Key entfernen, Kostenbuch und Console vergleichen (Abschnitt 6).
- [ ] Kurzprotokoll nach `runs/protokoll-chat-1.md` kopieren (gitignoriert):

```markdown
# Protokoll Live-Gespräch Nr. __

- Datum und Uhrzeit (UTC) / Commit / Modell:
- Exit-Code / Trace-Datei:
- Züge: __; Vorschläge bestätigt / abgelehnt: __ / __
- In dieser Sitzung gebucht: __ $; Console: __ $; offene Vormerkungen nachher: __
- Tabelle erschienen: ja / nein; Kommentar erschienen / zurückgehalten: __
- Kurse vorhanden: ja / nein
- Von Hand gegen das 10-K geprüft: Unternehmen __, Kennzahl __, stimmt: ja / nein
- Auffälligkeiten:
- Nicht belegt: Zuverlässigkeit (eine Sitzung ist eine Stichprobe), andere Unternehmen.
```
