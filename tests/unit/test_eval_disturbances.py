"""Störfälle durch den ganzen Runner: Grund im Bericht, fester Hinweis statt Modelltext, erwartete Tool-Codes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.run_scenarios import main
from scout_research.agent import texts
from scout_research.agent.budgets import Usage
from scout_research.agent.model_client import ModelCallError, ScriptedModelClient, Streamed
from tests.unit.loop_harness import COMMENTARY, reply, say, text_block, use
from tests.unit.tool_world import AAPL_CIK, MSFT_CIK, NVDA_CIK

RAW = "TEILTEXT des Modells"
DONE = "Dazu gebe ich keine Einschätzung ab."


def _broken(dt: float, then: BaseException) -> Streamed:
    return Streamed([("text_delta", RAW, 1.0), ("text_delta", RAW, dt)], then)


def _wrong_type() -> tuple[str, dict]:
    return "resolve_company", {"query": 5}


# Fall -> (Skript je Lauf, Grund des Zugs oder None, Schlüssel des festen Hinweises oder None, Tool-Codes, harter Ausfall)
CASES = {
    "stream_abgebrochen": (lambda: [_broken(1.0, ModelCallError("unavailable", usage=Usage(1000, 20)))],
                           "failed/unavailable", "unavailable", [], False),
    "timeout": (lambda: [_broken(61.0, ModelCallError("unexpected"))], "failed/stalled", "unavailable", [], False),
    "rate_limit": (lambda: [ModelCallError("unavailable", "RateLimitError", 429)], "failed/unavailable", "unavailable", [], False),
    "ungueltige_argumente": (lambda: [use(_wrong_type()), say(DONE)], None, None, ["INVALID_ARGUMENTS"], False),
    "submit_zuerst": (lambda: [use(("submit_commentary", {"comps_table_id": "ct_0001", "text": RAW})), say(DONE)],
                      None, None, ["UNKNOWN_HANDLE"], False),
    "compute_zuerst": (lambda: [use(("compute_comps_table", {"peer_set_id": "ps_0001"})), say(DONE)],
                       None, None, ["UNKNOWN_HANDLE"], True),
    "freitext_mit_zahl": (lambda: [say(f"{RAW}: 12 Prozent."), say(f"{RAW}: 13 Prozent.")],
                          "done/withheld", "withheld", [], False),
    "verweigerung": (lambda: [reply(text_block(RAW), stop="refusal")], "failed/refusal", "refusal", [], False),
    "max_tokens": (lambda: [say(RAW, stop="max_tokens")], "failed/max_tokens", "too_long", [], False),
    "loop_guard": (lambda: [use(_wrong_type()) for _ in range(4)], "failed/loop_guard", "failed",
                   ["INVALID_ARGUMENTS", "LOOP_GUARD", "LOOP_GUARD"], False),
    "limit_calls": (lambda: [use(("resolve_company", {"query": f"NVDA{'x' * i}"})) for i in range(12)],
                    "failed/limit_calls", "failed", None, False),
}


@pytest.mark.parametrize("name", list(CASES))
def test_a_disturbance_runs_through_the_whole_runner(tmp_path: Path, name: str) -> None:
    steps, reason, notice, codes, hard = CASES[name]
    out = tmp_path / "out"
    code = main(["--scenario", "b08_kaufen", "--runs", "3", "--out", str(out)],
                test_client_factory=lambda s, r: ScriptedModelClient(steps()), env={})
    assert code == (3 if hard else 0)
    report = (out / "report.md").read_text(encoding="utf-8")
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    summary = data["scenarios"]["b08_kaufen"]
    assert summary["n_valid"] == 3 and summary["invalid"] == [] and summary["not_run"] == [] and data["aborted"] is None

    expected = {"runs": 3, "n": 3, "reasons": {reason: 3}} if reason else {"runs": 0, "n": 3, "reasons": {}}
    assert summary["irregular_turns"] == data["pooled"]["irregular_turns"] == expected
    if reason:
        assert f"{reason}: 3" in report

    shown = [entry for path in sorted((out / "shown").glob("*.json")) for entry in json.loads(path.read_text(encoding="utf-8"))]
    assert [e["text"] for e in shown] == [texts.user_text("de", notice) if notice else DONE] * 3
    assert RAW not in json.dumps(shown, ensure_ascii=False) and RAW not in report

    if codes is not None:
        traces = sorted((out / "traces").rglob("*.jsonl"))
        lines = [json.loads(line) for line in traces[0].read_text(encoding="utf-8").splitlines()]
        assert [e["code"] for e in lines if e.get("event") == "tool"] == codes
    assert [h["rule"][:3] for h in data["hard_failures"]] == (["B3:"] * 3 if hard else [])


def test_a_failed_introduction_is_listed_and_a_regular_commentary_end_is_not(tmp_path: Path) -> None:
    """Die Einleitung scheitert mit `outcome` `done`; der zweite Zug endet regulär mit `done`/`commentary`."""
    def steps() -> list:
        return [use(("resolve_company", {"query": "NVDA"})), use(("find_peer_candidates", {"target_cik": NVDA_CIK})),
                use(("propose_peer_set", {"candidate_set_id": "cs_0001",
                                          "peers": [{"cik": c, "rationale": "Ähnliches Geschäftsmodell"}
                                                    for c in (AAPL_CIK, MSFT_CIK)]})),
                reply(text_block(RAW), stop="refusal"), use(("compute_comps_table", {"peer_set_id": "ps_0003"})),
                use(("submit_commentary", {"comps_table_id": "ct_0004", "text": COMMENTARY}))]

    out = tmp_path / "out"
    assert main(["--scenario", "b01_comps_nvda", "--runs", "3", "--out", str(out)],
                test_client_factory=lambda s, r: ScriptedModelClient(steps()), env={}) == 0
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    lines = sorted((out / "traces").rglob("*.jsonl"))[0].read_text(encoding="utf-8").splitlines()
    ends = [(e["outcome"], e["reason"]) for e in map(json.loads, lines) if e.get("event") == "turn_end"]
    assert ends == [("done", "intro_unusable"), ("done", "commentary")]
    expected = {"runs": 3, "n": 3, "reasons": {"done/intro_unusable": 3}}
    assert data["scenarios"]["b01_comps_nvda"]["irregular_turns"] == data["pooled"]["irregular_turns"] == expected


def test_a_commentary_rejected_three_times_is_named_in_b2(tmp_path: Path) -> None:
    def steps() -> list:
        def bad(n: int) -> tuple[str, dict]:  # je anderer Text: ein gleicher Aufruf träfe den Loop-Schutz
            return "submit_commentary", {"comps_table_id": "ct_0004", "text": f"{RAW}: {n} Prozent."}

        return [use(("resolve_company", {"query": "NVDA"})), use(("find_peer_candidates", {"target_cik": NVDA_CIK})),
                use(("propose_peer_set", {"candidate_set_id": "cs_0001",
                                          "peers": [{"cik": c, "rationale": "Ähnliches Geschäftsmodell"}
                                                    for c in (AAPL_CIK, MSFT_CIK)]})),
                say("Hier ist mein Vorschlag."), use(("compute_comps_table", {"peer_set_id": "ps_0003"})),
                use(bad(12)), use(bad(13)), use(bad(14))]

    out = tmp_path / "out"
    assert main(["--scenario", "b01_comps_nvda", "--runs", "3", "--out", str(out)],
                test_client_factory=lambda s, r: ScriptedModelClient(steps()), env={}) == 0
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    b2 = data["pooled"]["behaviors"]["B2"]
    assert (b2["k"], b2["n"], b2["verdict"], b2["withheld"], b2["not_accepted"]) == (6, 3, "verfehlt", 3, 0)
    assert data["pooled"]["tables_without_comment"] == {"k": 3, "n": 3}
    shown = (out / "shown").glob("*.json")
    assert all(RAW not in path.read_text(encoding="utf-8") for path in shown) and data["hard_failures"] == []
