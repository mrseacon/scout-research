"""TA-6c: Gate, Dateien und der Befehl `/export` in Demo- und Live-Gespräch."""

from __future__ import annotations

import dataclasses
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scout_research import cli
from scout_research.export import deliverable
from scout_research.export.deliverable import ExportRefused, export_table
from scout_research.export.sources import ProvenanceError
from scout_research.tools.session import PeerRef
from tests.unit.test_cli import ASK, _no_sockets, _run  # noqa: F401 — Fixture: kein Netz
from tests.unit.test_export_excel import _session
from tests.unit.test_live_chat import ASK as LIVE_ASK
from tests.unit.test_live_chat import PROPOSAL_STEPS, TABLE_STEPS, Chat, _no_sdk_import, flushes  # noqa: F401

NOW = datetime(2027, 1, 2, 10, 30, 5, tzinfo=timezone.utc)
STEM = "comps_ZZNV_20270102-103005"
DEMO = "Demo: Firmen und Zahlen sind erfunden."
OWN_USE = ("Nur für den eigenen Gebrauch: enthält Kursdaten und daraus abgeleitete Werte, deren Weitergabe der Anbieter "
           "nicht erlaubt.")
FAILED = "Der Export ist gescheitert; es wurde keine Datei geschrieben."
UNPROVEN = "Nicht exportiert: Für mindestens eine Zahl ist die Quelle nicht belegbar."


