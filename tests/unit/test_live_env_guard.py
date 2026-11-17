"""Umgebungs-, Key-, .env- und Arbeitsstand-Prüfung des Live-Pfads sowie der feste Ziel-Client (TA-1, Schritt 9b-1a; Plan 12.10;
L-02, L-13, L-14, L-17, L-53, L-80). Kein Netz, kein echter Key: `anthropic` ist hier ein Fake-Modul in `sys.modules`."""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from scout_research import live_guard
from scout_research.agent import model_client
from scout_research.live_guard import dotenv_has_key, git_status_clean, key_form_ok, unsafe_env_names

# --- Umgebung -------------------------------------------------------------------------------------------------------------


def test_unsafe_env_names_are_sorted_names_only() -> None:
    env = {"HTTPS_proxy": "http://geheim.invalid", "ANTHROPIC_BASE_URL": "https://x.invalid", "OTEL_X": "", "PATH": "/bin",
           "ANTHROPIC_API_KEY": "k" * 20}
    assert unsafe_env_names(env) == ["ANTHROPIC_BASE_URL", "HTTPS_proxy", "OTEL_X"]


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_EFFORT", "ANTHROPIC_MAX_TOKENS", "NO_PROXY", "no_proxy",
                                  "PATH", "HOME", "SCOUT_EVAL_LIVE", "OTEL", "XANTHROPIC_FOO", "anthropic_base_url_x", "PROXY", "SSL_CERT"])
def test_allowed_names_do_not_block(name: str) -> None:
    assert unsafe_env_names({name: "wert"}) == []


@pytest.mark.parametrize("name", ["ANTHROPIC_BASE_URL", "ANTHROPIC_", "ANTHROPIC_LOG", "ANTHROPIC_AWS_REGION", "HTTP_PROXY", "http_proxy",
                                  "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "SSL_CERT_FILE", "ssl_cert_file", "SSL_CERT_DIR",
                                  "REQUESTS_CA_BUNDLE", "curl_ca_bundle", "CURL_CA_BUNDLE", "SSLKEYLOGFILE", "sslkeylogfile", "OTEL_X", "OTEL_"])
def test_blocked_names_block_even_when_empty(name: str) -> None:
    assert unsafe_env_names({name: ""}) == [name]


@pytest.mark.parametrize("key,expected", [("a" * 20, True), ("a" * 256, True), ("a" * 19, False), ("a" * 257, False), ("", False),
                                          ("sk-ant-api03-A_b-0123456789", True), ("sk ant-0123456789abcdef", False),
                                          ("sk-ant-0123456789abcdef\n", False), ("sk-ant-ü-0123456789abcdef", False),
                                          ("sk-ant.0123456789abcdef", False), ("sk-ant-١-0123456789abcdef", False)])
def test_key_form(key: str, expected: bool) -> None:
    assert key_form_ok(key) is expected


# --- .env -----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("content,expected", [
    ("ANTHROPIC_API_KEY=abc", True), ("export ANTHROPIC_API_KEY=abc", True), ("export\tANTHROPIC_API_KEY = 'abc'", True),
    ('  ANTHROPIC_API_KEY="abc"  ', True), ("X=1\r\nANTHROPIC_API_KEY=abc\r\n", True), ("﻿ANTHROPIC_API_KEY=abc", True),
    ("anthropic_api_key=abc", True), ("ANTHROPIC_API_KEY='  x '", True),
    ("", False), ("ANTHROPIC_API_KEY=", False), ('ANTHROPIC_API_KEY=""', False), ("ANTHROPIC_API_KEY=''  ", False),
    ("# ANTHROPIC_API_KEY=abc", False), ("ANTHROPIC_API_KEY_2=abc", False), ("MY_ANTHROPIC_API_KEY=abc", False),
    ("ANTHROPIC_MODEL=abc", False), ("FINNHUB_API_KEY=abc", False),
])
def test_dotenv_has_key(tmp_path: Path, content: str, expected: bool) -> None:
    path = tmp_path / ".env"
    path.write_bytes(content.encode("utf-8"))
    assert dotenv_has_key(path) is expected


def test_dotenv_missing_is_false_but_unreadable_is_none(tmp_path: Path) -> None:
    assert dotenv_has_key(tmp_path / ".env") is False
    (tmp_path / ".env").mkdir()
    assert dotenv_has_key(tmp_path / ".env") is None
    broken = tmp_path / "b" / ".env"
    broken.parent.mkdir()
    broken.write_bytes(b"\xff\xfe\x00ANTHROPIC_API_KEY=abc\xff")
    assert dotenv_has_key(broken) is None  # nicht als UTF-8 lesbar: nicht prüfbar, fail closed


