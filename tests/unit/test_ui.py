"""TA-7: `scout-research ui` gegen den echten Server auf Port 0, nur Loopback, Demo-Welt und Skript-Modell."""

from __future__ import annotations

import html
import http.client
import re
import socket
import threading
import webbrowser
from urllib.parse import urlencode

import pytest

from scout_research import cli
from scout_research.agent.loop import Shown, TurnResult
from scout_research.demo import world
from scout_research.export.deliverable import ExportRefused
from scout_research.export.excel import LABELS, derivation
from scout_research.export.onepager import source_value
from scout_research.export.sources import ProvenanceError
from scout_research.tools.resolve import Resolution
from scout_research.tools.session import ConfirmationError
from scout_research.ui import server as ui

ORBIT, PULSAR, QUANTA = (c.cik for c in world.COMPANIES[1:])
PEERS = [ORBIT, PULSAR, QUANTA]
APP_CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-src 'self'; "
           "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
PAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'"
LINK = re.compile(r'<a class="n[^"]*" href="/analyse\?q=([QH0-9,]+)"[^>]*>(.*?)</a>')
ROW = re.compile(r'<a class="r" href="/analyse\?q=([QH0-9,]+)"[^>]*>.*?<span class="rv">(.*?)</span></a>')
EVIL = '<script>alert("x")</script>\'"'


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch) -> None:
    connect = socket.socket.connect

    def local(self, address):
        assert address[0] == "127.0.0.1", "Netzwerkversuch nach außen"
        return connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", local)


class Web:
    def __init__(self) -> None:
        self.server = ui.make_server(0)
        self.app = self.server.app
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, dict(response.getheaders()), data

    def get(self, path) -> str:
        status, _, data = self.request("GET", path)
        assert status == 200, (path, status)
        return data.decode()

    def post(self, path, fields=(), token=True):
        pairs = [("token", self.app.token if token is True else token)] if token else []
        status, headers, _ = self.request("POST", path, urlencode([*pairs, *fields]),
                                          {"Content-Type": "application/x-www-form-urlencoded"})
        return status, headers.get("Location")

    def start(self) -> str:
        assert self.post("/start", [("ticker", " zznv ")]) == (303, "/peers")
        return self.app.session.ctx.open_proposal.id

    def confirm(self, keep=PEERS, add="", proposal_id=None):
        fields = [("proposal_id", proposal_id or self.start()), *[("keep", c) for c in keep], ("add", add)]
        return self.post("/confirm", fields)

    @property
    def ctx(self):
        return self.app.session.ctx


@pytest.fixture
def web():
    web = Web()
    yield web
    web.server.shutdown()
    web.server.server_close()
    web.app.close()


def _panel(page: str) -> str:
    return page.split('<aside id="panel"', 1)[1].split("</aside>", 1)[0]


def _value(page: str) -> str:
    return re.search(r'<p class="value">(.*?)</p>', _panel(page))[1]


def _stats_n(page: str) -> list[str]:
    return re.findall(r"<td>(\d+)</td>", re.search(r'<tr class="count">(.*?)</tr>', page)[1])


