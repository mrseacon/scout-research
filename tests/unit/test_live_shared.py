"""Die gemeinsamen Schutzstellen des Live-Laufs in `src/` (Schritt 9b-1b): direkt mit eigener Wurzel, ohne Runner."""

from __future__ import annotations

import ast
from pathlib import Path

from scout_research import live_guard

RUNNER = Path(__file__).resolve().parents[2] / "eval" / "run_scenarios.py"
KEY = "test-key-" + "x" * 20


def _clean_git(args, cwd, env) -> tuple[int, str]:
    return 0, ""


def test_environment_refusal_with_its_own_root(tmp_path: Path) -> None:
    env = {"ANTHROPIC_API_KEY": KEY}
    assert live_guard.environment_refusal(env, tmp_path, _clean_git) == live_guard.NOT_A_PROJECT_TEXT
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    assert live_guard.environment_refusal(env, tmp_path, _clean_git) is None


def test_output_dir_refusal_with_its_own_root(tmp_path: Path) -> None:
    root = tmp_path.resolve()  # sonst sperrt der Link im Elternpfad (macOS /var)
    inside = root / "runs" / "x"
    assert live_guard.output_dir_refusal(inside, root, lambda a, c, e: (1, "")) == live_guard.OUT_NOT_IGNORED_TEXT
    assert live_guard.output_dir_refusal(inside, root, _clean_git) is None


def test_the_runner_has_no_own_cost_reconciliation() -> None:
    tree = ast.parse(RUNNER.read_text(encoding="utf-8"))
    assert "cost_reconciliation" not in {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