# --- Arbeitsstand ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("result,expected", [((0, ""), True), ((0, " M a.py\n"), False), ((0, "?? b\n"), False), ((1, ""), False),
                                             ((128, ""), False), ((0, "\n"), True)])
def test_git_status_clean_results(tmp_path: Path, result: tuple[int, str], expected: bool) -> None:
    assert git_status_clean(tmp_path, lambda args, cwd, env: result) is expected


@pytest.mark.parametrize("exc", [FileNotFoundError("git"), PermissionError("git"), TimeoutError(), subprocess.TimeoutExpired("git", 1), OSError("x")])
def test_git_status_clean_fails_closed_when_git_cannot_run(tmp_path: Path, exc: Exception) -> None:
    def runner(args, cwd, env):
        raise exc

    assert git_status_clean(tmp_path, runner) is False


def test_git_status_clean_with_real_git_counts_untracked_but_not_ignored(tmp_path: Path) -> None:
    git = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True,  # noqa: E731
                                    env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"})
    git("init", "-q")
    assert git_status_clean(tmp_path) is True
    (tmp_path / ".gitignore").write_text("ign.txt\n", encoding="utf-8")
    assert git_status_clean(tmp_path) is False  # .gitignore selbst ist untracked
    git("add", ".gitignore")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x")
    assert git_status_clean(tmp_path) is True
    (tmp_path / "ign.txt").write_text("x", encoding="utf-8")
    assert git_status_clean(tmp_path) is True  # ignorierte Dateien zählen nicht
    (tmp_path / "neu.txt").write_text("x", encoding="utf-8")
    assert git_status_clean(tmp_path) is False  # untracked zählt


def test_git_status_clean_without_a_repo_is_false(tmp_path: Path) -> None:
    assert git_status_clean(tmp_path / "gibt-es-nicht") is False


# --- SDK-Client mit festem Ziel -------------------------------------------------------------------------------------------


@pytest.fixture
def fake_anthropic(monkeypatch):
    calls: dict[str, dict] = {}
    module = ModuleType("anthropic")
    module.Timeout = lambda **kw: SimpleNamespace(kind="timeout", **kw)
    module.DefaultHttpxClient = lambda **kw: calls.__setitem__("http", kw) or SimpleNamespace(kind="http", **kw)
    module.Anthropic = lambda **kw: calls.__setitem__("client", kw) or SimpleNamespace(kind="client", **kw)
    monkeypatch.setitem(sys.modules, "anthropic", module)
    return calls


