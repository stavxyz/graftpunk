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
from graftpunk.devtools.probe_secrets import plan_for
from graftpunk.har.probe_select import describe_plan
from tests.unit.probe_har import (
    DELETE_ITEM,
    JWT,
    LOGOUT,
    ME,
    ORDERS,
    SESSION_VALUE,
    probe_digest,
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
    assert "requests: 14, one at a time" in result.output
    run_digest, entries = probe_digest(probe_env)
    assert result.output.splitlines() == describe_plan(plan_for(run_digest, entries))
    assert probe_site.received == []
    assert not (probe_env / "logged-out.json").exists()


def test_yes_probes_writes_the_file_and_prints_the_summary(probe_env, probe_site) -> None:
    result = _invoke("--yes", "--delay", "0")
    assert result.exit_code == 0, result.output
    assert (probe_env / "logged-out.json").is_file()
    assert "Written: " in result.output
    assert "suggested session check: POST /graphql (Viewer), empty_data" in result.output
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


def test_each_request_is_announced_as_it_is_sent(probe_env, probe_site) -> None:
    result = _invoke("--yes", "--delay", "0", "--limit", "2")
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    at = lines.index("[1/2] GET /api/me")
    assert lines[at + 1] == "[2/2] POST /graphql (Viewer)"
    assert lines[at + 2].startswith("Written: ")


def test_the_limit_option_says_it_counts_endpoints() -> None:
    group = typer.main.get_command(_build_app())
    probe = group.commands["observe"].commands["probe"]  # ty: ignore[unresolved-attribute]
    assert {p.name: p.help for p in probe.params}["limit"] == "Max endpoints to probe"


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
    assert "suggested session check: none chosen" in result.output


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


@pytest.mark.parametrize("value", ["nan", "inf", "1e300", "3601", "-1"])
def test_a_delay_outside_the_range_is_refused_before_anything_is_sent(
    probe_env, probe_site, value
) -> None:
    # --limit 1: with no refusal there is no second request to sleep before, so
    # the test fails at once instead of waiting an hour.
    result = _invoke("--yes", "--limit", "1", "--delay", value)
    assert result.exit_code == 2, result.output
    assert "between 0 and 3600" in result.output
    assert probe_site.received == []
    assert not (probe_env / "logged-out.json").exists()


@pytest.mark.parametrize("value", ["0", "-3"])
def test_a_limit_below_one_is_refused(probe_env, probe_site, value) -> None:
    result = _invoke("--yes", "--limit", value)
    assert result.exit_code == 2, result.output
    assert probe_site.received == []


def test_no_answer_at_the_prompt_sends_nothing(probe_env, probe_site) -> None:
    result = _invoke("--delay", "0", input="")
    assert result.exit_code == 1
    assert probe_site.received == []
    assert not (probe_env / "logged-out.json").exists()


def test_a_recorded_path_holding_markup_is_printed_as_recorded(probe_env, probe_site) -> None:
    def edit(entries: list[dict]) -> list[dict]:
        url = entries[ME]["request"]["url"]
        entries[ME]["request"]["url"] = url.replace("/api/me", "/api/[red]")
        return entries

    _edit_har(probe_env, edit)
    result = _invoke("--dry-run")
    assert result.exit_code == 0, result.output
    assert "GET /api/[red]" in result.output


def test_a_file_that_cannot_be_written_is_a_one_line_refusal(probe_env, probe_site) -> None:
    path = probe_env / "logged-out.json"
    path.mkdir()
    result = _invoke("--yes", "--delay", "0")
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert f"Could not write {path}: " in result.output
    assert "Written: " not in result.output


def test_ctrl_c_while_sending_leaves_the_previous_file(probe_env, probe_site, monkeypatch) -> None:
    path = probe_env / "logged-out.json"
    path.write_text("previous")

    def interrupted() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("graftpunk.observe.probe.default_session", interrupted)
    result = _invoke("--yes", "--delay", "0")
    assert result.exit_code == 130, result.output
    assert "Interrupted: nothing was written." in result.output
    assert path.read_text() == "previous"


def test_a_written_file_that_cannot_be_read_back_is_a_refusal(
    probe_env, probe_site, monkeypatch
) -> None:
    def write_nothing(run_dir: Path, entries: object, facts: object) -> Path:
        return run_dir / "logged-out.json"

    monkeypatch.setattr("graftpunk.observe.probe.write_logged_out", write_nothing)
    result = _invoke("--yes", "--delay", "0")
    assert result.exit_code == 1, result.output
    assert "could not be read back" in result.output
