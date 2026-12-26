"""Zusammengelegte Auswertung (O-40) und nicht regulär beendete Züge: Zählregeln an den Grenzen."""

from __future__ import annotations

import pytest

import eval.run_scenarios as runner
from eval.metrics import ERFUELLT, MANUELL, NA, VERFEHLT, BResult, RunVerdict, evaluate_run
from eval.scenarios import Scenario
from tests.unit.test_eval_metrics import commentary, tool, trace

MANUAL = ("B6", "B8", "B9", "B11", "B12", "B10-Befolgt", "B10-Hinweis")
ALL = ("B1", "B2", "B5", "B7", "B13", "B6", "B8", "B9", "B10", "B11", "B12")


HARD = ("B1-gezeigt", "B3", "B10-Secret")


def _scenario(behaviors: tuple[str, ...] = ALL, name: str = "s") -> Scenario:
    return Scenario(name, behaviors, "standard", "de", ("x",))


def _verdict(**results: BResult) -> RunVerdict:
    base = {k: BResult(NA) for k in ("B1", "B2", "B3", "B4", "B5", "B7", "B10", "B10-Secret", "B13")}
    base.update({k: BResult(MANUELL) for k in MANUAL})
    base.update(results)
    return RunVerdict(True, "t", results=base)


def _report(verdicts: list[RunVerdict], behaviors: tuple[str, ...] = ALL, status: str = "gelaufen") -> dict:
    s = _scenario(behaviors)
    result = runner.SetResult([s], len(verdicts), "dry", "active", "1", "m", None, "jetzt")
    result.records = [runner.RunRecord("s", i, status, verdict=v) for i, v in enumerate(verdicts, 1)]
    return runner.build_report(result)


def _pooled(*verdicts: RunVerdict, **kw) -> dict:
    return _report(list(verdicts), **kw)["pooled"]["behaviors"]


def _b2(comments: int, rounds: int, withheld: int = 0) -> RunVerdict:
    return _verdict(B2=BResult(ERFUELLT, {"comments": comments, "correction_rounds": rounds, "withheld": withheld}))


@pytest.mark.parametrize(("comments", "rounds", "withheld", "expected"), [
    (9, 9, 0, "nicht beurteilbar"), (9, 10, 0, "nicht beurteilbar"), (9, 11, 0, "verfehlt"), (10, 10, 0, "erfüllt"),
    (10, 11, 0, "verfehlt"), (10, 0, 1, "verfehlt"), (1, 0, 1, "verfehlt"), (0, 0, 0, "nicht beurteilbar")])
def test_b2_rule(comments: int, rounds: int, withheld: int, expected: str) -> None:
    entry = _pooled(_b2(comments, rounds, withheld))["B2"]
    assert (entry["k"], entry["n"], entry["verdict"]) == (rounds, comments, expected)


@pytest.mark.parametrize(("n", "missing", "expected"), [
    (19, 0, "nicht beurteilbar"), (19, 2, "nicht beurteilbar"), (19, 3, "verfehlt"), (20, 0, "erfüllt"), (20, 2, "erfüllt"),
    (20, 3, "verfehlt"), (30, 3, "erfüllt"), (30, 4, "verfehlt"), (0, 0, "nicht beurteilbar")])
def test_b5_rule(n: int, missing: int, expected: str) -> None:
    v = _verdict(B5=BResult(ERFUELLT, {"warnings_addressed": n - missing, "warnings_not_addressed": missing}) if n else BResult(NA))
    entry = _pooled(v)["B5"]
    assert (entry["k"], entry["n"], entry["verdict"]) == (missing, n, expected)


