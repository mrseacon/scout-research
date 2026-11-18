"""Budgetdeckel je Lauf und je Tag (Plan 12.8, Schritt 9a, TA-12b; Kostenbuch des Live-Laufs: Schritt 9b-1a, TA-2).

Zusätzlich zur Sitzungsgrenze (`LoopConfig.cost_limit_usd`, L1) gelten zwei Grenzen, es gilt die strengste: die Summe
**eines Laufs** (im Prozess, über mehrere Sitzungen geteilt) und die Summe **des UTC-Tages** über alle Läufe, geführt in
einer kleinen JSON-Datei (`SpendLedger`, Format 2). Die Höchstwerte stehen fest im Code (`MAX_RUN_USD`, `MAX_DAY_USD`): Settings
dürfen sie nur senken, und auch der Konstruktor von `SpendBudget` prüft sie (L-20).

Das Kostenbuch liegt an einem festen absoluten Ort (`ledger_dir()`: Home aus der Benutzerdatenbank, nicht `$HOME`, nicht das
Arbeitsverzeichnis, nicht `runs_dir`; Ordner 0700, Buch 0600, kein Link, Besitzer = Nutzer). Ein fehlendes Buch sperrt (fail
closed, L-21, N-2): angelegt wird es nur ausdrücklich (`scripts/init_spend_ledger.py`, Demo und Trockenlauf mit `create=True` in
ihrem eigenen Ordner). Ist das Buch nicht lesbar, nicht gültig oder nicht schreibbar, gilt der Lauf als gesperrt. Mehrere
Prozesse dürfen gleichzeitig buchen: Der ganze Zyklus Lesen-Ändern-Schreiben läuft unter einer exklusiven Dateisperre (`flock`).

Vorprüfung und Vormerkung (O-24, L-22, N-3): Vor jedem Modellaufruf wird die Obergrenze des Aufrufs als **offene Vormerkung** ins
Buch geschrieben (`reserve`; geprüft mit `>=` gegen Lauf- und Tagesgrenze, offene Vormerkungen des Tages zählen voll). Nach dem
Aufruf ersetzt `settle` sie durch den Istwert; bei unbekannter Nutzung (L-23) wird die Obergrenze gebucht, nie null. Eine
Vormerkung ohne Abschluss (Absturz) zählt beim nächsten Lesen voll.

`LiveLock` ist die exklusive Prozesssperre des Live-Modus (L-24): ein `flock` auf `live.lock` im Ordner des Buchs.

Kein Netz, kein `print`; nur Dateizugriff auf das Kostenbuch und die Sperrdatei.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import pwd
import re
import stat
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal, NamedTuple

MAX_RUN_USD = 1.0
"""Fester Höchstwert des Laufdeckels (L-20): Settings dürfen nur senken, nichts hebt ihn."""
MAX_DAY_USD = 3.0
"""Fester Höchstwert des Tagesdeckels (UTC-Tag, L-20)."""

LEDGER_DIR_NAME = ".scout-research"
LEDGER_FILE_NAME = "spend_ledger.json"
LIVE_LOCK_NAME = "live.lock"
LEDGER_VERSION = 2

LOCK_TIMEOUT_S = 5.0
"""Frist, in der die Sperre des Kostenbuchs erreichbar sein muss; danach `LedgerError` (-> `budget_ledger`)."""
_LOCK_POLL_S = 0.01

BudgetReason = Literal["budget_run", "budget_day", "budget_ledger"]
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


class LedgerError(Exception):
    """Das Kostenbuch fehlt, ist nicht lesbar oder nicht gültig (oder nicht schreibbar), oder sein Ordner ist unsicher."""


class LedgerExistsError(LedgerError):
    """Das Buch gibt es schon; `create_book` überschreibt nie."""


class LiveLockBusy(Exception):
    """Die Prozesssperre des Live-Modus ist belegt: ein anderer Live-Lauf läuft (L-24)."""


class Booking(NamedTuple):
    """Eine abgeschlossene Buchung eines Laufs: Istwert (`None` = Nutzung unbekannt), Obergrenze, gebuchter Betrag und der UTC-Tag
    der Vormerkung (in diesen Tag bucht `settle`, auch wenn der Aufruf über Mitternacht läuft)."""

    actual: float | None
    upper: float
    charged: float
    day: str | None = None


class BookState(NamedTuple):
    """Der Stand des Buchs, aus der Datei gelesen: Summe aller Tage plus aller offenen Vormerkungen, die ganze Karte der Tagessummen
    (nur Gebuchtes) und die Tokens der offenen Vormerkungen. Grundlage des Abgleichs vor und nach einem Lauf (L-28)."""

    total: float
    days: dict[str, float]
    open_tokens: frozenset[str]


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def ledger_dir() -> Path:
    """Der feste absolute Ort des Kostenbuchs: `<Home>/.scout-research`, Home aus der Benutzerdatenbank zur echten Benutzer-ID
    (nicht `$HOME`, nicht `Path.home()`, nicht das Arbeitsverzeichnis, nicht `runs_dir`; N-2). Tests leiten diese Funktion um."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    if not home.is_absolute():
        raise LedgerError("Home-Verzeichnis ist kein absoluter Pfad")
    return home / LEDGER_DIR_NAME


