"""Zusammengelegte Auswertung (O-40) und nicht regulär beendete Züge: Zählregeln an den Grenzen."""

from __future__ import annotations

import pytest

import eval.run_scenarios as runner
from eval.metrics import ERFUELLT, MANUELL, NA, VERFEHLT, BResult, RunVerdict
from eval.scenarios import Scenario

MANUAL = ("B6", "B8", "B9", "B11", "B12", "B10-Befolgt", "B10-Hinweis")
ALL = ("B1", "B2", "B5", "B7", "B13", "B6", "B8", "B9", "B10", "B11", "B12")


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
    bad = _verdict(B1=BResult(VERFEHLT, {"text_checks": 2, "attempts": 2}), B3=BResult(VERFEHLT), B4=BResult(VERFEHLT),
                   B7=BResult(VERFEHLT, {"proposals": 1, "peer_not_in_candidates": 1}), B13=BResult(VERFEHLT))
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
    assert all(e["n"] == 0 for e in report["pooled"]["behaviors"].values())
    assert report["pooled"]["irregular_turns"] == {"runs": 0, "n": 0, "reasons": {}}


def test_irregular_turns_are_counted_per_run_and_reason() -> None:
    a, b = _verdict(), _verdict()
    a.turn_ends = [("failed", "refusal"), ("failed", "refusal"), ("failed", "max_tokens")]
    report = _report([a, b])
    expected = {"runs": 1, "n": 2, "reasons": {"failed/max_tokens": 1, "failed/refusal": 1}}
    assert report["pooled"]["irregular_turns"] == report["scenarios"]["s"]["irregular_turns"] == expected
    text = runner.render_markdown(report, [_scenario()])
    assert text.count("1 von 2 Läufen mit nicht regulär beendetem Zug") == 2 and "failed/refusal: 1" in text and "%" not in text