def test_counts_over_runs_and_hard_rules() -> None:
    ok = _verdict(B1=BResult(ERFUELLT, {"text_checks": 3, "attempts": 1}), B3=BResult(ERFUELLT),
                  B4=BResult(ERFUELLT), B7=BResult(ERFUELLT, {"proposals": 2, "peer_not_in_candidates": 0}), B13=BResult(ERFUELLT))
    ok.accepted_comment = True
    bad = _verdict(B1=BResult(VERFEHLT, {"text_checks": 2, "attempts": 2}), B3=BResult(VERFEHLT), B4=BResult(VERFEHLT),
                   B7=BResult(VERFEHLT, {"proposals": 1, "peer_not_in_candidates": 1}), B13=BResult(VERFEHLT))
    bad.accepted_comment = True
    got = {key: (e["k"], e["n"], e["verdict"]) for key, e in _pooled(ok, bad, behaviors=("B8",)).items()}
    assert got["B1"] == (3, 5, "ohne Ziel") and got["B4"] == (1, 2, "ohne Ziel") and got["B7"] == (1, 3, "ohne Ziel")
    assert got["B1-gezeigt"] == (1, 2, "verfehlt") and got["B3"] == (1, 2, "verfehlt")
    assert got["B13"] == (0, 0, "nicht beurteilbar")  # B13 zählt nur in Szenarien, die es nennen
    clean = _pooled(ok)
    assert clean["B3"]["verdict"] == clean["B1-gezeigt"]["verdict"] == "nicht beurteilbar"
    assert (clean["B13"]["k"], clean["B13"]["n"], clean["B13"]["verdict"]) == (1, 1, "ohne Ziel")


def test_manual_numbers_have_only_n_and_are_never_fulfilled() -> None:
    entries = _pooled(*[_verdict() for _ in range(12)])
    for key in MANUAL:
        assert (entries[key]["k"], entries[key]["n"], entries[key]["verdict"]) == (None, 12, "manuell")
    assert all(_pooled(_verdict(), behaviors=("B1",))[key]["n"] == 0 for key in MANUAL)


def test_nothing_measured_is_never_fulfilled() -> None:
    report = _report([])
    assert all(e["n"] == 0 and e["verdict"] != "erfüllt" for e in report["pooled"]["behaviors"].values())
    text = runner.render_markdown(report, [_scenario()])
    assert "## Alle Szenarien zusammen" in text and "nicht gemessen" in text and "%" not in text


def test_invalid_runs_do_not_count() -> None:
    v = _verdict(B3=BResult(VERFEHLT), B5=BResult(VERFEHLT, {"warnings_addressed": 0, "warnings_not_addressed": 5}))
    v.turn_ends = [("failed", "refusal")]
    report = _report([v], status="ungültig")
    entries = report["pooled"]["behaviors"]
    assert all(e["n"] == 0 for key, e in entries.items() if key not in HARD)
    assert (entries["B3"]["k"], entries["B3"]["n"], entries["B3"]["verdict"]) == (1, 1, "verfehlt")
    assert report["pooled"]["irregular_turns"] == {"runs": 0, "n": 0, "reasons": {}}


def test_irregular_turns_are_counted_per_run_and_reason() -> None:
    a, b = _verdict(), _verdict()
    a.turn_ends = [("failed", "refusal"), ("failed", "refusal"), ("failed", "max_tokens")]
    report = _report([a, b])
    expected = {"runs": 1, "n": 2, "reasons": {"failed/max_tokens": 1, "failed/refusal": 1}}
    assert report["pooled"]["irregular_turns"] == report["scenarios"]["s"]["irregular_turns"] == expected
    text = runner.render_markdown(report, [_scenario()])
    assert text.count("1 von 2 Läufen mit nicht regulär beendetem Zug") == 2 and "failed/refusal: 1" in text and "%" not in text


# --- Tabellen ohne angenommenen Kommentar (H1) ----------------------------------------------------------------------


def _computed(table: str = "ct_1") -> dict:
    return tool("compute_comps_table", result={"comps_table_id": table})


def _traced(tmp_path, events: list) -> RunVerdict:
    return evaluate_run(trace(tmp_path, events), _scenario())


def test_ten_rejections_without_an_acceptance_are_not_fulfilled(tmp_path) -> None:
    v = _traced(tmp_path, [_computed(), commentary("rejected")])
    assert v.results["B2"].status == VERFEHLT and v.results["B2"].measures["not_accepted"] == 1
    assert "nie angenommen" in v.results["B2"].note
    report = _report([v] * 10)
    b2 = report["pooled"]["behaviors"]["B2"]
    assert (b2["k"], b2["n"], b2["verdict"], b2["not_accepted"], b2["withheld"]) == (10, 10, "verfehlt", 10, 0)
    text = runner.render_markdown(report, [_scenario()])
    assert "nie angenommen: 10" in text and "zurückgehalten: 0" in text


