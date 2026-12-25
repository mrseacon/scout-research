"""Schutz vor und nach einem Live-Lauf (Plan 12.10; TA-1 aus Schritt 9b-1a): Prüfung der Umgebung, des Keys und des
Arbeitsstands vor dem Lauf; Logging mit Schwärzung und Scan der Ausgaben (N2) währenddessen und danach.

Ein eigenes Modul, weil CLI (`live_chat.py`) und Runner (`eval/run_scenarios.py`) dasselbe brauchen. Hier steht kein Netz- und kein SDK-Zugriff, und nirgends ein Secret-Wert in einer Ausgabe: Die
Prüfungen der Umgebung und der .env liefern Namen oder Wahrheitswerte, nie Werte.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import subprocess
import sys
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote, quote_plus

from pydantic_settings.sources import read_env_file

from scout_research.agent.budgets import LoopConfig, Price
from scout_research.agent.spend import LedgerError, LiveLock, LiveLockBusy
from scout_research.config import secret_value
from scout_research.prices import PRICE_FIELDS
from scout_research.tools.sanitize import RedactingFilter, Redactor

SDK_LOGGERS = ("anthropic", "httpx", "httpx2")
MIN_SECRET_LEN = 8
"""Kürzere Werte werden beim Scan ignoriert: Sie träfen zufällig und belegten kein Leck."""
ANTHROPIC_LOG_WARNING = "Warnung: ANTHROPIC_LOG ist gesetzt; das SDK-Logging kann mehr ausgeben als vorgesehen (Plan 12.10)."
ALLOWED_ANTHROPIC_NAMES = frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_EFFORT", "ANTHROPIC_MAX_TOKENS"})
"""Die Settings-Namen; jede andere Variable mit Präfix `ANTHROPIC_` sperrt (SDK 1.17.0 liest u. a. `ANTHROPIC_BASE_URL`,
`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_CUSTOM_HEADERS`, `ANTHROPIC_LOG`, `ANTHROPIC_PROFILE`, `ANTHROPIC_OPEN_TELEMETRY*` und die
Bedrock-, Vertex- und Foundry-Variablen; das Präfix fängt auch künftige)."""
BLOCKED_NAMES_ANY_CASE = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
                                    "CURL_CA_BUNDLE", "SSLKEYLOGFILE"})
"""Gesperrt ohne Rücksicht auf Groß- und Kleinschreibung (`urllib.getproxies` liest beide Schreibweisen)."""
BLOCKED_PREFIX_OTEL = "OTEL_"
KEY_FORM = re.compile(r"[A-Za-z0-9_-]{20,256}")
"""Form des Keys (L-02): Länge 20 bis 256, nur ASCII `[A-Za-z0-9_-]`; kein Präfix-Zwang."""
GIT_TIMEOUT_SECONDS = 30
GitRunner = Callable[[list[str], Path, Mapping[str, str]], tuple[int, str]]
"""`(Argumente, Arbeitsordner, Umgebung) -> (Exit-Code, Standardausgabe)`; Tests setzen eine Attrappe ein."""
KEY_ENV = "ANTHROPIC_API_KEY"
NO_KEY_TEXT = "Live-Modus: ANTHROPIC_API_KEY fehlt in der Shell-Umgebung (der Key gilt nur aus der Shell-Umgebung)."
UNSAFE_ENV_TEXT = "Live-Modus: unsichere Umgebungsvariablen gesetzt: {names}. Bitte in dieser Shell entfernen (unset)."
DOTENV_KEY_TEXT = "Live-Modus: In der .env der Projektwurzel steht ein ANTHROPIC_API_KEY oder sie ist nicht prüfbar. Eintrag entfernen; der Key gilt nur aus der Shell-Umgebung."
KEY_FORM_TEXT = "Live-Modus: ANTHROPIC_API_KEY hat keine gültige Form (Länge oder Zeichen)."
NOT_A_PROJECT_TEXT = "Live-Modus: Die Projektwurzel ist nicht auffindbar (pyproject.toml fehlt); nur aus dem Checkout, editierbar installiert."
DIRTY_TREE_TEXT = "Live-Modus: Der Arbeitsstand ist nicht sauber oder nicht prüfbar (git status). Erst committen oder aufräumen."
OUT_NOT_EMPTY_TEXT = "Live-Modus: --out muss ein neuer oder leerer Ordner sein (kein Link)."
OUT_NOT_IGNORED_TEXT = "Live-Modus: --out liegt im Repository und wird von git nicht ignoriert (git check-ignore); anderen Ordner wählen."
FAULT_REASONS = frozenset(("loop_error", "placement", "bad_request", "unprocessable", "unexpected",
                           "intro_bad_request", "intro_unprocessable", "intro_unexpected"))
"""Zuggründe, die auf einen Fehler im Code oder in der Request-Form deuten (SG-42): live kein weiterer Lauf."""
KEY_SOURCES_DIFFER_TEXT = "Live-Modus: Settings und Shell-Umgebung liefern verschiedene ANTHROPIC_API_KEY-Werte; Quelle unklar."
NO_SETTINGS_TEXT = "Live-Modus: Die Settings sind nicht lesbar (siehe .env)."
LEDGER_UNREADABLE_TEXT = "Live-Modus: Das Kostenbuch ist nicht lesbar; ohne Tagessumme kein Live-Lauf."
LOCK_BUSY_TEXT = "Live-Modus: Ein anderer Live-Lauf läuft gerade (Sperre belegt)."
LOCK_UNAVAILABLE_TEXT = ("Live-Modus: Der Ordner des Kostenbuchs fehlt oder ist unsicher (Rechte, Link, Besitzer); "
                         "einmalig anlegen mit scripts/init_spend_ledger.py.")
SECRET_FOUND_TEXT = "Secret in der Ausgabe gefunden (Wert nicht angezeigt). Betroffene Dateien: {files}. Ausgabe nicht weitergeben."
UNCHECKABLE_TEXT = "Nicht prüfbar (Datei nicht lesbar): {files}."
LINK_TEXT = "Nicht geprüft (Link): {files}."
NO_PRICE_TEXT = ("Live-Modus: Preise in config/prices.local.toml fehlen, sind unvollständig oder nicht plausibel. "
                 "Vorlage kopieren und aus der offiziellen Preisseite pflegen.")
SCAN_FAILED_TEXT = "Scan fehlgeschlagen; die Ausgabe gilt als nicht geprüft."
REDACTOR_SELFTEST_TEXT = "Live-Modus: Der Redactor schwärzt mindestens ein Secret des Laufs nicht; kein Client gebaut, kein Lauf."
_HANDLER_MARK = "_scout_live_guard"
_saved_levels: dict[str, int] = {}


def setup_logging(redactor: Redactor, *, stream: TextIO | None = None, log_path: Path | None = None,
                  env: Mapping[str, str] | None = None, stderr: bool = True) -> list[logging.Handler]:
    """SDK-Logger auf `WARNING`; je Ausgabe ein Handler am Root-Logger mit `RedactingFilter` und Formatter `%(message)s`.

    Der Filter hängt am Handler, nicht am Logger: Er wirkt dadurch auf Einträge jedes Loggers (12.10). Ein früherer Aufruf wird
    zuerst zurückgenommen. Mit `stderr=False` (Live-Chat) entfällt der Handler auf `stream`/stderr. Gibt die Handler zurück (für `teardown_logging`). Ist `ANTHROPIC_LOG` gesetzt, steht eine feste Warnung
    auf stderr."""
    teardown_logging()
    for name in SDK_LOGGERS:
        logger = logging.getLogger(name)
        _saved_levels.setdefault(name, logger.level)
        logger.setLevel(logging.WARNING)
    handlers: list[logging.Handler] = [logging.StreamHandler(stream or sys.stderr)] if stderr else []
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    root = logging.getLogger()
    for handler in handlers:
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler.addFilter(RedactingFilter(redactor))
        handler.setLevel(logging.WARNING)
        setattr(handler, _HANDLER_MARK, True)
        root.addHandler(handler)
    if "ANTHROPIC_LOG" in (os.environ if env is None else env):
        print(ANTHROPIC_LOG_WARNING, file=sys.stderr)
    return handlers


def teardown_logging() -> None:
    """Nimmt die Handler und die Pegel der SDK-Logger von `setup_logging` zurück und schließt die Handler."""
    for name, level in _saved_levels.items():
        logging.getLogger(name).setLevel(level)
    _saved_levels.clear()
    root = logging.getLogger()
    for handler in [h for h in root.handlers if getattr(h, _HANDLER_MARK, False)]:
        root.removeHandler(handler)
        handler.close()


def secrets_of(settings: Any) -> list[str]:
    """Die Secrets eines Live-Laufs aus den Settings: beide Schlüssel, Kontaktadresse, User-Agent (leere entfallen)."""
    values = (secret_value(settings.anthropic_api_key), secret_value(settings.finnhub_api_key), settings.edgar_contact_email,
              settings.edgar_user_agent)
    return [v for v in values if isinstance(v, str) and v]


@dataclass(frozen=True)
class Finding:
    path: Path
    kind: str
    """`secret` (Wert gefunden), `unreadable` (nicht prüfbar) oder `link` (Symlink, nicht gefolgt, nicht geprüft)."""


FRAGMENT_LEN = 12
"""Länge der Teilstücke (Anfang und Ende) eines API-Keys, die zusätzlich gesucht werden."""
LEAK_SUFFIX = ".LEAK"
KEY_PREFIX = re.compile(r"sk-ant-[a-z0-9]+-")
"""Öffentliches Präfix eines Anthropic-Keys (`sk-ant-api03-`); das Anfangs-Teilstück beginnt dahinter (O-47)."""


def _encoded_needles(secret: str) -> set[bytes]:
    """Kodierte Formen eines Secrets: URL-kodiert (`quote`, `quote_plus`) und Base64 (Standard und urlsafe) in allen drei
    Byte-Verschiebungen. Von der Base64-Kodierung bleibt nur der stabile innere Teil (Zeichen, die ganz im Secret liegen,
    ohne Padding), damit das Secret an jeder Stelle kodierter Daten gefunden wird."""
    raw = secret.encode("utf-8")
    found = {quote(secret, safe=""), quote_plus(secret)} - {secret}
    needles = {f.encode("utf-8") for f in found}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        for shift in range(3):
            text = encode(b"\0" * shift + raw).decode("ascii").rstrip("=")
            stable = text[-(-8 * shift // 6):(8 * (shift + len(raw))) // 6]  # ab dem ersten reinen Zeichen, bis zum letzten vollen
            if stable:
                needles.add(stable.encode("ascii"))
    return needles


def _mark_leak(file: Path) -> Path:
    """Benennt die Datei in `<name>.LEAK` um (nie löschen, nie ein vorhandenes Ziel überschreiben: dann `.LEAK.1`, `.LEAK.2` …).
    Schlägt das Umbenennen fehl, bleibt der alte Pfad."""
    target, counter = file.with_name(file.name + LEAK_SUFFIX), 0
    while os.path.lexists(target):
        counter += 1
        target = file.with_name(f"{file.name}{LEAK_SUFFIX}.{counter}")
    try:
        file.rename(target)
    except OSError:
        return file
    return target


def scan_findings(paths: Iterable[Path], secrets: Iterable[str], *, fragment_secrets: Iterable[str] = (),
                  mark: bool = False) -> list[Finding]:
    """Alle Dateien unter den Pfaden (rekursiv, Symlinks werden nicht verfolgt) auf die Secret-Werte durchsuchen: wörtlich und
    in kodierter Form (URL-kodiert, Base64 in drei Verschiebungen). Von `fragment_secrets` (API-Keys) werden zusätzlich die ersten
    und letzten `FRAGMENT_LEN` Zeichen gesucht; für Adressen und User-Agent gäbe das Fehlalarme. Gibt Fundstellen ohne Wert zurück.
    Werte unter `MIN_SECRET_LEN` Zeichen werden ignoriert. Mit `mark=True` (nur der Live-Lauf) wird eine Datei mit Fund in `<name>.LEAK` umbenannt (der Fund trägt den
    neuen Pfad); sonst bleibt jede Datei, wie sie ist. Was sich nicht prüfen lässt (nicht lesbare Datei, Symlink), wird als eigene Art gemeldet (fail closed). Ohne
    prüfbare Secrets entfällt der Scan."""
    needles: set[bytes] = set()
    for secret in {s for s in secrets if s and len(s) >= MIN_SECRET_LEN}:
        needles.add(secret.encode("utf-8"))
        needles |= _encoded_needles(secret)
    for secret in {s for s in fragment_secrets if s and len(s) > FRAGMENT_LEN}:
        start = prefix.end() if (prefix := KEY_PREFIX.match(secret)) else 0  # das Präfix ist öffentlich und kein Beleg (O-47)
        head = secret[start:start + FRAGMENT_LEN]
        needles |= {n.encode("utf-8") for n in (head, secret[-FRAGMENT_LEN:]) if len(n) == FRAGMENT_LEN}
    if not needles:
        return []
    candidates: list[Path] = []
    findings: list[Finding] = []
    for path in map(Path, paths):
        if path.is_symlink():
            findings.append(Finding(path, "link"))
        elif path.is_dir():
            def unreadable(error: OSError) -> None:
                findings.append(Finding(Path(error.filename or path), "unreadable"))

            for root, dirs, files in os.walk(path, followlinks=False, onerror=unreadable):
                for name in sorted(dirs + files):
                    entry = Path(root) / name
                    if entry.is_symlink():
                        findings.append(Finding(entry, "link"))
                    elif name in files:
                        candidates.append(entry)
        elif path.is_file():
            candidates.append(path)
    for file in dict.fromkeys(sorted(candidates)):
        try:
            data = file.read_bytes()
        except OSError:
            findings.append(Finding(file, "unreadable"))
            continue
        if any(needle in data for needle in needles):
            findings.append(Finding(_mark_leak(file) if mark else file, "secret"))
    return findings


def scan_outputs(paths: Iterable[Path], secrets: Iterable[str]) -> list[Path]:
    """Die betroffenen Dateien aus `scan_findings` (Fund, nicht prüfbar oder Link), nie ein Wert."""
    return [f.path for f in scan_findings(paths, secrets)]


# --- Prüfungen vor dem Live-Lauf (TA-1, Schritt 9b-1a) ---------------------------------------------------------------------


def unsafe_env_names(env: Mapping[str, str]) -> list[str]:
    """Die sortierten **Namen** der gesperrten Variablen in `env` (nie ein Wert); eine leer gesetzte zählt (L-13, L-14).

    Gesperrt: jede `ANTHROPIC_*` außer den Settings-Namen (`ALLOWED_ANTHROPIC_NAMES`); `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`,
    `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `SSLKEYLOGFILE` in jeder Schreibweise; jede `OTEL_*`.
    Sie könnten das Ziel des Clients, den Weg dorthin oder die Telemetrie ändern."""
    found = []
    for name in env:
        if name.startswith("ANTHROPIC_") and name not in ALLOWED_ANTHROPIC_NAMES:
            found.append(name)
        elif name.upper() in BLOCKED_NAMES_ANY_CASE or name.startswith(BLOCKED_PREFIX_OTEL):
            found.append(name)
    return sorted(found)


def key_form_ok(key: str) -> bool:
    """Ob der Key die erlaubte Form hat (L-02): 20 bis 256 Zeichen aus `[A-Za-z0-9_-]`, kein Zeilenende, nur ASCII."""
    return KEY_FORM.fullmatch(key) is not None


_DOTENV_KEY_LINE = re.compile(r"(?:export[ \t]+)?ANTHROPIC_API_KEY[ \t]*=(?P<value>.*)", re.IGNORECASE)


def dotenv_has_key(path: Path) -> bool | None:
    """Ob die .env unter `path` eine Zeile `ANTHROPIC_API_KEY=` mit nicht leerem Wert hat (L-17; auch mit `export`, Leerzeichen
    und Anführungszeichen, Namen ohne Rücksicht auf Groß- und Kleinschreibung wie bei den Settings). Fehlt die Datei: `False`.
    Ist sie vorhanden, aber nicht lesbar (Rechte, Ordner, kein UTF-8): `None` (nicht prüfbar, der Aufrufer bricht ab). Nie ein Wert.

    Zwei Leser, ein Treffer genügt: `pydantic_settings.sources.read_env_file` (derselbe Parser wie pydantic-settings: Namen in Anführungszeichen,
    mehrzeilige Werte) und die Zeilenregel als zusätzliche Absicherung."""
    try:
        if not os.path.lexists(path):
            return False
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, ValueError):  # UnicodeDecodeError ist ein ValueError
        return None
    try:
        with warnings.catch_warnings():  # die Funktion ist als veraltet gemeldet; sie ist der Parser der Settings und deklariert
            warnings.simplefilter("ignore", DeprecationWarning)
            values = read_env_file(Path(path), encoding="utf-8-sig", case_sensitive=False)
        for name, value in values.items():
            if name.strip("\"'").upper() == "ANTHROPIC_API_KEY" and value is not None and value.strip():
                return True
    except Exception:  # noqa: BLE001 — der Parser versagt: nicht prüfbar (fail closed)
        return None
    for line in text.splitlines():
        match = _DOTENV_KEY_LINE.fullmatch(line.strip())
        if match and match.group("value").strip().strip("\"'").strip():
            return True
    return False


def _run_git(args: list[str], cwd: Path, env: Mapping[str, str]) -> tuple[int, str]:
    done = subprocess.run(args, cwd=cwd, env=dict(env), capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS, check=False)
    return done.returncode, done.stdout


def git_status_clean(root: Path, runner: GitRunner | None = None) -> bool:
    """Ob der Arbeitsstand in `root` sauber ist (L-53): `git status --porcelain` leer (Änderungen und untracked Dateien zählen,
    ignorierte nicht) und `git ls-files -v` ohne versteckte Änderungen (Zeile mit `S`/`s`: skip-worktree, oder Kleinbuchstabe:
    assume-unchanged; beide verbirgt `status`). Kann git nicht laufen, endet ein Aufruf mit Exit-Code ≠ 0 oder löst `runner` etwas
    aus, ist die Antwort `False` (fail closed). Grenze: ein globaler `core.excludesFile` oder `.git/info/exclude` des Nutzers
    verbirgt untracked Dateien, und das sieht `status` ohne Ausnahme nicht als Änderung.

    Der Kindprozess bekommt eine eigene, minimale Umgebung (`PATH`, `HOME`, `LANG`): kein Key, kein Token, nichts aus `EDGAR_*`."""
    child_env = {name: os.environ[name] for name in ("PATH", "HOME", "LANG") if name in os.environ}
    run = runner or _run_git
    try:
        code, out = run(["git", "status", "--porcelain", "--untracked-files=all"], Path(root), child_env)
        if code != 0 or out.strip():
            return False
        code, listing = run(["git", "ls-files", "-v"], Path(root), child_env)
    except Exception:  # noqa: BLE001 — git fehlt, Zeitüberschreitung, Rechte: alles heißt „nicht prüfbar“
        return False
    if code != 0:
        return False
    return not any(line[:1] == "S" or line[:1].islower() for line in listing.splitlines())


def git_ignores(root: Path, path: Path, runner: GitRunner | None = None) -> bool:
    """Ob git (`check-ignore -q`, im Arbeitsordner `root`) `path` ignoriert. Der Ordner mit Schrägstrich am Ende, damit auch ein
    noch nicht angelegter Ordner als Ordner gilt (Muster `runs/`). Jeder andere Ausgang als Exit 0 (auch ein Fehler) heißt `False`
    (fail closed). Kindprozess mit minimaler Umgebung wie bei `git_status_clean`."""
    child_env = {name: os.environ[name] for name in ("PATH", "HOME", "LANG") if name in os.environ}
    try:
        code, _ = (runner or _run_git)(["git", "check-ignore", "-q", f"{path}/"], Path(root), child_env)
    except Exception:  # noqa: BLE001 — git fehlt oder Zeitüberschreitung: nicht prüfbar
        return False
    return code == 0


def environment_refusal(env: Mapping[str, str], root: Path, git_runner: GitRunner | None = None) -> str | None:
    """Die Schutzprüfungen vor dem Live-Lauf in fester Reihenfolge (TA-1, erst Projektwurzel (`pyproject.toml`), L-02, L-13, L-14, L-17, L-53): unsichere Umgebung, Key in der
    .env der Projektwurzel (oder .env nicht prüfbar), Key in `env` fehlt, Key hat keine gültige Form, Arbeitsstand nicht sauber. Gibt
    den festen Text der ersten Verfehlung zurück, sonst `None`. Der Text nennt Namen, nie Werte."""
    if not (root / "pyproject.toml").is_file():  # N6: sonst wäre die Wurzel (und damit .env und git) nicht das Projekt
        return NOT_A_PROJECT_TEXT
    names = unsafe_env_names(env)
    if names:
        return UNSAFE_ENV_TEXT.format(names=", ".join(names))
    if dotenv_has_key(root / ".env") is not False:  # Key vorhanden oder nicht prüfbar (fail closed)
        return DOTENV_KEY_TEXT
    key = env.get(KEY_ENV)
    if not key:
        return NO_KEY_TEXT
    if not key_form_ok(key):
        return KEY_FORM_TEXT
    if not git_status_clean(root, git_runner):
        return DIRTY_TREE_TEXT
    return None


def redactor_selftest(secrets: Sequence[str], redactor: type[Redactor] = Redactor) -> bool:
    """Selbstprobe vor dem Bau des Clients: Der Redactor mit den Secrets des Laufs schwärzt jedes (ab `MIN_SECRET_LEN`)."""
    redact = redactor(list(secrets))
    return all(redact(s) != s and s not in redact(s) for s in secrets if len(s) >= MIN_SECRET_LEN)


def inside_project(out: Path, root: Path) -> bool:
    """Ob `out` oder ein Vorfahr dieselbe Datei wie `root` ist: ein Vergleich der Schreibweisen übersähe Groß- und
    Kleinschreibung (APFS) und /System/Volumes/Data. Nicht prüfbar zählt als im Repo (fail closed)."""
    for path in (out, *out.parents):
        try:
            if path.samefile(root):
                return True
        except FileNotFoundError:  # noch nicht angelegt: die vorhandenen Vorfahren entscheiden
            continue
        except OSError:
            return True
    return False


def output_dir_refusal(out: Path, root: Path, git_runner: GitRunner | None = None) -> str | None:
    """Ob der Ausgabeordner `out` (schon `Path(os.path.abspath(out))`) abzuweisen ist: kein neuer oder leerer Ordner ohne Link,
    oder unter `root` und von git nicht ignoriert. Gibt den festen Text zurück, sonst `None`."""
    # Jede Komponente zählt: `realpath` löst Links auf (auch in vorhandenen Eltern und bei `..`), `abspath` nicht. Strenger als
    # nötig (ein Link im Elternpfad, etwa /var auf macOS, wird auch abgewiesen; dann den echten Pfad angeben), dafür fail closed.
    if (os.path.realpath(out) != os.path.abspath(out) or out.is_symlink()
            or (out.exists() and (not out.is_dir() or any(out.iterdir())))):  # der Scan darf nie fremde Ordner (Repo, .env) lesen
        return OUT_NOT_EMPTY_TEXT
    if inside_project(out, root) and not git_ignores(root, out, git_runner):  # sonst landet die Ausgabe im Repo
        return OUT_NOT_IGNORED_TEXT
    return None


# --- Gemeinsamer Ablauf von Runner und CLI (TA-1b-2) -----------------------------------------------------------------------


def acquire_live_lock() -> tuple[LiveLock | None, str | None]:
    """Die exklusive Prozesssperre (L-24): `(Sperre, None)` oder `(None, fester Text)`. Der Aufrufer gibt sie mit `__exit__` frei."""
    try:
        return LiveLock().__enter__(), None
    except LiveLockBusy:
        return None, LOCK_BUSY_TEXT
    except LedgerError:
        return None, LOCK_UNAVAILABLE_TEXT


def key_sources_differ(settings: Any, api_key: str) -> bool:
    """Zwei Quellen, zwei Werte: unklar (N2)."""
    settings_key = secret_value(settings.anthropic_api_key)
    return settings_key is not None and settings_key != api_key


def live_config(settings: Any, found: Mapping[str, Any]) -> LoopConfig:
    """Eine Quelle für Vorschau, Loop, Obergrenze, Kosten und Trace-Kopf: Preise nur aus `found` (`load_prices`, TA-3)."""
    return replace(LoopConfig.from_settings(settings),
                   prices={settings.anthropic_model: Price(**{k: found[k] for k in PRICE_FIELDS})})


def typed_confirmation(input_fn: Callable[[str], str], prompt: str, expected: str) -> bool:
    """Freigabe nur bei exakt `expected`; entfernt wird nur das Zeilenende, kein strip. EOF und Strg+C: nein."""
    try:
        return re.sub(r"\r?\n\Z", "", input_fn(prompt)) == expected
    except (EOFError, KeyboardInterrupt):
        return False


def log_abort(exc: BaseException, file_handlers: Sequence[logging.Handler]) -> None:
    """Die Ausnahme geschwärzt nur ins run.log (nie auf stderr). Schlägt ein Handler fehl, bleibt `handleError` stumm
    (`raiseExceptions` für diesen Aufruf aus), und jede Ausnahme des Loggens wird verschluckt."""
    saved = logging.raiseExceptions
    logging.raiseExceptions = False
    try:
        record = logging.LogRecord("scout_research.live", logging.ERROR, __file__, 0, "Lauf abgebrochen: %s",
                                   (type(exc).__name__,), (type(exc), exc, exc.__traceback__))
        for handler in file_handlers:
            handler.handle(record)
    except BaseException:  # noqa: BLE001, S110 — das Protokoll darf den Abbruch nie verdecken
        pass
    finally:
        logging.raiseExceptions = saved
