"""gp observe probe (logged-out probe spec, 2026-11-27)."""

from __future__ import annotations

import json
import stat
from collections.abc import Callable
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from graftpunk.cli.observe_commands import observe_app
from tests.unit.probe_har import (
    DELETE_ITEM,
    JWT,
    LOGOUT,
    ME,
    ORDERS,
    SESSION_VALUE,
    write_probe_run,
)
from tests.unit.probe_site import ProbeSite

runner = CliRunner()


def _build_app() -> typer.Typer:
    app = typer.Typer()
    app.add_typer(observe_app)
    return app


def _patch_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_site: ProbeSite) -> None:
    monkeypatch.setattr("graftpunk.cli.observe_commands.OBSERVE_BASE_DIR", tmp_path)
    monkeypatch.setattr("graftpunk.observe.probe.default_session", probe_site.session)
    monkeypatch.delenv("GRAFTPUNK_SESSION", raising=False)


@pytest.fixture
def probe_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_site: ProbeSite) -> Path:
    _patch_env(tmp_path, monkeypatch, probe_site)
    return write_probe_run(tmp_path)


def _invoke(*args: str, input: str | None = None):
    return runner.invoke(_build_app(), ["observe", "probe", "myshop", *args], input=input)


def _edit_har(run_dir: Path, edit: Callable[[list[dict]], list[dict]]) -> None:
    path = run_dir / "network.har"
    har = json.loads(path.read_text())
    har["log"]["entries"] = edit(har["log"]["entries"])
    path.write_text(json.dumps(har))


def test_dry_run_prints_the_plan_and_sends_nothing(probe_env, probe_site) -> None:
    result = _invoke("--dry-run")
    assert result.exit_code == 0, result.output
    assert "host: myshop.example" in result.output
    assert "requests: 14, one at a time" in result.output
    assert "No cookies or credentials are sent." in result.output
    assert probe_site.received == []
    assert not (probe_env / "logged-out.json").exists()


def test_yes_probes_writes_the_file_and_prints_the_summary(probe_env, probe_site) -> None:
    result = _invoke("--yes", "--delay", "0")
    assert result.exit_code == 0, result.output
    assert (probe_env / "logged-out.json").is_file()
    assert "Written: " in result.output
    assert "suggested session check: GET /api/me, rejected" in result.output
    assert "probed logged out: " in result.output
    assert SESSION_VALUE not in result.output and JWT not in result.output


def test_n_at_the_prompt_sends_nothing(probe_env, probe_site) -> None:
    result = _invoke("--delay", "0", input="n\n")
    assert result.exit_code == 1
    assert "Send these requests?" in result.output
    assert probe_site.received == [] and not (probe_env / "logged-out.json").exists()


def test_y_at_the_prompt_probes(probe_env, probe_site) -> None:
    assert _invoke("--delay", "0", input="y\n").exit_code == 0
    assert probe_site.received


def test_limit_caps_the_requests(probe_env, probe_site) -> None:
    assert _invoke("--yes", "--delay", "0", "--limit", "2").exit_code == 0
    assert [r.path for r in probe_site.received] == ["/api/me", "/graphql"]
    entries = json.loads((probe_env / "logged-out.json").read_text())["entries"]
    assert sum(e["not_probed"] == "over_limit" for e in entries) == 12


def test_the_group_session_option_names_the_run(probe_env, probe_site) -> None:
    result = runner.invoke(
        _build_app(), ["observe", "--session", "myshop", "--no-session", "probe", "--dry-run"]
    )
    assert result.exit_code == 0, result.output


def test_an_unreadable_run_is_a_one_line_refusal(probe_env, probe_site) -> None:
    def edit(entries: list[dict]) -> list[dict]:
        entries[ORDERS]["response"]["content"] = {
            "mimeType": "text/html",
            "_bodyFile": "bodies/gone.html",
        }
        return entries

    _edit_har(probe_env, edit)
    result = _invoke("--yes")
    assert result.exit_code == 1
    assert "Could not read the run: cannot read bodies/gone.html" in result.output
    assert probe_site.received == []


def test_a_missing_user_agent_is_a_refusal(probe_env, probe_site) -> None:
    def edit(entries: list[dict]) -> list[dict]:
        headers = entries[ME]["request"]["headers"]
        kept = [h for h in headers if h["name"].lower() != "user-agent"]
        entries[ME]["request"]["headers"] = kept
        return entries

    _edit_har(probe_env, edit)
    result = _invoke("--yes")
    assert result.exit_code == 1
    assert "holds no User-Agent" in result.output
    assert probe_site.received == []


def test_a_run_with_nothing_to_replay_writes_the_skips_without_asking(
    tmp_path, monkeypatch, probe_site
) -> None:
    _patch_env(tmp_path, monkeypatch, probe_site)
    run_dir = write_probe_run(tmp_path)
    _edit_har(run_dir, lambda entries: [entries[LOGOUT], entries[DELETE_ITEM]])
    result = _invoke()
    assert result.exit_code == 0, result.output
    assert probe_site.received == []
    written = json.loads((run_dir / "logged-out.json").read_text())["entries"]
    assert {e["not_probed"] for e in written} == {"logout_url", "method"}
    assert "Send these requests?" not in result.output
    assert "suggested session check: none" in result.output


def test_probing_again_replaces_the_file(probe_env, probe_site) -> None:
    assert _invoke("--yes", "--delay", "0", "--limit", "1").exit_code == 0
    assert _invoke("--yes", "--delay", "0").exit_code == 0
    path = probe_env / "logged-out.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not any(e["not_probed"] == "over_limit" for e in json.loads(path.read_text())["entries"])


def test_no_session_is_a_refusal(probe_env, probe_site) -> None:
    result = runner.invoke(_build_app(), ["observe", "--no-session", "probe", "--dry-run"])
    assert result.exit_code == 1
    assert "Session name required" in result.output


def test_a_run_with_no_recording_is_a_refusal(probe_env, probe_site) -> None:
    (probe_env / "network.har").unlink()
    result = _invoke("--yes")
    assert result.exit_code == 1
    assert "Could not read the recording: " in result.output
    assert probe_site.received == []


def test_a_written_file_the_digest_ignores_prints_why_in_place_of_the_summary(
    probe_env, probe_site, monkeypatch
) -> None:
    def write_garbage(run_dir: Path, entries: object, facts: object) -> Path:
        path = run_dir / "logged-out.json"
        path.write_text("not json")
        return path

    monkeypatch.setattr("graftpunk.observe.probe.write_logged_out", write_garbage)
    result = _invoke("--yes", "--delay", "0")
    assert result.exit_code == 0, result.output
    assert "logged-out.json is ignored" in result.output
    assert "suggested session check" not in result.output