def test_the_whole_flow(web) -> None:
    status, headers, _ = web.request("GET", "/")
    assert (status, headers["Location"]) == (303, "/start")
    start = web.get("/start")
    assert "Welche Firma willst du bewerten?" in start and 'value="ZZNV"' in start
    proposal_id = web.start()
    peers = web.get("/peers")
    assert "Mit wem vergleichen wir Nova Demo Corp" in peers and "3 Peers bestätigen" in peers
    assert "Begründung des Modells, nicht belegt" in peers and "So wurde gesucht" in peers and "6.000" in peers
    assert "Demo: Firmen und Zahlen sind erfunden" in peers and "Hier ist mein Vorschlag" not in peers
    assert web.confirm(proposal_id=proposal_id) == (303, "/analyse")
    assert web.ctx.gate_log[-1]["channel"] == "ui"
    locked = web.get("/peers")
    assert "bestätigt" in locked and "<input" not in locked and "<button" not in locked
    page = web.get("/analyse")
    assert "Peer-Gruppe von dir bestätigt" in page and "Neue Analyse" in page
    assert re.search(r'aria-current="true"[^>]*>42,3x<', page) and _value(page) == "42,3x"  # Standard: EV/EBITDA des Ziels
    assert "Enterprise Value / EBITDA*" in _panel(page) and "Text vom Modell" in page
    assert _stats_n(page) == ["3"] * 4
    export = web.get("/export")
    entries = len(next(iter(web.app.session.indexes.values())).entries)
    assert f"{entries} Einträgen" in export and "<iframe" in export and "sandbox" in export
    status, headers, data = web.request("GET", "/export/one-pager")
    assert status == 200 and data.startswith(b"<!DOCTYPE html>") and headers["Content-Security-Policy"] == PAGE_CSP
    status, headers, data = web.request("GET", "/export/excel")
    assert status == 200 and data[:2] == b"PK"
    assert re.fullmatch(r'attachment; filename="comps_ZZNV_[0-9-]+\.xlsx"', headers["Content-Disposition"])
    assert web.request("GET", "/export/excel")[2] == data  # höchstens ein Export je Tabelle


def test_deselect_then_add_by_ticker(web) -> None:
    assert web.confirm(keep=[ORBIT, PULSAR]) == (303, "/analyse")
    assert _stats_n(web.get("/analyse")) == ["2"] * 4
    assert web.confirm(keep=[ORBIT, PULSAR], add="zzqn") == (303, "/analyse")
    assert _stats_n(web.get("/analyse")) == ["3"] * 4


def _walk(web, path: str, shown: str, seen: set[str]) -> None:
    page = web.get(f"/analyse?q={path}")
    assert _value(page) in (shown, f"{shown} Mio. USD"), path
    if path in seen:
        return
    seen.add(path)
    rows = ROW.findall(_panel(page))
    if not rows:
        assert "Accession" in page or "Kursanbieter (Demo, erfunden)" in page or path.split(",")[-1].startswith("H"), path
    for deeper, value in rows:
        assert deeper.startswith(path + ",")
        _walk(web, deeper, value, seen)


@pytest.mark.parametrize("no_price", [(), ("ZZQN",)])
def test_every_number_leads_to_its_source(web, monkeypatch, no_price) -> None:
    original = world.DemoMarket.get_price
    monkeypatch.setattr(world.DemoMarket, "get_price",
                        lambda self, t: None if t in no_price else original(self, t))
    web.confirm()
    page = web.get("/analyse")
    links = LINK.findall(page)
    one_pager = web.request("GET", "/export/one-pager")[2].decode()
    multiples = one_pager.split('<table class="multiples">', 1)[1].split("</table>", 1)[0]
    on_paper = re.findall(r'<td>([^<]+)<sup><a href="#([qh]\d+)">', multiples)
    assert len(on_paper) == 32
    for value, anchor in on_paper:
        assert (anchor.upper(), value) in links
    seen: set[str] = set()
    for path, shown in links:
        _walk(web, path, shown, seen)
    assert any(p.count(",") >= 3 for p in seen)
    if no_price:
        assert _stats_n(page) == ["2"] * 4
        gap = next(p for p, v in links if v == "n. v.")
        assert re.search(r'<p class="rule">[^<]*Kurs', _panel(web.get(f"/analyse?q={gap}")))


def test_path_and_back_link(web) -> None:
    web.confirm()
    default = web.get("/analyse")
    first_derived = next(p for p, _ in LINK.findall(default) if ROW.search(_panel(web.get(f"/analyse?q={p}"))))
    deeper = ROW.search(_panel(web.get(f"/analyse?q={first_derived}")))[1]
    assert deeper.startswith(f"{first_derived},")
    assert f'href="/analyse?q={first_derived}">Zurück zu ' in web.get(f"/analyse?q={deeper}")
    for bad in ("Q9999", "x", ",".join(["Q1"] * 9), "<script>"):
        assert _value(web.get("/analyse?" + urlencode({"q": bad}))) == "42,3x"


