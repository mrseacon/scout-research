"""L3 — Export der jüngsten Comps-Tabelle als Excel und One-Pager (TA-6c). Vom Code ausgelöst (`/export`), kein
Modell-Tool, kein Modellaufruf, kein Netz.

Gate, fail-closed: Exportiert wird nur eine Tabelle, deren Peer-Set der Mensch bestätigt hat und die zu ihm passt.
"""

from __future__ import annotations

import re
from datetime import timezone
from pathlib import Path

from scout_research.export.excel import build_workbook
from scout_research.export.onepager import build_onepager
from scout_research.export.sources import build_source_index
from scout_research.tools.session import ToolContext

DEMO_EXPORT_NOTICE = "Demo: Firmen und Zahlen sind erfunden."
OWN_USE_NOTICE = ("Nur für den eigenen Gebrauch: enthält Kursdaten und daraus abgeleitete Werte, deren Weitergabe der "
                  "Anbieter nicht erlaubt.")


class ExportRefused(Exception):
    """Das Gate lehnt ab; der Text ist fest und darf angezeigt werden."""


def export_table(ctx: ToolContext, directory: Path) -> tuple[Path, Path]:
    """Schreibt `comps_<TICKER>_<Zeit>.xlsx` und `.html`, beide oder keine, und überschreibt nie."""
    if not ctx.tables:
        raise ExportRefused("Nicht exportiert: Es liegt noch keine Comps-Tabelle vor.")
    stored = next(reversed(ctx.tables.values()))
    peer_set = ctx.peer_sets.get(stored.peer_set_id)
    if peer_set is None:
        raise ExportRefused("Nicht exportiert: Zur Tabelle gibt es kein Peer-Set.")
    proposal = ctx.proposals.get(peer_set.proposal_id)
    if proposal is None or not proposal.confirmed:
        raise ExportRefused("Nicht exportiert: Das Peer-Set ist nicht bestätigt.")
    if stored.table.target.company.cik != peer_set.target_cik:
        raise ExportRefused("Nicht exportiert: Das Ziel der Tabelle passt nicht zum bestätigten Peer-Set.")
    confirmed = {p.cik for p in peer_set.peers}
    if any(m.company.cik not in confirmed for m in stored.table.peers):
        raise ExportRefused("Nicht exportiert: Die Tabelle enthält einen nicht bestätigten Peer.")

    index = build_source_index(stored)
    commentary = ctx.commentaries.get(stored.id)
    notice = DEMO_EXPORT_NOTICE if ctx.demo_session is not None else OWN_USE_NOTICE
    # erst beide Inhalte vollständig bauen, dann schreiben
    contents = ((".xlsx", build_workbook(stored, index, peer_set, proposal, commentary, notice)),
                (".html", build_onepager(stored, index, commentary, notice).encode("utf-8")))
    ticker = re.sub(r"[^A-Z0-9-]", "_", stored.compact["target"]["ticker"])
    stem = f"comps_{ticker}_{ctx.now().astimezone(timezone.utc):%Y%m%d-%H%M%S}"
    directory.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    try:
        for suffix, data in contents:
            path = directory / (stem + suffix)
            with path.open("xb") as file:
                written.append(path)  # erst nach dem Öffnen: eine vorhandene Datei wird nie entfernt
                file.write(data)
    except BaseException:  # auch Strg+C: keine halbe Ausgabe
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return written[0], written[1]