def test_the_sdk_client_has_a_fixed_target_no_environment_trust_and_the_given_key(fake_anthropic, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://umgeleitet.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    client = model_client.make_sdk_client("k" * 24)
    kwargs = fake_anthropic["client"]
    assert kwargs["base_url"] == model_client.API_BASE_URL == "https://api.anthropic.com"
    assert kwargs["api_key"] == "k" * 24 and kwargs["max_retries"] == 2 and kwargs["open_telemetry"] is False
    assert fake_anthropic["http"]["trust_env"] is False and kwargs["http_client"].kind == "http"
    assert kwargs["timeout"].read == 60.0 and fake_anthropic["http"]["timeout"].read == 60.0  # bisheriger Timeout, an beiden Stellen
    assert client.kind == "client"


def test_the_real_sdk_accepts_the_arguments_used_for_the_client() -> None:
    """Gegen das installierte SDK (kein Netz, kein Aufruf): Die Namen existieren, und `trust_env` kommt am Client an."""
    anthropic = pytest.importorskip("anthropic")
    assert {"base_url", "http_client", "open_telemetry", "timeout", "max_retries"} <= set(inspect.signature(anthropic.Anthropic).parameters)
    client = model_client.make_sdk_client("k" * 24)
    assert str(client.base_url).rstrip("/") == model_client.API_BASE_URL
    assert client._client.trust_env is False


# --- Absolute Pfade (L-80) ------------------------------------------------------------------------------------------------


def test_project_root_is_absolute_and_the_project_root() -> None:
    from scout_research.config import PROJECT_ROOT

    assert PROJECT_ROOT.is_absolute() and (PROJECT_ROOT / "pyproject.toml").is_file() and (PROJECT_ROOT / "src" / "scout_research").is_dir()


def test_settings_load_the_dotenv_of_the_project_root_not_the_one_of_the_working_directory(tmp_path: Path, monkeypatch) -> None:
    from pydantic import ValidationError

    from scout_research.config import PROJECT_ROOT, Settings

    env_file = Settings.model_config["env_file"]
    assert Path(env_file).is_absolute() and Path(env_file) == PROJECT_ROOT / ".env"
    decoy = tmp_path / "anderswo"
    decoy.mkdir()
    (decoy / ".env").write_text("EDGAR_CONTACT_EMAIL=koeder@koeder.example\nEDGAR_APP_NAME=Koeder\n", encoding="utf-8")
    monkeypatch.chdir(decoy)
    for name in ("EDGAR_CONTACT_EMAIL", "EDGAR_APP_NAME"):
        monkeypatch.delenv(name, raising=False)
    try:
        settings = Settings()
    except ValidationError:
        return  # die Wurzel-.env fehlt (z. B. Sauberlauf): auch recht, der Köder wurde nicht geladen
    assert settings.edgar_contact_email != "koeder@koeder.example" and settings.edgar_app_name != "Koeder"


def test_the_default_cache_path_is_absolute_in_the_project_root() -> None:
    from scout_research.config import PROJECT_ROOT
    from scout_research.data.cache import SqliteCache

    default = Path(inspect.signature(SqliteCache.__init__).parameters["db_path"].default)
    assert default.is_absolute() and default.parent == PROJECT_ROOT


def test_the_guard_module_stays_free_of_the_sdk() -> None:
    assert "import anthropic" not in inspect.getsource(live_guard)


# --- Runde 2 (Review) -----------------------------------------------------------------------------------------------------


def test_the_real_sdk_client_has_no_proxy_mounts_and_does_not_follow_redirects(monkeypatch) -> None:
    """H1, N3: Das SDK hängt aus `get_environment_proxies()` (urllib.getproxies, unter macOS auch Systemeinstellungen) Proxy-Transporte
    an, solange kein eigener Transport übergeben ist, auch bei `trust_env=False`. Ein Proxy aus der Umgebung darf nie wirken."""
    anthropic = pytest.importorskip("anthropic")
    import anthropic._base_client as base
    import httpx2
    import urllib.request

    proxies = {"https://": "http://proxy.invalid:1", "http://": "http://proxy.invalid:1", "all://": "http://proxy.invalid:1"}
    monkeypatch.setattr(base, "get_environment_proxies", lambda: dict(proxies))
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://proxy.invalid:1"})
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    client = model_client.make_sdk_client("k" * 24)
    http = client._client
    assert http._mounts == {} and type(http._transport) is httpx2.HTTPTransport
    assert type(http._transport._pool).__name__ == "ConnectionPool"  # kein Proxy-Pool
    assert http.follow_redirects is False and http.trust_env is False
    assert str(client.base_url).rstrip("/") == model_client.API_BASE_URL
    assert http._transport_for_url(httpx2.URL("https://api.anthropic.com/v1/messages")) is http._transport


def test_the_sdk_client_gets_its_own_transport_and_no_redirects_in_the_fake(fake_anthropic) -> None:
    model_client.make_sdk_client("k" * 24)
    http = fake_anthropic["http"]
    assert http["follow_redirects"] is False and http["transport"] is not None and http["trust_env"] is False


def test_git_status_clean_without_runner_passes_only_a_minimal_environment_to_subprocess(tmp_path: Path, monkeypatch) -> None:
    """M1: Der echte Standardweg (kein Runner) ruft `subprocess.run` mit `env=` aus PATH/HOME/LANG, ohne Key und Kontaktadresse."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-PROCESS-0123456789abcdef")
    monkeypatch.setenv("EDGAR_CONTACT_EMAIL", "kontakt@geheim.example")
    monkeypatch.setenv("FINNHUB_API_KEY", "FINN-0123456789")
    calls: list[dict] = []

    def spy(args, **kwargs):
        calls.append({"args": list(args), **kwargs})
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(live_guard.subprocess, "run", spy)
    assert git_status_clean(tmp_path) is True
    assert [c["args"][1] for c in calls] == ["status", "ls-files"]
    for call in calls:
        assert "env" in call and set(call["env"]) <= {"PATH", "HOME", "LANG"}
        flat = " ".join(map(str, call["env"].values()))
        assert "PROCESS" not in flat and "geheim" not in flat and "FINN" not in flat


@pytest.mark.parametrize("listing,expected", [("H a.py\nH b.py\n", True), ("", True), ("S a.py\n", False), ("H a\nS b\n", False),
                                              ("h a.py\n", False), ("s a.py\n", False), ("? x\n", True), ("K a.py\n", True)])
def test_git_status_clean_checks_ls_files_for_hidden_changes(tmp_path: Path, listing: str, expected: bool) -> None:
    def runner(args, cwd, env):
        return (0, listing) if args[1] == "ls-files" else (0, "")

    assert git_status_clean(tmp_path, runner) is expected


def test_git_status_clean_fails_closed_when_ls_files_fails(tmp_path: Path) -> None:
    assert git_status_clean(tmp_path, lambda args, cwd, env: (1, "") if args[1] == "ls-files" else (0, "")) is False


def test_git_status_clean_with_real_git_sees_skip_worktree_and_assume_unchanged(tmp_path: Path) -> None:
    """N5. Grenze: ein globaler `core.excludesFile` des Nutzers bleibt unberücksichtigt (steht im Docstring)."""
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    git = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True, env=env)  # noqa: E731
    git("init", "-q")
    (tmp_path / "a.txt").write_text("1", encoding="utf-8")
    (tmp_path / "b.txt").write_text("1", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x")
    assert git_status_clean(tmp_path) is True
    git("update-index", "--skip-worktree", "a.txt")
    (tmp_path / "a.txt").write_text("2", encoding="utf-8")
    assert subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True, env=env).stdout == ""  # `status` sieht nichts
    assert git_status_clean(tmp_path) is False
    git("update-index", "--no-skip-worktree", "a.txt")
    git("checkout", "--", "a.txt")
    assert git_status_clean(tmp_path) is True
    git("update-index", "--assume-unchanged", "b.txt")
    assert git_status_clean(tmp_path) is False


@pytest.mark.parametrize("content,expected", [
    ("'ANTHROPIC_API_KEY'=abc", True), ('"ANTHROPIC_API_KEY"=abc', True), ('ANTHROPIC_API_KEY="zeile1\nzeile2"', True),
    ('X="a\nb"\nANTHROPIC_API_KEY="abc"', True), ('X="a\nANTHROPIC_API_KEY=abc\nb"', True),
    ("anthropic_api_key = abc", True), ("export 'anthropic_api_key'=abc", True), ('ANTHROPIC_API_KEY=""', False),
    ("ANTHROPIC_API_KEY", False), ("ANTHROPIC_API_KEY=  # nur Kommentar", True),
])
def test_dotenv_has_key_uses_the_parser_of_the_settings_too(tmp_path: Path, content: str, expected: bool) -> None:
    """N1: `dotenv_values` (derselbe Parser wie pydantic-settings) und die Zeilenregel; ein Treffer einer der beiden zählt."""
    path = tmp_path / ".env"
    path.write_text(content, encoding="utf-8")
    assert dotenv_has_key(path) is expected


def test_estimate_cost_reads_the_dotenv_of_the_project_root_not_of_the_working_directory(tmp_path: Path, monkeypatch) -> None:
    """N7 (Teil): `scripts/estimate_cost.py` lädt die .env über `PROJECT_ROOT`, nicht relativ zum Arbeitsverzeichnis."""
    import importlib.util

    from scout_research.config import PROJECT_ROOT

    spec = importlib.util.spec_from_file_location("estimate_cost_n7", PROJECT_ROOT / "scripts" / "estimate_cost.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert Path(module.Knobs.model_config["env_file"]) == PROJECT_ROOT / ".env"
    decoy = tmp_path / "anderswo"
    decoy.mkdir()
    (decoy / ".env").write_text("BUDGET_RUN_USD=7.25\n", encoding="utf-8")
    monkeypatch.chdir(decoy)
    monkeypatch.delenv("BUDGET_RUN_USD", raising=False)
    assert module.Knobs().budget_run_usd != 7.25


def test_no_direct_dotenv_import_in_src_eval_scripts() -> None:
    """Architektur: `dotenv` ist keine deklarierte Abhängigkeit (nur über pydantic-settings da); kein direkter Import."""
    import ast

    from scout_research.config import PROJECT_ROOT

    offenders = []
    for folder in ("src", "eval", "scripts"):
        for path in sorted((PROJECT_ROOT / folder).rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else []
                if any(n == "dotenv" or n.startswith("dotenv.") for n in names):
                    offenders.append(f"{path.relative_to(PROJECT_ROOT)}:{node.lineno}")
    assert offenders == []