def test_get_changes_nothing_and_posts_need_the_token(web) -> None:
    proposal_id = web.start()
    for path in ("/confirm", "/reject", "/start", f"/confirm?proposal_id={proposal_id}&keep={ORBIT}", "/", "/peers"):
        web.request("GET", path)
    assert web.ctx.peer_sets == {} and web.ctx.open_proposal.id == proposal_id
    session = web.app.session
    for token in (None, "falsch", "ümlaut"):
        for path in ("/start", "/confirm", "/reject"):
            fields = [("ticker", "ZZNV"), ("proposal_id", proposal_id), ("keep", ORBIT)]
            assert web.post(path, fields, token=token)[0] == 403
    assert web.app.session is session and web.ctx.peer_sets == {} and [e["event"] for e in web.ctx.gate_log] == ["proposed"]


def test_analysis_and_export_before_the_confirmation_redirect(web, monkeypatch) -> None:
    def never(*args, **kwargs):
        raise AssertionError("gerechnet")

    monkeypatch.setattr(ui, "build_source_index", never)
    monkeypatch.setattr(ui, "export_table", never)
    paths = ("/analyse", "/export", "/export/one-pager", "/export/excel")
    for current, prepare in (("/start", lambda: None), ("/peers", web.start)):
        prepare()
        for path in paths:
            status, headers, _ = web.request("GET", path)
            assert (status, headers["Location"]) == (303, current), path
    assert '<a href="/analyse"' not in web.get("/peers")


def test_other_ticker_and_reject(web) -> None:
    proposal_id = web.start()
    session = web.app.session
    assert web.post("/start", [("ticker", EVIL)]) == (303, "/start")
    page = web.get("/start")
    assert "In der Demo gibt es nur ZZNV." in page and "<script>alert" not in page and web.app.session is session
    assert web.post("/reject", [("proposal_id", proposal_id)]) == (303, "/start")
    assert "Vorschlag verworfen." in web.get("/start") and web.ctx.gate_log[-1]["channel"] == "ui"
    assert web.ctx.peer_sets == {}


def test_a_new_start_replaces_the_session(web) -> None:
    old_id = web.start()
    old = web.app.session
    web.start()
    assert web.app.session is not old and not old.folder.exists()
    assert web.confirm(proposal_id=old_id) == (303, "/peers")
    assert "überholt" in web.get("/peers") and web.ctx.peer_sets == {}


@pytest.mark.parametrize("keep,add,text", [
    ([ORBIT], "ZZXX", "nicht gefunden"),
    ([ORBIT], "ZZOR", "schon in der Gruppe"),
    ([ORBIT, ORBIT], "", "schon in der Gruppe"),
    ([ORBIT], "ZZNV", "nicht ihr eigener Peer"),
    ([], "", "mindestens eine Firma"),
    (["0000000001"], "", "nicht angenommen"),
])
def test_confirmation_errors_keep_the_input(web, keep, add, text) -> None:
    assert web.confirm(keep=keep, add=add) == (303, "/peers")
    page = web.get("/peers")
    assert text in page and f'value="{add}"' in page and web.ctx.peer_sets == {}
    assert page.count(" checked") == len({c for c in keep if c in PEERS})


def test_ambiguous_and_unmapped_reasons(web, monkeypatch) -> None:
    proposal_id = web.start()
    monkeypatch.setattr(web.ctx, "resolve_query", lambda q: Resolution(status="ambiguous"))
    assert web.confirm(add="Demo", proposal_id=proposal_id) == (303, "/peers")
    assert "mehrdeutig" in web.get("/peers")
    for reason, text in (("no_valid_ticker", "nicht angenommen"), ("proposal_superseded", "überholt")):
        def refuse(*args, reason=reason, **kwargs):
            raise ConfirmationError(reason)

        monkeypatch.setattr(web.app.session.loop, "confirm", refuse)
        assert web.confirm(proposal_id=proposal_id) == (303, "/peers")
        assert text in web.get("/peers")


