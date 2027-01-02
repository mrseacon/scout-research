"""L3 — `scout-research ui` (TA-7): lokaler Server über der Demo-Welt und dem Skript-Modell, nur Standardbibliothek.

Nur an 127.0.0.1; jede Anfrage braucht den passenden Host (DNS-Rebinding), jeder POST das Token dieses Serverstarts. Die
Entscheidung über den Vorschlag geht nur über `loop.confirm`/`loop.reject` (A-H1). Kein GET entscheidet etwas. Angezeigt
werden fester Text und gespeicherte Daten des Codes, nie `str(exc)`, ein Traceback oder die Anfrage.
"""

from __future__ import annotations

import hmac
import re
import secrets
import socketserver
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from scout_research.agent.loop import AgentLoop, TurnResult
from scout_research.agent.prompt_loader import load_system_prompt
from scout_research.cli import EXIT_INTERRUPT, EXPORT_FAILED_TEXT, LANGUAGE, UNPROVEN_TEXT, _out, make_budget
from scout_research.demo.script import build_client
from scout_research.demo.world import TARGET_TICKER, build_context
from scout_research.export.deliverable import ExportRefused, export_table
from scout_research.export.sources import ProvenanceError, SourceIndex, build_source_index
from scout_research.tools.session import ConfirmationError, HumanInput, StoredTable
from scout_research.ui import pages

PORT = 8765
MAX_BODY = 10_000
STATIC = {"/static/app.css": "text/css; charset=utf-8", "/static/app.js": "text/javascript; charset=utf-8"}
"""Die einzigen ausgelieferten Dateien; kein Pfad kommt je aus der Anfrage."""
CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-src 'self'; "
       "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
ONEPAGER_CSP = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'"
HTML = "text/html; charset=utf-8"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_OUTDATED = "Dieser Vorschlag ist überholt. Entscheide über den aktuellen Stand."
REASONS = {
    "not_found": "Diese Firma wurde nicht gefunden. Prüfe den Ticker.",
    "ambiguous": "Die Eingabe ist mehrdeutig. Gib den Ticker an.",
    "duplicate_peers": "Diese Firma ist schon in der Gruppe.",
    "target_cannot_be_peer": "Die Zielfirma ist nicht ihr eigener Peer.",
    "empty_peer_set": "Wähle mindestens eine Firma.",
    **dict.fromkeys(("unknown_proposal", "proposal_rejected", "proposal_superseded"), _OUTDATED),
}
OTHER_REASON = "Die Bestätigung wurde nicht angenommen. Es hat sich nichts geändert."
FAILURE_TITLE = "Scout konnte den Schritt nicht abschließen"
FAILURE_TEXT = "Beim Rechnen ist ein Fehler aufgetreten. Es wird kein Ergebnis gezeigt."