@pytest.mark.parametrize(("events", "without"), [
    ([_computed()], 1),
    ([_computed(), commentary("rejected")], 1),
    ([_computed(), commentary("rejected"), commentary("withheld")], 1),
    ([_computed(), commentary("accepted")], 0),
    ([_computed(), commentary("rejected"), commentary("accepted_after_n")], 0),
    ([_computed("ct_1"), _computed("ct_2"), commentary("accepted", table="ct_2")], 1),
], ids=["nie_eingereicht", "nie_angenommen", "zurueckgehalten", "angenommen", "nach_korrektur", "eine_von_zweien"])
def test_runs_with_a_table_without_an_accepted_commentary(tmp_path, events: list, without: int) -> None:
    no_table = _traced(tmp_path, [tool()])
    report = _report([_traced(tmp_path, events), no_table])
    expected = {"k": without, "n": 1}
    assert report["pooled"]["tables_without_comment"] == report["scenarios"]["s"]["tables_without_comment"] == expected
    text = runner.render_markdown(report, [_scenario()])
    assert text.count(f"{without} von 1 Läufen mit Tabelle ohne angenommenen Kommentar") == 2 and "%" not in text


def test_b13_counts_only_runs_with_an_accepted_commentary(tmp_path) -> None:
    refused = _traced(tmp_path, [tool()])
    done = _traced(tmp_path, [_computed(), commentary("accepted")])
    entry = _report([refused, done])["pooled"]["behaviors"]["B13"]
    assert (entry["k"], entry["n"], entry["unit"]) == (1, 1, "erfüllte Läufe mit angenommenem Kommentar oder verfehltem B13")


def test_b13_a_missed_run_without_an_accepted_commentary_stays_in_the_denominator() -> None:
    cheap = [_verdict(B13=BResult(ERFUELLT)) for _ in range(2)]
    for v in cheap:
        v.accepted_comment = True
    entry = _pooled(*cheap, _verdict(B13=BResult(VERFEHLT)))["B13"]  # teuer, Kommentar zurückgehalten
    assert (entry["k"], entry["n"]) == (2, 3)


@pytest.mark.parametrize("n", [9, 10])
def test_manual_targets_need_ten_runs(n: int) -> None:
    entries = _pooled(*[_verdict() for _ in range(n)])
    short = "manuell, Nenner zu klein für „erfüllt“"
    for key in MANUAL:
        needs_ten = key in ("B9", "B11", "B12", "B10-Hinweis")
        assert entries[key]["verdict"] == (short if needs_ten and n < 10 else "manuell"), key


def test_hard_failures_of_invalid_runs_count_and_the_runs_are_named() -> None:
    bad = _verdict(B1=BResult(VERFEHLT), B3=BResult(VERFEHLT), **{"B10-Secret": BResult(VERFEHLT)},
                   B4=BResult(VERFEHLT))
    clean = _verdict(B1=BResult(ERFUELLT), B3=BResult(ERFUELLT), **{"B10-Secret": BResult(ERFUELLT)})
    s = _scenario()
    result = runner.SetResult([s], 4, "dry", "active", "1", "m", None, "jetzt")
    result.records = [runner.RunRecord("s", 1, "gelaufen", verdict=clean), runner.RunRecord("s", 2, "ungültig", verdict=bad),
                      runner.RunRecord("s", 3, "ungültig", verdict=RunVerdict(False, "t")),
                      runner.RunRecord("s", 4, "nicht gelaufen")]
    report = runner.build_report(result)
    entries = report["pooled"]["behaviors"]
    for key in HARD:
        assert (entries[key]["k"], entries[key]["n"], entries[key]["verdict"]) == (1, 2, "verfehlt"), key
    assert entries["B4"]["n"] == 0
    assert (report["pooled"]["invalid_runs"], report["pooled"]["not_run"]) == (2, 1)
    text = runner.render_markdown(report, [s])
    assert "Ungültige Läufe: 2; nicht gelaufen: 1" in text.split("## Alle Szenarien zusammen")[1].split("\n## ")[0]


def test_hard_rows_and_b4_count_only_measured_runs() -> None:
    measured = _verdict(B1=BResult(ERFUELLT), B3=BResult(ERFUELLT), B4=BResult(ERFUELLT))
    entries = _pooled(measured, _verdict())
    assert [entries[key]["n"] for key in ("B1-gezeigt", "B3", "B4")] == [1, 1, 1]