def test_hostile_texts_are_only_shown_escaped(web) -> None:
    proposal_id = web.start()
    proposal = web.ctx.open_proposal
    proposal.peers[0].update(name=EVIL, rationale=EVIL)
    proposal.exclusions.append({"ticker": "ZZ", "name": EVIL, "reason": EVIL})
    candidate_set = web.ctx.candidate_sets[proposal.candidate_set_id]
    candidate_set.target["name"] = EVIL
    candidate_set.warnings.append({"id": "P9", "text": EVIL})
    peers = web.get("/peers")
    assert peers.count(html.escape(EVIL)) >= 5
    web.confirm(proposal_id=proposal_id)
    stored = next(iter(web.ctx.tables.values()))
    stored.compact["target"]["name"] = EVIL
    stored.warnings.append({"id": "W9", "full": {"severity": "warning", "company": EVIL, "message": EVIL}})
    web.ctx.commentaries[stored.id].rendered += "\n" + EVIL
    analysis = web.get("/analyse")
    assert analysis.count(html.escape(EVIL)) >= 4
    for page in (peers, analysis):
        assert "<script>alert" not in page


def test_pages_have_no_inline_style_or_script(web) -> None:
    pages = [web.get("/start")]
    web.start()
    pages.append(web.get("/peers"))
    web.confirm()
    pages += [web.get(p) for p in ("/analyse", "/export", "/peers")]
    for page in pages:
        assert "style=" not in page and "<style" not in page and 'lang="de"' in page
        assert re.findall(r"<script[^>]*>.*?</script>", page, re.S) == ['<script src="/static/app.js" defer></script>']
    assert 'aria-live="polite"' in pages[2]


def _boom(*args, **kwargs):
    raise RuntimeError("GEHEIM")


@pytest.mark.parametrize("step", ["start", "confirm", "outcome"])
def test_a_failed_turn_shows_fixed_text(web, monkeypatch, step) -> None:
    if step == "start":
        monkeypatch.setattr(ui, "build_client", _boom)
        assert web.post("/start", [("ticker", "ZZNV")]) == (303, "/fehler")
    else:
        proposal_id = web.start()
        if step == "confirm":
            monkeypatch.setattr(web.app.session.loop, "_run", _boom)
        else:
            monkeypatch.setattr(web.app.session.loop.client, "create", _boom)
        assert web.confirm(proposal_id=proposal_id) == (303, "/fehler")
    page = web.get("/fehler")
    assert "Neu beginnen" in page and "GEHEIM" not in page and "Traceback" not in page
    if step == "outcome":
        assert '<p class="notice">' in page  # fester Hinweis des Loops
    assert web.request("GET", "/analyse")[1]["Location"] == "/fehler"


def test_unproven_numbers_and_refused_export(web, monkeypatch) -> None:
    web.confirm()

    def unproven(stored):
        raise ProvenanceError("GEHEIM")

    with monkeypatch.context() as patch:
        patch.setattr(ui, "build_source_index", unproven)
        page = web.get("/analyse")
        assert cli.UNPROVEN_TEXT in page and "GEHEIM" not in page and 'class="comps"' not in page
    for error, text in ((ExportRefused("Nicht exportiert: fester Grund."), "Nicht exportiert: fester Grund."),
                        (ProvenanceError("GEHEIM"), cli.UNPROVEN_TEXT), (OSError("GEHEIM"), cli.EXPORT_FAILED_TEXT)):
        def refuse(ctx, folder, error=error):
            raise error

        monkeypatch.setattr(ui, "export_table", refuse)
        for path in ("/export", "/export/excel", "/export/one-pager"):
            page = web.get(path)
            assert text in page and "GEHEIM" not in page, path


def _assert_headers(headers) -> None:
    assert headers["Content-Security-Policy"] == APP_CSP and headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Cache-Control"] == "no-store" and headers["Referrer-Policy"] == "same-origin"


