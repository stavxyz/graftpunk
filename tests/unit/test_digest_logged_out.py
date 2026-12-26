"""How the digest states a run's logged-out answers: one line per probed endpoint,
a ``## Logged out`` section, ``--json``, and ``--endpoints-json``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from graftpunk.har.digest import DigestSource, RunDigest, digest
from graftpunk.har.logged_out import describe_summary, run_facts
from graftpunk.har.report import (
    endpoints_projection,
    render_endpoints_json,
    render_json,
    render_markdown,
)
from graftpunk.observe.probe import write_logged_out
from tests.unit.probe_har import ME, write_probe_run
from tests.unit.probe_site import ProbeSite, run_probe


def _digest(run_dir: Path) -> RunDigest:
    return digest(DigestSource.from_run_dir(run_dir, session="myshop", run_id="run-1"))


@pytest.fixture
def probed(tmp_path: Path, probe_site: ProbeSite) -> Path:
    run_dir = write_probe_run(tmp_path)
    result = run_probe(run_dir, probe_site)
    write_logged_out(run_dir, result.entries, run_facts(result.outcomes))
    return run_dir


def test_the_source_finds_the_file(probed: Path) -> None:
    source = DigestSource.from_run_dir(probed, session="myshop", run_id="run-1")
    assert source.logged_out == probed / "logged-out.json"


def test_a_file_resolving_outside_the_run_is_not_read(probed: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside-logged-out.json"
    outside.write_bytes((probed / "logged-out.json").read_bytes())
    (probed / "logged-out.json").unlink()
    (probed / "logged-out.json").symlink_to(outside)
    with capture_logs() as events:
        source = DigestSource.from_run_dir(probed, session="myshop", run_id="run-1")
    assert source.logged_out is None
    assert [e["event"] for e in events] == ["digest_logged_out_outside_run_dir"]
    text = render_markdown(_digest(probed))
    assert "- logged out:" not in text
    assert "## Logged out" not in text


def test_a_probed_endpoint_block_carries_its_line(probed: Path) -> None:
    text = render_markdown(_digest(probed))
    assert "- logged out: 401 application/json, rejected" in text
    assert "- logged out: 302 to /login, then 200 text/html, login_page (login_form)" in text
    assert "- logged out: 200 application/json, empty_data (data.viewer, data.orders)" in text
    assert "- logged out: not probed (secret_value)" in text


def test_the_line_sits_just_before_the_examples(probed: Path) -> None:
    lines = render_markdown(_digest(probed)).splitlines()
    at = lines.index("- logged out: 401 application/json, rejected")
    assert lines[at + 1].startswith("- examples: ")


def test_the_logged_out_section_prints_the_summary(probed: Path) -> None:
    d = _digest(probed)
    assert d.logged_out_summary is not None
    text = render_markdown(d)
    assert text.index("## Endpoints") < text.index("## Logged out")
    section = text[text.index("## Logged out") :]
    for line in describe_summary(d.logged_out_summary):
        assert f"- {line}" in section


def test_json_carries_the_entry_and_the_summary(probed: Path) -> None:
    rendered = json.loads(render_json(_digest(probed)))
    me = next(e for e in rendered["endpoints"] if e["template"] == "/api/me")
    assert me["logged_out"]["probe_class"] == "rejected"
    # GET /api/me may have been refused for the custom header the recording sent.
    suggested = rendered["logged_out_summary"]["suggested"]
    assert suggested["endpoint_key"] == "POST /graphql (Viewer)"
    assert "logged_out_ignored" not in rendered


def test_endpoints_json_carries_logged_out_on_probed_entries_only(probed: Path) -> None:
    projected = endpoints_projection(_digest(probed))
    me = next(e for e in projected["endpoints"] if e["template"] == "/api/me")
    assert me["logged_out"] == {
        "class": "rejected",
        "login_signal": None,
        "final_status": 401,
        "media_type": "application/json",
        "emptied_paths": [],
        "emptied_lists": [],
        "withheld_headers": ["X-Shop-Client"],
        "withheld_unnamed": 0,
    }
    viewer = next(e for e in projected["endpoints"] if e.get("operation") == "Viewer")
    assert viewer["logged_out"]["emptied_paths"] == ["data.viewer"]
    assert viewer["logged_out"]["emptied_lists"] == ["data.orders"]
    logout = next(e for e in projected["endpoints"] if e["template"] == "/logout")
    assert "logged_out" not in logout


def test_a_schema_1_run_stays_schema_1(tmp_path: Path, probe_site: ProbeSite) -> None:
    run_dir = write_probe_run(tmp_path)
    har_path = run_dir / "network.har"
    har = json.loads(har_path.read_text(encoding="utf-8"))
    har["log"]["entries"] = [
        entry for entry in har["log"]["entries"] if "graphql" not in entry["request"]["url"]
    ]
    har_path.write_text(json.dumps(har), encoding="utf-8")
    result = run_probe(run_dir, probe_site)
    write_logged_out(run_dir, result.entries, run_facts(result.outcomes))
    projected = endpoints_projection(_digest(run_dir))
    assert projected["schema"] == 1
    assert any("logged_out" in e for e in projected["endpoints"])


def test_a_newer_schema_is_ignored_with_one_line(probed: Path) -> None:
    path = probed / "logged-out.json"
    doc = json.loads(path.read_text())
    doc["schema"] = doc["schema"] + 1
    path.write_text(json.dumps(doc))
    d = _digest(probed)
    text = render_markdown(d)
    assert text.count("logged-out.json is ignored") == 1
    assert "- logged out:" not in text
    assert all(e.logged_out is None for e in d.endpoints)
    assert d.logged_out_summary is None
    assert "logged_out_ignored" not in json.loads(render_json(d))


def test_a_file_that_does_not_read_is_ignored(probed: Path) -> None:
    (probed / "logged-out.json").write_text("{cut")
    d = _digest(probed)
    text = render_markdown(d)
    assert text.count("logged-out.json is ignored: it cannot be read") == 1
    assert "- logged out:" not in text
    assert d.logged_out_summary is None


def test_a_source_naming_another_file_reads_that_file(probed: Path) -> None:
    other = (probed / "logged-out.json").rename(probed / "other.json")
    d = digest(DigestSource(har_path=probed / "network.har", logged_out=other))
    assert d.logged_out_summary is not None and d.logged_out_summary.counts["rejected"] == 2


def test_an_entry_whose_key_changed_still_joins_by_index(probed: Path) -> None:
    path = probed / "logged-out.json"
    doc = json.loads(path.read_text())
    for entry in doc["entries"]:
        if entry["entry_index"] == ME:
            entry["endpoint_key"] = "GET /api/me/old"
    path.write_text(json.dumps(doc))
    me = next(e for e in _digest(probed).endpoints if e.template == "/api/me")
    assert me.logged_out is not None and me.logged_out.endpoint_key == "GET /api/me/old"


def test_unjoined_entries_print_one_warning(probed: Path) -> None:
    path = probed / "logged-out.json"
    doc = json.loads(path.read_text())
    doc["entries"].append({**doc["entries"][0], "entry_index": 999, "endpoint_key": "GET /gone"})
    path.write_text(json.dumps(doc))
    text = render_markdown(_digest(probed))
    assert text.count("warning: 1 logged-out entry matches no endpoint of this digest") == 1


def test_family_rows_carry_no_logged_out(probed: Path) -> None:
    families = [e for e in _digest(probed).endpoints if e.family_members]
    assert families
    assert all(e.logged_out is None for e in families)


def test_removing_the_file_renders_the_run_as_before(tmp_path: Path, probe_site: ProbeSite) -> None:
    run_dir = write_probe_run(tmp_path)
    renderers = (render_markdown, render_json, render_endpoints_json)
    before = {f.__name__: f(_digest(run_dir)) for f in renderers}
    result = run_probe(run_dir, probe_site)
    write_logged_out(run_dir, result.entries, run_facts(result.outcomes)).unlink()
    assert {f.__name__: f(_digest(run_dir)) for f in renderers} == before