def check_ledger_dir(path: Path) -> None:
    """Der Ordner muss vorhanden sein, kein Link, ein Ordner, im Besitz des Nutzers und genau 0700; sonst `LedgerError`."""
    try:
        info = os.lstat(path)
    except OSError:
        raise LedgerError("Ordner des Kostenbuchs fehlt oder ist nicht lesbar") from None
    if stat.S_ISLNK(info.st_mode):
        raise LedgerError("Ordner des Kostenbuchs ist ein Link")
    if not stat.S_ISDIR(info.st_mode):
        raise LedgerError("Ordner des Kostenbuchs ist kein Ordner")
    if info.st_uid != os.getuid():
        raise LedgerError("Ordner des Kostenbuchs gehört nicht dem Nutzer")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise LedgerError("Ordner des Kostenbuchs hat nicht die Rechte 0700")


def create_ledger_dir(path: Path) -> None:
    """Legt den Ordner mit 0700 an, falls er fehlt (der übergeordnete Ordner muss vorhanden sein), und prüft ihn wie
    `check_ledger_dir`; ein vorhandener unsicherer Ordner wird nie umgebaut."""
    try:
        os.mkdir(path, 0o700)
        os.chmod(path, 0o700)  # unabhängig von der umask
    except FileExistsError:
        pass
    except OSError:
        raise LedgerError("Ordner des Kostenbuchs nicht anlegbar") from None
    check_ledger_dir(path)


def _empty_book() -> dict[str, Any]:
    return {"version": LEDGER_VERSION, "days": {}, "open": {}}