def test_headers_hosts_and_bad_requests(web) -> None:
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    good = urlencode({"token": web.app.token, "ticker": "ZZNV"})
    cases = [
        (200, "GET", "/start", None, None),
        (200, "GET", "/static/app.css", None, None),
        (200, "GET", "/static/app.js", None, None),
        (200, "GET", "/start", None, {"Host": f"localhost:{web.port}"}),
        (303, "GET", "/", None, None),
        (403, "GET", "/start", None, {"Host": f"evil.example:{web.port}"}),
        (403, "GET", "/start", None, {"Host": "127.0.0.1"}),
        (403, "POST", "/start", good, {**form, "Host": "evil.example"}),
        (404, "GET", "/nirgends<b>", None, None),
        (404, "GET", "/static/../server.py", None, None),
        (404, "GET", "/static/server.py", None, None),
        (404, "POST", "/nirgends", good, form),
        (413, "POST", "/start", good + "&x=" + "a" * 10_000, form),
        (400, "POST", "/start", good, {"Content-Type": "text/plain"}),
        (400, "POST", "/start", None, {**form, "Content-Length": "kaputt"}),
        (400, "POST", "/start", None, {**form, "Content-Length": "-1"}),
        (501, "PUT", "/start", None, None),
    ]
    for expected, method, path, body, headers in cases:
        status, got, data = web.request(method, path, body, headers)
        assert status == expected, (method, path, status)
        _assert_headers(got)
        assert b"Traceback" not in data or path.startswith("/static")
        if expected >= 400:
            assert b"nirgends" not in data and b"import" not in data and "Location" not in got
    assert web.app.session is None
    conn = http.client.HTTPConnection("127.0.0.1", web.port, timeout=10)  # ohne Content-Length
    conn.putrequest("POST", "/start")
    conn.putheader("Content-Type", "application/x-www-form-urlencoded")
    conn.endheaders()
    assert conn.getresponse().status == 400
    conn.close()


def test_ui_command_starts_and_ends_on_ctrl_c(monkeypatch, capsys) -> None:
    opened, closed = [], []

    def interrupt(self, *args):
        raise KeyboardInterrupt

    monkeypatch.setattr(ui.Server, "serve_forever", interrupt)
    monkeypatch.setattr(ui.Server, "server_close", lambda self: closed.append(self.socket.close()))
    monkeypatch.setattr(webbrowser, "open", opened.append)
    assert cli.main(["ui"]) == 130
    out = capsys.readouterr().out
    assert opened and opened[0].startswith("http://127.0.0.1:") and opened[0] in out and "Beendet." in out and closed


def test_a_taken_port_falls_back_to_a_free_one() -> None:
    first = ui.make_server(0)
    second = ui.make_server(first.server_address[1])
    assert second.server_address[1] != first.server_address[1] and second.server_address[0] == "127.0.0.1"
    first.server_close()
    second.server_close()


# --- TA-7b ------------------------------------------------------------------------------------------------------


def test_the_panel_names_its_table(web) -> None:
    def marks() -> tuple[str, str]:
        web.confirm()
        mark = re.search(r'<aside id="panel" data-table="([^"]+)"', web.get("/analyse"))[1]
        return mark, next(iter(web.ctx.tables))

    (first, first_id), (second, second_id) = marks(), marks()
    assert (first, second) == (first_id, second_id) and first != second


def test_a_message_belongs_to_one_page_and_is_shown_once(web) -> None:
    web.start()
    web.post("/start", [("ticker", "AAPL")])
    assert "nur ZZNV" not in web.get("/peers")
    assert "nur ZZNV" in web.get("/start")
    assert "nur ZZNV" not in web.get("/start")  # „Neue Analyse“
    assert web.confirm(keep=[]) == (303, "/peers")
    assert "mindestens eine Firma" not in web.get("/start")
    assert "mindestens eine Firma" in web.get("/peers")