class Session:
    """Eine Analyse: Kontext, Loop, eigener temporärer Ordner (Kostenbuch, Export) und die Ergebnisse je Tabelle."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="scout-ui-")
        self.folder = Path(self._tmp.name)
        self.ctx = None
        self.indexes: dict[str, SourceIndex] = {}
        self.exports: dict[str, tuple[str, bytes, bytes]] = {}
        try:
            self.ctx = build_context(LANGUAGE)
            prompt = load_system_prompt(LANGUAGE)
            budget = make_budget(scripted=True, ledger_dir=self.folder)
            self.loop = AgentLoop(self.ctx, build_client(self.ctx), prompt.text, budget=budget)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self.ctx is not None:
            self.ctx.edgar.close()
        self._tmp.cleanup()

    @property
    def table(self) -> StoredTable | None:
        return next(reversed(self.ctx.tables.values()), None)

    def index(self, stored: StoredTable) -> SourceIndex:
        if stored.id not in self.indexes:
            self.indexes[stored.id] = build_source_index(stored)
        return self.indexes[stored.id]

    def export(self, stored: StoredTable) -> tuple[str, bytes, bytes]:
        """(Dateiname Excel, Excel, One-Pager), höchstens einmal je Tabelle."""
        if stored.id not in self.exports:
            xlsx, page = export_table(self.ctx, self.folder / "exports")
            self.exports[stored.id] = (xlsx.name, xlsx.read_bytes(), page.read_bytes())
        return self.exports[stored.id]


class App:
    """Zustand des Servers: höchstens eine Sitzung. `lock` gilt für jeden Zugriff darauf."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.token = secrets.token_urlsafe()
        self.session: Session | None = None
        self.message = ("", "")
        """(Seite, Text): nur dort und nur einmal gezeigt."""
        self.form: tuple[list[str], str] | None = None
        self.failure: list[str] | None = None
        """Gescheiterter Zug: die festen Hinweise des Loops."""

    def close(self) -> None:
        if self.session is not None:
            self.session.close()
            self.session = None

    # --- Stand -----------------------------------------------------------------------------------------------------

    def reached(self) -> tuple[str, ...]:
        if self.failure is not None or self.session is None:
            return ()
        ctx = self.session.ctx
        peers = ("/peers",) if ctx.open_proposal is not None or ctx.peer_sets else ()
        return (*peers, "/analyse", "/export") if ctx.tables else peers

    def current(self) -> str:
        if self.failure is not None:
            return "/fehler"
        reached = self.reached()
        if "/analyse" in reached:
            return "/analyse"
        return "/peers" if self.session is not None and self.session.ctx.open_proposal is not None else "/start"

    def _take_message(self, path: str) -> str:
        page, text = self.message
        if page != path:
            return ""
        self.message = ("", "")
        return text

    def _head(self, current: str) -> pages.Head:
        return pages.Head(current, self.reached(), self.session is not None)

    # --- POST: jede Antwort leitet weiter -------------------------------------------------------------------------

    def _turn(self, call, expected) -> bool:
        """Führt einen Zug aus; `False` und Fehleransicht, wenn er scheitert oder nicht liefert, was er sollte."""
        result: TurnResult | None = None
        try:
            result = call()
            if result.outcome == "done" and expected():
                return True
        except ConfirmationError:
            raise
        except Exception:  # noqa: BLE001 — nie ein Traceback, nie `str(exc)`
            pass
        self.failure = [s.text for s in result.shown if s.kind == "notice"] if result is not None else []
        return False

    def post(self, path: str, form: dict[str, list[str]]) -> str | None:
        """Das Ziel der Weiterleitung; `None`, wenn es den Pfad nicht gibt."""
        if path == "/start":
            return self._start(form.get("ticker", [""])[0].strip().upper())
        if path not in ("/confirm", "/reject"):
            return None
        if self.session is None or self.failure is not None:
            return self.current()
        loop, ctx = self.session.loop, self.session.ctx
        proposal_id = form.get("proposal_id", [""])[0]
        keep, add = form.get("keep", []), form.get("add", [""])[0]
        self.message, self.form = ("", ""), None
        try:
            if path == "/reject":
                if not self._turn(lambda: loop.reject(proposal_id, channel="ui"), lambda: True):
                    return "/fehler"
                self.message = ("/start", "Vorschlag verworfen.")
                return "/start"
            adds = [a for a in re.split(r"[\s,;]+", add) if a]
            before = len(ctx.tables)
            done = self._turn(lambda: loop.confirm(proposal_id, keep, adds, channel="ui"), lambda: len(ctx.tables) > before)
            return "/analyse" if done else "/fehler"
        except ConfirmationError as exc:
            if exc.reason == "already_confirmed":  # doppelt abgesendet: das Ergebnis steht schon
                return "/analyse"
            self.message, self.form = ("/peers", REASONS.get(exc.reason, OTHER_REASON)), (keep, add)
            return "/peers"

    def _start(self, ticker: str) -> str:
        self.form = None
        if ticker != TARGET_TICKER:
            self.message = ("/start", f"In der Demo gibt es nur {TARGET_TICKER}.")
            return "/start"
        self.close()
        self.message, self.failure = ("", ""), None
        try:
            self.session = Session()
        except Exception:  # noqa: BLE001
            self.failure = []
            return "/fehler"
        session = self.session
        done = self._turn(lambda: session.loop.run_turn(HumanInput(f"Mach Comps für {ticker}")),
                          lambda: session.ctx.open_proposal is not None)
        return "/peers" if done else "/fehler"

    # --- GET: ändert nichts ---------------------------------------------------------------------------------------

    def get(self, path: str, query: str) -> tuple[int, str | bytes, dict[str, str]]:
        """(Status, Inhalt bzw. Ziel der Weiterleitung, zusätzliche Kopfzeilen)."""
        if path == "/start":
            return 200, pages.start_page(self._head(path), self.token, self._take_message(path), TARGET_TICKER), {}
        if path == "/fehler" and self.failure is not None:
            return 200, pages.failure_page(self._head(path), FAILURE_TITLE, [FAILURE_TEXT, *self.failure]), {}
        if path not in ("/", "/fehler", "/peers", "/analyse", "/export", "/export/one-pager", "/export/excel"):
            return 404, pages.message_page("Seite nicht gefunden", "Diese Adresse gibt es nicht."), {}
        if path == "/" or "/" + path.split("/")[1] not in self.reached():
            return 303, self.current(), {}
        session = self.session
        ctx = session.ctx
        head = self._head("/" + path.split("/")[1])
        if path == "/peers":
            peer_set = next(reversed(ctx.peer_sets.values()), None) if ctx.open_proposal is None else None
            proposal = ctx.proposals[peer_set.proposal_id] if peer_set else ctx.open_proposal
            return 200, pages.peers_page(head, ctx, proposal, peer_set, self.token, self._take_message(path),
                                         self.form), {}
        stored = session.table
        try:
            if path == "/analyse":
                q = parse_qs(query).get("q", [""])[0]
                return 200, pages.analysis_page(head, stored, session.index(stored), ctx.commentaries.get(stored.id), q), {}
            name, xlsx, page = session.export(stored)
            if path == "/export/excel":
                return 200, xlsx, {"Content-Type": XLSX, "Content-Disposition": f'attachment; filename="{name}"'}
            if path == "/export/one-pager":
                return 200, page, {"Content-Type": HTML, "Content-Security-Policy": ONEPAGER_CSP}
            return 200, pages.export_page(head, len(session.index(stored).entries)), {}
        except ExportRefused as exc:  # eigene, feste Texte
            text = str(exc)
        except ProvenanceError:
            text = UNPROVEN_TEXT
        except Exception:  # noqa: BLE001
            if path == "/analyse":
                raise
            text = EXPORT_FAILED_TEXT
        return 200, pages.failure_page(head, "Hier wird nichts angezeigt", [text]), {}


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "Scout"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _reply(self, status: int, body: str | bytes = b"", headers: dict[str, str] | None = None) -> None:
        data = body.encode("utf-8", "replace") if isinstance(body, str) else body
        sent = {"Content-Type": HTML, "Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store", "Referrer-Policy": "same-origin", "Content-Length": str(len(data)),
                **(headers or {})}
        self.send_response(status)
        for key, value in sent.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status: int) -> None:
        self._reply(status, pages.message_page("Anfrage abgelehnt" if status < 500 else "Interner Fehler",
                                               "Diese Anfrage wird nicht bearbeitet."))

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Auch die Fehler der Standardbibliothek (unbekannte Methode, kaputte Zeile): feste Seite, nichts gespiegelt."""
        self.close_connection = True
        self._error(code)

    def _own_host(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get_all("Host") in ([f"127.0.0.1:{port}"], [f"localhost:{port}"])

    def _body(self) -> tuple[int, bytes]:
        """(Status, Body). Ein zu großer Body wird begrenzt gelesen, sonst verlöre der Client die Antwort (TCP-Reset)."""
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,10}", length):
            return 400, b""
        if int(length) > MAX_BODY:
            self.rfile.read(min(int(length), 10 * MAX_BODY))
            return 413, b""
        return 200, self.rfile.read(int(length))

    def do_GET(self) -> None:  # noqa: N802
        if not self._own_host():
            return self._error(403)
        try:
            url = urlsplit(self.path)
            if url.path in STATIC:
                data = (Path(__file__).parent / url.path.lstrip("/")).read_bytes()
                return self._reply(200, data, {"Content-Type": STATIC[url.path]})
            app = self.server.app
            with app.lock:
                status, body, headers = app.get(url.path, url.query)
            if status == 303:
                return self._reply(303, headers={"Location": body})
            self._reply(status, body, headers)
        except Exception:  # noqa: BLE001
            self._error(500)

    def do_POST(self) -> None:  # noqa: N802
        try:
            status, body = self._body()
            if not self._own_host():
                return self._error(403)
            if status != 200:
                return self._error(status)
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                return self._error(400)
            try:
                form = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=100)
            except ValueError:
                return self._error(400)
            app = self.server.app
            if not hmac.compare_digest(form.get("token", [""])[0].encode(), app.token.encode()):
                return self._error(403)
            with app.lock:
                target = app.post(urlsplit(self.path).path, form)
            if target is None:
                return self._error(404)
            self._reply(303, headers={"Location": target})
        except Exception:  # noqa: BLE001
            self._error(500)


class Server(ThreadingHTTPServer):
    allow_reuse_port = False

    def __init__(self, port: int) -> None:
        super().__init__(("127.0.0.1", port), Handler)
        self.app = App()

    def server_bind(self) -> None:
        """Ohne `getfqdn` der Standardbibliothek: die Rückwärtsauflösung kann den Start lange aufhalten."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address) -> None:
        """Abgebrochene Verbindungen: nie ein Traceback."""


def make_server(port: int = PORT) -> Server:
    try:
        return Server(port)
    except OSError:  # Port belegt: ein freier
        return Server(0)


def run_ui() -> int:
    server = make_server()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    try:
        _out(f"Scout Research, Demo-Modus: {url}\nBeenden mit Strg+C.")
        webbrowser.open(url)
        server.serve_forever()
    except KeyboardInterrupt:
        _out()
        _out("Beendet.")
        return EXIT_INTERRUPT
    finally:
        server.server_close()
        with server.app.lock:
            server.app.close()
    return 0