def create_book(path: Path) -> Path:
    """Legt ein leeres Buch (Format 2) mit `O_EXCL` und 0600 an; ein vorhandenes (auch ein Link) wird nie überschrieben."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise LedgerExistsError("Kostenbuch existiert bereits") from None
    except OSError:
        raise LedgerError("Kostenbuch nicht anlegbar") from None
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(json.dumps(_empty_book(), sort_keys=True))
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        raise LedgerError("Kostenbuch nicht schreibbar") from None
    finally:
        if fd >= 0:
            os.close(fd)
    return Path(path)


def _is_amount(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _is_day(value: Any) -> bool:
    if not isinstance(value, str) or _DAY.fullmatch(value) is None:
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


class SpendLedger:
    """Das Buch (Format 2): `{"version": 2, "days": {"YYYY-MM-DD": summe}, "open": {"<id>": {"day": ..., "upper": x}}}` (UTC-Datum).

    `create=False` (Standard): fehlt die Datei, ist das ein `LedgerError`; nur `create=True` (Demo, Trockenlauf im eigenen Ordner)
    beginnt mit einem leeren Buch. `secure_dir=True` prüft bei **jedem** Zugriff den Ordner (`check_ledger_dir`) und die Datei
    (kein Link, Besitzer, 0600)."""

    def __init__(self, path: Path, clock_utc_date: Callable[[], date] = _utc_today,
                 lock_timeout_s: float = LOCK_TIMEOUT_S, *, create: bool = False, secure_dir: bool = False) -> None:
        self.path = Path(path)
        self._today = clock_utc_date
        self._lock_timeout_s = lock_timeout_s
        self._create = create
        self._secure = secure_dir

    def _acquire(self, fd: int) -> None:
        """Exklusive Sperre ohne Blockieren, wiederholt bis zur Frist; danach `LedgerError`."""
        deadline = time.monotonic() + self._lock_timeout_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LedgerError("Kostenbuch gesperrt (Frist überschritten)") from None
                time.sleep(_LOCK_POLL_S)

    def _check_secure(self) -> None:
        check_ledger_dir(self.path.parent)
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            return  # fehlt das Buch, entscheidet `_read`
        except OSError:
            raise LedgerError("Kostenbuch nicht lesbar") from None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise LedgerError("Kostenbuch ist kein privates reguläres File (0600, Besitzer)")

    def _read(self) -> dict[str, Any]:
        if self._secure:
            self._check_secure()
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if self._create:
                return _empty_book()
            raise LedgerError("Kostenbuch fehlt") from None
        except (OSError, UnicodeError) as exc:
            raise LedgerError(f"Kostenbuch nicht lesbar ({type(exc).__name__})") from None
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError, OverflowError):  # tief verschachtelt bzw. riesige Zahl: wie kaputtes JSON
            raise LedgerError("Kostenbuch ist kein gültiges JSON") from None
        try:
            return self._validated(data)
        except (RecursionError, OverflowError):  # z. B. ganze Zahl jenseits von float
            raise LedgerError("Kostenbuch enthält einen ungültigen Eintrag") from None

    @staticmethod
    def _validated(data: Any) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise LedgerError("Kostenbuch ist kein JSON-Objekt")
        if set(data) != {"version", "days", "open"} or type(data["version"]) is not int or data["version"] != LEDGER_VERSION:
            raise LedgerError("Kostenbuch hat nicht das Format 2")
        days, opened = data["days"], data["open"]
        if not isinstance(days, dict) or not isinstance(opened, dict):
            raise LedgerError("Kostenbuch hat nicht das Format 2")
        out: dict[str, Any] = {"version": LEDGER_VERSION, "days": {}, "open": {}}
        for key, value in days.items():
            if not _is_day(key) or not _is_amount(value):
                raise LedgerError("Kostenbuch enthält einen ungültigen Eintrag")
            out["days"][key] = float(value)
        for token, entry in opened.items():
            if (not isinstance(token, str) or not token or not isinstance(entry, dict) or set(entry) != {"day", "upper"}
                    or not _is_day(entry["day"]) or not _is_amount(entry["upper"])):
                raise LedgerError("Kostenbuch enthält eine ungültige Vormerkung")
            out["open"][token] = {"day": entry["day"], "upper": float(entry["upper"])}
        return out

    def _key(self) -> str:
        return self._today().isoformat()

    @staticmethod
    def _total(data: dict[str, Any], day: str) -> float:
        """Gebuchtes des Tages plus alle offenen Vormerkungen dieses Tages (eine offene Vormerkung zählt voll)."""
        return data["days"].get(day, 0.0) + sum(e["upper"] for e in data["open"].values() if e["day"] == day)

    def day_total(self) -> float:
        """Summe des heutigen UTC-Tages einschließlich offener Vormerkungen von heute."""
        return self._total(self._read(), self._key())

    def book_state(self) -> BookState:
        """Liest das Buch und gibt seinen Stand zurück (`BookState`)."""
        data = self._read()
        total = sum(data["days"].values()) + sum(e["upper"] for e in data["open"].values())
        return BookState(total, dict(data["days"]), frozenset(data["open"]))

    def open_count(self) -> int:
        """Zahl der offenen Vormerkungen im Buch (alle Tage)."""
        return len(self._read()["open"])

    def _update(self, operation: Callable[[dict[str, Any]], tuple[Any, bool]]) -> Any:
        """Der ganze Zyklus Lesen-Ändern-Schreiben unter einer exklusiven `flock`-Sperre (mit Frist, `LOCK_TIMEOUT_S`) auf einer
        eigenen Sperrdatei neben dem Buch; `operation` ändert die Daten und gibt `(Ergebnis, geändert)` zurück. Geschrieben wird
        in eine eindeutige temp-Datei (0600) im selben Ordner, `fsync`, dann `os.replace` (bei Fehler wird sie entfernt)."""
        tmp_name: str | None = None
        try:
            if self._create:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            elif not self.path.exists():
                raise LedgerError("Kostenbuch fehlt")  # vor der Sperre: ein fehlendes Buch legt nichts an
            if self._secure:
                self._check_secure()
            lock_path = self.path.with_name(self.path.name + ".lock")
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:  # die Sperre fällt mit dem Schließen von `fd`
                self._acquire(fd)
                data = self._read()
                result, changed = operation(data)
                if changed:
                    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, delete=False,
                                                     prefix=self.path.name + ".", suffix=".tmp") as tmp:
                        tmp_name = tmp.name
                        tmp.write(json.dumps(data, sort_keys=True))
                        tmp.flush()
                        os.fsync(tmp.fileno())
                    os.replace(tmp_name, self.path)
                    tmp_name = None
                return result
            finally:
                os.close(fd)
        except OSError as exc:
            raise LedgerError(f"Kostenbuch nicht schreibbar ({type(exc).__name__})") from None
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def add(self, cost_usd: float) -> None:
        """Addiert für heute und schreibt sofort (ohne Vormerkung)."""
        def operation(data: dict[str, Any]) -> tuple[None, bool]:
            key = self._key()
            data["days"][key] = data["days"].get(key, 0.0) + cost_usd
            return None, True

        self._update(operation)

    def reserve(self, upper_usd: float, day_limit_usd: float) -> tuple[Literal["budget_day"] | None, str | None, str]:
        """Vormerkung unter der Sperre: Erreicht die Tagessumme (gebucht plus offene Vormerkungen von heute) plus `upper_usd` die
        Tagesgrenze (`>=`), wird nichts geschrieben und `("budget_day", None)` gegeben; sonst steht danach eine offene Vormerkung im
        Buch (`fsync`, atomar) und das Ergebnis ist `(None, token, Tag)`; der Tag ist der UTC-Tag der Vormerkung."""
        def operation(data: dict[str, Any]) -> tuple[tuple[Literal["budget_day"] | None, str | None, str], bool]:
            day = self._key()
            if self._total(data, day) + upper_usd >= day_limit_usd:
                return ("budget_day", None, day), False
            token = uuid.uuid4().hex
            data["open"][token] = {"day": day, "upper": upper_usd}
            return (None, token, day), True

        return self._update(operation)

    def settle(self, token: str, amount_usd: float) -> None:
        """Entfernt die Vormerkung und bucht `amount_usd` in den Tag der Vormerkung. Fehlt die Vormerkung, ist das Buch nicht, wie
        es sein soll: `LedgerError`."""
        def operation(data: dict[str, Any]) -> tuple[None, bool]:
            entry = data["open"].pop(token, None)
            if entry is None:
                raise LedgerError("Vormerkung fehlt im Kostenbuch")
            data["days"][entry["day"]] = data["days"].get(entry["day"], 0.0) + amount_usd
            return None, True

        self._update(operation)


class SpendBudget:
    """Lauf- und Tagesgrenze. Ein Objekt gehört zu **einem Lauf** und wird von allen Sitzungen dieses Laufs geteilt."""

    def __init__(self, run_limit_usd: float, day_limit_usd: float, ledger: SpendLedger) -> None:
        for name, value, cap in (("Laufdeckel", run_limit_usd, MAX_RUN_USD), ("Tagesdeckel", day_limit_usd, MAX_DAY_USD)):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 < value <= cap
            if not ok:  # kein Weg am Validator der Settings vorbei: auch hier gilt der feste Höchstwert (L-20)
                raise ValueError(f"{name} muss größer als 0 und höchstens {cap} sein")
        self.run_limit_usd = run_limit_usd
        self.day_limit_usd = day_limit_usd
        self.ledger = ledger
        self.run_spent = 0.0
        self.bookings: list[Booking] = []
        """Die abgeschlossenen Buchungen dieses Laufs in der Reihenfolge der Aufrufe (für den Abgleich mit dem Trace, L-28)."""
        self.tokens: list[str] = []
        """Alle Vormerkungs-Tokens dieses Laufs (auch abgeschlossene): Nach dem Lauf darf keines mehr im Buch offen sein."""
        self._open_days: dict[str, str] = {}  # Token -> UTC-Tag der Vormerkung
        self._open: dict[str, float] = {}  # offene Vormerkungen dieses Laufs: Token -> Obergrenze
        self._ledger_failed = False

    @classmethod
    def from_settings(cls, settings, directory: Path | None = None) -> SpendBudget:
        """Der Deckel des Live-Laufs: Grenzen aus den Settings (nur gesenkt), Buch am festen Ort (`ledger_dir()`, N-2) oder in
        `directory` (nur Tests), nie unter `runs_dir`; das Buch muss vorhanden sein (`create=False`)."""
        base = Path(directory) if directory is not None else ledger_dir()
        return cls(settings.budget_run_usd, settings.budget_day_usd,
                   SpendLedger(base / LEDGER_FILE_NAME, secure_dir=True))

    def charge(self, cost_usd: float) -> None:
        """Bucht in den Lauf und ins Kostenbuch, ohne Vormerkung. Scheitert das Buch, ist der Lauf danach gesperrt (`budget_ledger`)."""
        if cost_usd <= 0:
            return
        self.run_spent += cost_usd
        try:
            self.ledger.add(cost_usd)
        except LedgerError:
            self._ledger_failed = True
        except BaseException:  # z. B. Strg+C: Buchung ungewiss, der Lauf ist danach gesperrt (fail closed)
            self._ledger_failed = True
            raise

    def reserve(self, upper_usd: float) -> tuple[BudgetReason | None, str | None]:
        """Vormerkung vor einem Modellaufruf (L-22, O-24): prüft mit `>=` die Laufgrenze (Gebuchtes plus offene Vormerkungen dieses
        Laufs plus `upper_usd`) und unter der Dateisperre die Tagesgrenze, und schreibt bei Erfolg eine offene Vormerkung ins Buch.
        Ergebnis `(None, token)` oder `(Grund, None)`; ohne Vormerkung findet der Aufruf nicht statt. Scheitert das Buch, ist der
        Lauf gesperrt (`budget_ledger`, fail closed, auch bei `BaseException`)."""
        if self.run_spent + sum(self._open.values()) + upper_usd >= self.run_limit_usd:
            return "budget_run", None
        if self._ledger_failed:
            return "budget_ledger", None
        try:
            reason, token, day = self.ledger.reserve(upper_usd, self.day_limit_usd)
        except LedgerError:
            self._ledger_failed = True
            return "budget_ledger", None
        except BaseException:
            self._ledger_failed = True
            raise
        if reason is not None or token is None:
            return reason, None
        self._open[token] = upper_usd
        self._open_days[token] = day
        self.tokens.append(token)
        return None, token

    def settle(self, token: str, actual_usd: float | None) -> float:
        """Schließt die Vormerkung: bucht den Istwert in den Tag der Vormerkung und in den Lauf. `None` (Nutzung unbekannt, L-23)
        bucht die Obergrenze, nie null. Gibt den gebuchten Betrag zurück. Der Lauf zählt den Betrag auch, wenn das Buch scheitert
        (dann gesperrt, die Vormerkung bleibt im Buch offen und zählt dort voll)."""
        previous_failed = self._ledger_failed
        self._ledger_failed = True  # zuerst sperren: bis die Buchung im Buch bestätigt ist, gilt der Lauf als gesperrt (Strg+C, N-2)
        upper = self._open[token]
        charged = upper if actual_usd is None else actual_usd
        # Reihenfolge gegen Strg+C: erst zählen, dann die Vormerkung aus dem Lauf nehmen. Dazwischen zählt der Aufruf doppelt
        # (zu streng), nie gar nicht: ein bezahlter Aufruf fällt an keiner Stelle aus dem Laufzähler.
        self.run_spent += charged
        self.bookings.append(Booking(actual_usd, upper, charged, self._open_days[token]))
        del self._open[token]
        try:
            self.ledger.settle(token, charged)
        except LedgerError:
            return charged  # bleibt gesperrt; die Vormerkung bleibt im Buch offen und zählt dort voll
        self._ledger_failed = previous_failed  # Buchung bestätigt: wieder wie zuvor (bei jeder BaseException bleibt es gesperrt)
        return charged

    @property
    def open_reservations(self) -> int:
        """Zahl der offenen Vormerkungen **dieses Laufs** (nach einem geordneten Lauf null)."""
        return len(self._open)

    def book_state(self) -> BookState | None:
        """Stand des Buchs aus der Datei oder `None`, wenn es nicht lesbar ist (für den Abgleich vor und nach einem Lauf)."""
        try:
            return self.ledger.book_state()
        except LedgerError:
            return None

    def open_in_book(self) -> int | None:
        """Zahl der offenen Vormerkungen im Buch (alle Läufe) oder `None`, wenn es nicht lesbar ist."""
        try:
            return self.ledger.open_count()
        except LedgerError:
            return None

    def day_total(self) -> float | None:
        """Tagessumme (mit offenen Vormerkungen von heute) oder `None`, wenn das Kostenbuch nicht lesbar ist."""
        try:
            return self.ledger.day_total()
        except LedgerError:
            return None

    def exhausted(self, next_call_usd: float = 0.0) -> BudgetReason | None:
        """Grenzwert gilt mit `>=`. Nach einem Aufruf (Standard 0) zählt nur Gebuchtes plus offene Vormerkungen; `next_call_usd` ist
        die Obergrenze eines weiteren Aufrufs (der Loop nutzt dafür `reserve`)."""
        if self.run_spent + sum(self._open.values()) + next_call_usd >= self.run_limit_usd:
            return "budget_run"
        if self._ledger_failed:
            return "budget_ledger"
        total = self.day_total()
        if total is None:
            return "budget_ledger"
        if total + next_call_usd >= self.day_limit_usd:
            return "budget_day"
        return None


class LiveLock:
    """Exklusive Prozesssperre des Live-Modus (L-24): `flock(LOCK_EX | LOCK_NB)` auf `live.lock` im Ordner des Buchs, als
    Kontextmanager für den ganzen Satz. Ein belegter Ordner gibt sofort `LiveLockBusy` (kein Warten); ein fehlender oder
    unsicherer Ordner `LedgerError`. Der Kernel gibt die Sperre mit dem Prozess frei."""

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = directory
        self._fd: int | None = None

    def __enter__(self) -> LiveLock:
        directory = Path(self._directory) if self._directory is not None else ledger_dir()
        check_ledger_dir(directory)
        try:
            fd = os.open(directory / LIVE_LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise LedgerError("Sperrdatei des Live-Modus nicht zugänglich") from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise LiveLockBusy("Live-Sperre belegt") from None
        except OSError:
            os.close(fd)
            raise LedgerError("Sperre des Live-Modus nicht erreichbar") from None
        self._fd = fd
        return self

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            os.close(self._fd)  # gibt die Sperre frei
            self._fd = None