def test_a_second_confirm_goes_to_the_analysis_without_a_message(web) -> None:
    proposal_id = web.start()
    for _ in range(2):
        assert web.confirm(proposal_id=proposal_id) == (303, "/analyse")
    assert len(web.ctx.tables) == 1
    for path in ("/analyse", "/peers", "/start"):
        assert "überholt" not in web.get(path)


def test_the_session_is_closed_under_the_lock(monkeypatch) -> None:
    held = []

    def interrupt(self, *args):
        raise KeyboardInterrupt

    monkeypatch.setattr(ui.Server, "serve_forever", interrupt)
    monkeypatch.setattr(webbrowser, "open", lambda url: None)
    monkeypatch.setattr(ui.App, "close", lambda self: held.append(self.lock.locked()))
    assert ui.run_ui() == 130 and held == [True]


def test_a_filled_add_field_makes_the_button_neutral(web) -> None:
    assert web.confirm(keep=[ORBIT], add="ZZXX") == (303, "/peers")
    assert 'id="confirm">Peer-Gruppe bestätigen</button>' in web.get("/peers")


def test_a_proposed_peer_added_again_keeps_the_rationale(web) -> None:
    proposal_id = web.start()
    web.ctx.open_proposal.peers[2]["rationale"] = "GRUND-QUANTA"
    web.confirm(keep=[ORBIT, PULSAR], add="ZZQN", proposal_id=proposal_id)
    page = web.get("/peers")
    assert "GRUND-QUANTA" in page and "vom Nutzer genannt" not in page


def test_a_broken_request_target_gets_the_fixed_page(web) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", web.port, timeout=10)
    conn.putrequest("GET", "http://[x", skip_host=True)
    conn.putheader("Host", f"127.0.0.1:{web.port}")
    conn.endheaders()
    response = conn.getresponse()
    assert response.status == 500 and "Diese Anfrage wird nicht bearbeitet." in response.read().decode()
    _assert_headers(dict(response.getheaders()))
    conn.close()


def test_the_start_page_texts(web) -> None:
    page = web.get("/start")
    assert "<h1>Welche Firma willst du bewerten?</h1>" in page and '<label for="tk">Ticker</label>' in page
    assert '<p class="muted hint">In der Demo gibt es ZZNV, eine erfundene Firma.</p>' in page
    assert "Noch keine Analyse" not in page


@pytest.mark.parametrize("keep,title", [([ORBIT, PULSAR], "2 Peers"), ([ORBIT], "1 Peer")])
def test_the_confirmed_peer_view(web, keep, title) -> None:
    web.confirm(keep=keep)
    page = web.get("/peers")
    assert f"<h1>Verglichen mit {title}</h1>" in page
    assert "Du hast diese Gruppe bestätigt. Für eine andere Gruppe starte eine neue Analyse." in page
    assert page.count('<span class="muted">bestätigt</span>') == len(keep)
    assert page.count('<span class="muted">nicht dabei</span>') == 3 - len(keep)
    assert 'class="tag"' not in page and "<input" not in page


def test_hostile_text_in_the_add_field_stays_escaped(web) -> None:
    assert web.confirm(keep=[ORBIT], add=EVIL) == (303, "/peers")
    page = web.get("/peers")
    assert f'value="{html.escape(EVIL)}"' in page and "<script>alert" not in page


def test_excluded_peers_are_marked_with_a_footnote(web, monkeypatch) -> None:
    original = world.DemoMarket.get_price
    monkeypatch.setattr(world.DemoMarket, "get_price", lambda self, t: None if t == "ZZQN" else original(self, t))
    web.confirm()
    page = web.get("/analyse")
    assert re.search(r'<th scope="col">[^<]*‡</th>', page) and '<p class="muted">‡' in page


