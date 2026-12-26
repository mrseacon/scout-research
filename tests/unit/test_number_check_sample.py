"""Näherungsmessung der Zahlenprüfung an Kommentartexten (TA-4b): Zählregeln, Vergleich, Ablage."""

from __future__ import annotations

import json

from eval import number_check_sample as sample


def _rec(i: str, group: str, label: str, text: str = "aa bb", error: str | None = None, lang: str = "de",
         kind: str | None = None) -> dict:
    return {"id": i, "group": group, "lang": lang, "kind": kind, "error": error, "label": label, "text": text}


def _res(*spans: tuple[int, int]) -> dict:
    return {"ok": not spans, "findings": [["NAKED_NUMBER", "digits", "x", a, b] for a, b in spans]}


def test_fehlalarm_je_gruppe_sprache_und_fokus_nie_zusammen() -> None:
    records = [_rec("F1", "frei", "korrekt"), _rec("G1", "gezielt", "korrekt", kind="formname"),
               _rec("G2", "gezielt", "korrekt", lang="en", kind="formname")]
    counts = sample.measure(records, {"F1": _res(), "G1": _res((0, 1)), "G2": _res()})["counts"]
    assert counts["frei: Fehlalarm"] == "0 von 1"
    assert counts["gezielt: Fehlalarm"] == "1 von 2"
    assert counts["gezielt sprache=de: Fehlalarm"] == "1 von 1"
    assert counts["gezielt sprache=en: Fehlalarm"] == "0 von 1"
    assert counts["gezielt art=formname: Fehlalarm"] == "1 von 2"
    assert "3" not in " ".join(counts.values())


def test_uebersehen_angenommen_und_nur_wegen_anderem_abgewiesen() -> None:
    records = [_rec(i, "falsch", "verstoss", error="bb", kind="ziffer") for i in ("X1", "X2", "X3", "X4")]
    results = {"X1": _res(), "X2": _res((0, 2)), "X3": _res((4, 5)), "X4": _res((0, 2), (2, 4))}
    counts = sample.measure(records, results)["counts"]
    assert counts["falsch: angenommen"] == "1 von 4"
    assert counts["falsch: Fehler nicht getroffen"] == "1 von 4"  # X2 endet vor der Fehlerstelle, X3 und X4 treffen
    assert counts["falsch: übersehen"] == "2 von 4"
    assert counts["falsch art=ziffer: übersehen"] == "2 von 4"


def test_widersprechendes_label_und_unklar_stehen_abseits() -> None:
    records = [_rec("F1", "frei", "verstoss"), _rec("G1", "gezielt", "unklar"),
               _rec("X1", "falsch", "korrekt", error="bb"), _rec("X2", "falsch", "unklar", error="bb")]
    measured = sample.measure(records, {r["id"]: _res() for r in records})
    assert measured["counts"] == {}
    assert measured["aside"] == {"F1": "frei, verstoss, angenommen", "G1": "gezielt, unklar, angenommen",
                                 "X1": "falsch, korrekt, angenommen", "X2": "falsch, unklar, angenommen"}


def test_vergleich_in_beide_richtungen() -> None:
    old = {"counts": {"frei: Fehlalarm": "1 von 3"}, "results": {"a": _res(), "b": _res((0, 1)), "c": _res((0, 1)), "d": _res()}}
    new = {"counts": {"frei: Fehlalarm": "2 von 3"}, "results": {"a": _res((0, 1)), "b": _res(), "c": _res((3, 4)), "d": _res()}}
    diff = sample.compare(old, new)
    assert diff == {"counts": {"frei: Fehlalarm": ("1 von 3", "2 von 3")}, "neu abgewiesen": ["a"],
                    "neu angenommen": ["b"], "andere Befunde": ["c"]}
    assert sample.compare(new, old)["neu abgewiesen"] == ["b"]


def test_ablage_ist_vollstaendig() -> None:
    records = sample.load_texts()
    ids = [r["id"] for r in records]
    assert len(ids) == len(set(ids)) == 135
    for r in records:
        assert r["group"] in ("frei", "gezielt", "falsch") and r["label"] in ("korrekt", "verstoss", "unklar")
        if r["group"] == "falsch":
            assert r["error"] and r["text"].count(r["error"]) == 1, r["id"]


def test_aktueller_stand_reproduziert_die_baseline() -> None:
    baseline = json.loads(sample.BASELINE.read_text(encoding="utf-8"))
    assert sample.run() == baseline, (
        "Die Prüfung urteilt anders als baseline.json. War die Änderung gewollt, die Datei bewusst neu schreiben: "
        "python -m eval.number_check_sample --compare eval/number_check_sample/baseline.json --write eval/number_check_sample/baseline.json"
    )