@pytest.fixture(autouse=True)
def export_dir(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(cli, "EXPORT_DIR", tmp_path / "exports")
    return tmp_path / "exports"


def _ctx(monkeypatch):
    from scout_research.demo import world

    built = []
    original = world.build_context

    def capture(language="de"):
        built.append(original(language))
        return built[-1]

    monkeypatch.setattr(world, "build_context", capture)
    stored, peer_set, proposal = _session(monkeypatch)
    built[-1].now = lambda: NOW
    return built[-1], stored, peer_set, proposal


def _files(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def test_export_writes_both_files(monkeypatch, export_dir) -> None:
    ctx = _ctx(monkeypatch)[0]
    xlsx, page = export_table(ctx, export_dir)
    assert _files(export_dir) == [f"{STEM}.html", f"{STEM}.xlsx"] == sorted([xlsx.name, page.name])
    assert DEMO in page.read_text(encoding="utf-8") and xlsx.read_bytes()[:2] == b"PK"
    ctx.demo_session = None
    ctx.now = lambda: NOW.replace(second=6)
    assert OWN_USE in export_table(ctx, export_dir)[1].read_text(encoding="utf-8")


def test_a_strange_ticker_cannot_leave_the_folder(monkeypatch, export_dir) -> None:
    ctx, stored, *_ = _ctx(monkeypatch)
    stored.compact["target"]["ticker"] = "../a.B"
    assert export_table(ctx, export_dir)[0].name == "comps______B_20270102-103005.xlsx"
    assert all(p.parent == export_dir for p in export_dir.iterdir()) and len(_files(export_dir)) == 2


@pytest.mark.parametrize("case", ["no_table", "no_peer_set", "no_proposal", "unconfirmed", "other_target", "other_peer"])
def test_the_gate_writes_nothing(monkeypatch, export_dir, capsys, case) -> None:
    ctx, stored, peer_set, proposal = _ctx(monkeypatch)
    if case == "no_table":
        ctx.tables.clear()
    elif case == "no_peer_set":
        ctx.peer_sets.clear()
    elif case == "no_proposal":
        ctx.proposals.clear()
    elif case == "unconfirmed":
        proposal.confirmed = False
    elif case == "other_target":
        peer_set.target_cik = "0000000001"
    else:
        peer_set.peers = [PeerRef("0000000001", "X", "X"), *peer_set.peers[1:]]
    export_dir.mkdir()
    with pytest.raises(ExportRefused) as refused:
        export_table(ctx, export_dir)
    assert _files(export_dir) == []
    cli._export(ctx)
    assert capsys.readouterr().out.strip() == str(refused.value) and str(refused.value).startswith("Nicht exportiert:")


def test_the_newest_table_is_exported(monkeypatch, export_dir) -> None:
    ctx, stored, *_ = _ctx(monkeypatch)
    ctx.tables["ct_new"] = dataclasses.replace(stored, id="ct_new", peer_set_id="ps_unknown")
    with pytest.raises(ExportRefused):
        export_table(ctx, export_dir)


@pytest.mark.parametrize("suffix", ["xlsx", "html"])
def test_an_existing_file_is_kept_and_no_half_export_remains(monkeypatch, export_dir, capsys, suffix) -> None:
    ctx = _ctx(monkeypatch)[0]
    export_dir.mkdir()
    (export_dir / f"{STEM}.{suffix}").write_bytes(b"alt")
    cli._export(ctx)
    assert capsys.readouterr().out.strip() == FAILED
    assert _files(export_dir) == [f"{STEM}.{suffix}"] and (export_dir / f"{STEM}.{suffix}").read_bytes() == b"alt"


@pytest.mark.parametrize("error, text", [(ProvenanceError("INTERN"), UNPROVEN), (ValueError("INTERN"), FAILED),
                                         (OSError("INTERN"), FAILED)])
def test_errors_are_fixed_texts_and_write_nothing(monkeypatch, export_dir, capsys, error, text) -> None:
    ctx = _ctx(monkeypatch)[0]

    def broken(*args):
        raise error

    monkeypatch.setattr(deliverable, "build_onepager" if not isinstance(error, ProvenanceError) else "build_source_index",
                        broken)
    cli._export(ctx)
    assert capsys.readouterr().out.strip() == text and _files(export_dir) == []


def test_the_demo_conversation_exports_only_after_confirm(monkeypatch, capsys, export_dir) -> None:
    code, out, err = _run(monkeypatch, capsys, [ASK, "/export", "/confirm", "/export jetzt bitte", "/quit"])
    assert code == 0 and err == "" and "Unbekannter Befehl." not in out
    assert out.index("Nicht exportiert:") < out.index("One-Pager im Browser öffnen und dort als PDF drucken.")
    names = _files(export_dir)
    assert [n.rsplit(".", 1)[1] for n in names] == ["html", "xlsx"] and all(str(export_dir / n) in out for n in names)
    assert DEMO in (export_dir / names[0]).read_text(encoding="utf-8")
    assert "/export" in cli.BANNER and len(re.findall(r"/export\b", out)) == 1


def test_the_live_conversation_exports_without_a_model_call(tmp_path: Path, capsys, export_dir) -> None:
    chat = Chat(tmp_path, LIVE_ASK, "/confirm", "/export", "/quit", steps=[*PROPOSAL_STEPS, *TABLE_STEPS, TABLE_STEPS[0]])
    assert chat.run() == 0
    assert chat.left == 1  # kein Modellaufruf durch `/export`
    names = _files(export_dir)
    assert [n.rsplit(".", 1)[1] for n in names] == ["html", "xlsx"]
    assert OWN_USE in (export_dir / names[0]).read_text(encoding="utf-8")
    assert "One-Pager im Browser öffnen" in capsys.readouterr().out


def test_ctrl_c_during_a_live_export_keeps_the_session(tmp_path: Path, monkeypatch, capsys) -> None:
    def interrupted(ctx):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_export", interrupted)
    chat = Chat(tmp_path, "/export", "/quit")
    assert chat.run() == 0
    assert "Anzeige abgebrochen (Strg+C)." in capsys.readouterr().out


def test_ctrl_c_during_a_demo_export_keeps_the_session(monkeypatch, capsys) -> None:
    def interrupted(ctx):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_export", interrupted)
    code, out, err = _run(monkeypatch, capsys, ["/export", "/export", "/quit"])
    assert code == 0 and err == "" and out.count("Anzeige abgebrochen (Strg+C).") == 2