def test_lower_bounds_are_marked(web, monkeypatch) -> None:
    original = world.company_facts

    def noncurrent_only(company):
        facts = original(company)
        if company.cik == ORBIT:
            gaap = facts["facts"]["us-gaap"]
            gaap["LongTermDebtNoncurrent"] = gaap.pop("LongTermDebt")
        return facts

    monkeypatch.setattr(world, "company_facts", noncurrent_only)
    web.confirm()
    page = web.get("/analyse")
    assert any(value.startswith("≥") for _, value in LINK.findall(page))
    assert re.search(r'<th scope="col">[^<]*†[^<]*</th>', page) and '<p class="muted">†' in page


def _later_shares(facts) -> None:
    shares = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
    shares.append({**shares[0], "val": 2 * shares[0]["val"], "form": "10-Q", "filed": "2026-07-28",
                   "end": "2026-07-20", "accn": "0009000002-26-000002"})


def _other_revenue(facts) -> None:
    gaap = facts["facts"]["us-gaap"]
    gaap["Revenues"] = {"units": {"USD": [{**gaap[world.REVENUE_CONCEPTS[0]]["units"]["USD"][-1], "val": 11.0e9}]}}


def _restricted_cash(facts) -> None:
    gaap = facts["facts"]["us-gaap"]
    gaap["CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"] = gaap.pop("CashAndCashEquivalentsAtCarryingValue")


def _unexplained_borrowings(facts) -> None:
    gaap = facts["facts"]["us-gaap"]
    gaap["LongTermDebtNoncurrent"] = gaap.pop("LongTermDebt")
    gaap["ShortTermBorrowings"] = {"units": {"USD": [
        {**gaap["LongTermDebtNoncurrent"]["units"]["USD"][0], "val": 0.7e9}]}}


@pytest.mark.parametrize("change,text", [
    (_later_shares, "aus dem 10-Q vom 28.07.2026"),
    (_other_revenue, "= 9.500.000.000, daneben Revenues = 11.000.000.000"),
    (_restricted_cash, "Cash enthält gebundene Mittel"),
    (_unexplained_borrowings, "Gesamtschuld ist eine Untergrenze"),
])
def test_a_source_warning_is_visible_and_german(web, monkeypatch, change, text) -> None:
    original = world.company_facts

    def changed(company):
        facts = original(company)
        if company.cik == ORBIT:
            change(facts)
        return facts

    monkeypatch.setattr(world, "company_facts", changed)
    assert web.confirm() == (303, "/analyse")
    page = web.get("/analyse")
    assert "Text vom Modell. Die Zahlen hat der Code eingesetzt und geprüft, die Aussage selbst nicht.</p>" in page
    hints = re.search(r'<section class="hints">(.*?)</section>', page, re.S)[1]
    visible = re.sub(r"<details>.*?</details>", "", hints, flags=re.S)
    assert re.search(r'<li><b>ZZOR</b>&ensp;<span class="muted">Warnung W\d+</span><br>[^<]*' + re.escape(text), visible)


FOUR_WARNINGS = {"ZZNV": (_unexplained_borrowings, "Gesamtschuld ist eine Untergrenze"),
                 "ZZPL": (_later_shares, "aus dem 10-Q vom 28.07.2026"),
                 "ZZOR": (_other_revenue, "daneben Revenues = 11.000.000.000"),
                 "ZZQN": (_restricted_cash, "Cash enthält gebundene Mittel")}


def four_warnings_world(monkeypatch) -> None:
    original = world.company_facts

    def changed(company):
        facts = original(company)
        FOUR_WARNINGS[company.ticker][0](facts)
        return facts

    monkeypatch.setattr(world, "company_facts", changed)


def assert_all_four_addressed(ctx) -> None:
    stored, = ctx.commentaries.values()
    table, = ctx.tables.values()
    assert stored.status == "accepted"
    for ticker, (_, text) in FOUR_WARNINGS.items():
        ids = [w["id"] for w in table.warnings
               if w["full"]["company"] == ticker and text in ui.pages.readable(w["full"]["message"])]
        assert len(ids) == 1 and ids[0] in stored.warnings_addressed, (ticker, ids, stored.warnings_addressed)


