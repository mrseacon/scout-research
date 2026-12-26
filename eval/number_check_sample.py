"""Näherungsmessung der Zahlenprüfung an Kommentartexten (TA-4b): `python -m eval.number_check_sample`.

Die Texte liegen samt blinder Einstufung in `eval/number_check_sample/texts.jsonl` (Herkunft und Grenzen: README dort).
Jeder Text läuft als `slot_text` durch `check_text` in der Sitzung `base`/`base_en` des Prüfkorpus.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from scout_research.tools.commentary import check_text
from tests.unit.number_check_corpus import build_session, load_corpus

DATA = Path(__file__).resolve().parent / "number_check_sample"
BASELINE = DATA / "baseline.json"
HEADER = "NÄHERUNG: Texte von Subagenten, nicht vom Modell im Betrieb; kein Messergebnis des Prompts"
CHANGES = ("neu abgewiesen", "neu angenommen", "andere Befunde")


def load_texts() -> list[dict[str, Any]]:
    # nur an "\n" trennen: `splitlines` würde auch an U+2028 im Text trennen
    return [json.loads(line) for line in (DATA / "texts.jsonl").read_text(encoding="utf-8").split("\n") if line]


def check(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    corpus = load_corpus()
    sessions = {"de": build_session(corpus, "base"), "en": build_session(corpus, "base_en")}
    results = {}
    for r in records:
        checked = check_text(sessions[r["lang"]], r["text"], "slot_text")
        results[r["id"]] = {"ok": checked.ok, "findings": [[p.code, p.kind, p.match, p.start, p.end] for p in checked.problems]}
    return results


def measure(records: list[dict[str, Any]], results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Zählungen als „k von n“ je Gruppe, Sprache und Art; `frei` und `gezielt` werden nie zusammengezählt."""
    tallies: dict[str, list[int]] = {}
    aside: dict[str, str] = {}
    for r in records:
        group, result = r["group"], results[r["id"]]
        if r["label"] != ("verstoss" if group == "falsch" else "korrekt"):
            aside[r["id"]] = f"{group}, {r['label']}, {'angenommen' if result['ok'] else 'abgewiesen'}"
            continue
        if group == "falsch":
            a = r["text"].index(r["error"])
            b = a + len(r["error"])
            missed = not result["ok"] and not any(start < b and a < end for *_, start, end in result["findings"])
            hits = {"angenommen": result["ok"], "Fehler nicht getroffen": missed, "übersehen": result["ok"] or missed}
        else:
            hits = {"Fehlalarm": not result["ok"]}
        parts = [group, f"{group} sprache={r['lang']}", *([f"{group} art={r['kind']}"] if r["kind"] else [])]
        for part in parts:
            for name, hit in hits.items():
                tally = tallies.setdefault(f"{part}: {name}", [0, 0])
                tally[0] += hit
                tally[1] += 1
    return {"counts": {key: f"{k} von {n}" for key, (k, n) in sorted(tallies.items())}, "aside": aside}


def run() -> dict[str, Any]:
    records = load_texts()
    results = check(records)
    return {**measure(records, results), "results": results}


def compare(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Je Zählung vorher/nachher und die ids mit geändertem Ergebnis."""
    counts = {key: (old["counts"].get(key, "-"), new["counts"].get(key, "-"))
              for key in sorted({*old["counts"], *new["counts"]})}
    diff: dict[str, Any] = {"counts": counts, **{name: [] for name in CHANGES}}
    for i, after in new["results"].items():
        before = old["results"].get(i)
        if before is None or before == after:
            continue
        name = CHANGES[2] if before["ok"] == after["ok"] else CHANGES[1] if after["ok"] else CHANGES[0]
        diff[name].append(i)
    return diff


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m eval.number_check_sample", description=HEADER)
    parser.add_argument("--compare", type=Path, metavar="BASELINE")
    parser.add_argument("--write", type=Path, metavar="PFAD")
    args = parser.parse_args(argv)
    # vor dem Schreiben lesen: --compare und --write dürfen dieselbe Datei sein
    old = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
    new = run()

    print(HEADER)
    if old is None:
        for key, value in new["counts"].items():
            print(f"{key}: {value}")
    else:
        diff = compare(old, new)
        for key, (before, after) in diff["counts"].items():
            print(f"{key}: vorher {before}, nachher {after}")
        for name in CHANGES:
            print(f"{name}: {', '.join(diff[name]) or '-'}")
    print(f"nicht in den Nennern: {len(new['aside'])}")
    for i, note in new["aside"].items():
        print(f"  {i}: {note}")
    if args.write:
        args.write.write_text(json.dumps(new, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