def test_four_warnings_at_once_still_give_an_accepted_commentary(web, monkeypatch) -> None:
    four_warnings_world(monkeypatch)
    assert web.confirm() == (303, "/analyse")
    assert_all_four_addressed(web.ctx)
    assert "Text vom Modell." in web.get("/analyse")


def test_the_start_page_example_matches_the_real_demo_analysis(web) -> None:
    start = web.get("/start")
    web.confirm()
    index, = web.app.session.indexes.values() if web.get("/analyse") else ()
    cik = world.TARGET.cik
    metrics = {label: metric for metric, label in LABELS.items()}
    block = re.search(r'<section class="trace">.*?<dl>(.*?)</dl>', start, re.S)[1]
    rows = [tuple(map(html.unescape, r)) for r in
            re.findall(r'<dt>(.*?)</dt><dd>(.*?)</dd><dd class="muted">(.*?)</dd>', block)]
    assert [r[0] for r in rows] == ["ZZNV, EV/EBITDA*", "Enterprise Value", "EBITDA*", "EBIT", "Abschreibungen (D&A)"]
    for label, value, detail in rows:
        entry = index.entry(cik, metrics[label.removeprefix("ZZNV, ")])
        assert value == source_value(entry), label
        if entry.inputs:
            used = {i: LABELS[index.by_id(i).metric] for i in entry.inputs}
            assert detail == re.sub(r"Q\d+", lambda m: used[m[0]], derivation(entry)), label
        else:
            fact = entry.fact
            assert detail == f"{fact.form_type}, Geschäftsjahr {fact.period_end[:4]}, Konzept {fact.concept}", label


def test_done_without_a_table_fails_without_model_text(web, monkeypatch) -> None:
    proposal_id = web.start()
    shown = [Shown("intro", "INTROTEXT"), Shown("text", "MODELLTEXT"), Shown("notice", "HINWEISTEXT")]
    monkeypatch.setattr(web.app.session.loop, "confirm", lambda *a, **k: TurnResult("done", web.app.session.loop.state, shown))
    assert web.confirm(proposal_id=proposal_id) == (303, "/fehler")
    page = web.get("/fehler")
    assert "HINWEISTEXT" in page and "INTROTEXT" not in page and "MODELLTEXT" not in page


def test_a_broken_analysis_page_shows_the_fixed_error_page(web, monkeypatch) -> None:
    web.confirm()
    monkeypatch.setattr(ui.pages, "analysis_page", _boom)
    status, headers, data = web.request("GET", "/analyse")
    assert status == 500 and "Interner Fehler" in data.decode() and b"GEHEIM" not in data
    _assert_headers(headers)


def test_two_confirms_never_run_at_once(web) -> None:
    proposal_id = web.start()
    lock, confirm = web.app.lock, web.app.session.loop.confirm
    entered, second, release = threading.Event(), threading.Event(), threading.Event()
    counts = {"lock": 0, "active": 0, "most": 0, "calls": 0}
    results = []

    class Watched:
        def __enter__(self):
            counts["lock"] += 1
            if counts["lock"] == 2:
                second.set()
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    def slow(*args, **kwargs):
        counts["calls"] += 1
        counts["active"] += 1
        counts["most"] = max(counts["most"], counts["active"])
        if counts["calls"] == 2:
            second.set()  # ohne Lock kommt der zweite bis hierher
        entered.set()
        assert release.wait(5)
        try:
            return confirm(*args, **kwargs)
        finally:
            counts["active"] -= 1

    web.app.lock, web.app.session.loop.confirm = Watched(), slow
    threads = [threading.Thread(target=lambda: results.append(web.confirm(proposal_id=proposal_id)), daemon=True)
               for _ in range(2)]
    threads[0].start()
    assert entered.wait(5)
    threads[1].start()
    assert second.wait(5)
    release.set()
    for thread in threads:
        thread.join(10)
    assert counts["most"] == 1 and len(results) == 2 and len(web.ctx.tables) == 1
