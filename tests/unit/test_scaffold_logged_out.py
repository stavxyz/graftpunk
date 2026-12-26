"""What ``gp plugin new`` says about logged-out answers: a note per stub, and
the digest's summary lines after the scaffold is written."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest
import typer

from graftpunk.cli.observe_commands import observe_app
from graftpunk.cli.scaffold_commands import plugin_app
from graftpunk.devtools.scaffold.policy import GP_FILL_MARKER
from graftpunk.devtools.scaffold.render import ScaffoldSpec, render
from graftpunk.devtools.scaffold.selection import CommandSelection
from graftpunk.har.digest import DigestSource, RunDigest, digest
from graftpunk.har.logged_out import describe_summary, run_facts
from graftpunk.observe.probe import write_logged_out
from tests.unit.cli_harness import strip_ansi
from tests.unit.probe_har import write_probe_run
from tests.unit.probe_site import ProbeSite, run_probe
from tests.unit.test_scaffold_cli import runner


def _probe(run_dir: Path, site: ProbeSite) -> None:
    result = run_probe(run_dir, site)
    write_logged_out(run_dir, result.entries, run_facts(result.outcomes))


@pytest.fixture
def probed(tmp_path: Path, probe_site: ProbeSite) -> Path:
    run_dir = write_probe_run(tmp_path)
    _probe(run_dir, probe_site)
    return run_dir


def _digest(run_dir: Path) -> RunDigest:
    return digest(DigestSource.from_run_dir(run_dir, session="myshop", run_id=run_dir.name))


# A default render stops at twelve stubs, so the rows these tests read are named.
_COMMANDS = tuple(
    CommandSelection(name, method, template, operation)
    for name, method, template, operation in (
        ("api_me", "GET", "/api/me", ""),
        ("viewer", "POST", "/graphql", "Viewer"),
        ("cart", "POST", "/graphql", "Cart"),
        ("print_1", "GET", "/print/1", ""),
        ("account", "GET", "/account", ""),
        ("orders", "GET", "/orders", ""),
        ("api_catalog", "GET", "/api/catalog", ""),
        ("promo", "GET", "/promo", ""),
        ("api_big", "GET", "/api/big", ""),
        ("api_export", "GET", "/api/export", ""),
        ("api_slow_down", "GET", "/api/slow-down", ""),
    )
)


def _module(run_dir: Path) -> str:
    spec = ScaffoldSpec(
        name="myshop",
        mode="new_project",
        backend="nodriver",
        base_url="https://myshop.example",
        digest=_digest(run_dir),
        commands=_COMMANDS,
    )
    return render(spec)["src/graftpunk_myshop/plugin.py"]


def _stub(text: str, name: str) -> str:
    start = text.index(f"    def {name}(")
    end = text.find("    @command", start)
    return text[start:] if end == -1 else text[start:end]


def _flat(stub: str) -> str:
    """*stub* on one line with comment markers removed, so a wrapped note reads whole."""
    return " ".join(" ".join(re.sub(r"(?m)^\s*#\s*", "", stub).split()).split())


def _note(run_dir: Path, name: str) -> str:
    return _flat(_stub(_module(run_dir), name))


def _edit_entry(run_dir: Path, key: str, **changes: object) -> None:
    """Hand-edit the logged-out.json entry of *key*."""
    path = run_dir / "logged-out.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    (matched,) = [entry for entry in doc["entries"] if entry["endpoint_key"] == key]
    matched.update(changes)
    path.write_text(json.dumps(doc), encoding="utf-8")


def test_a_caught_endpoint_needs_no_check(probed: Path) -> None:
    stub = _note(probed, "api_me")
    assert (
        "Logged out, this endpoint answered HTTP 401: request_json raises SessionRejectedError "
        "then, so it needs no session check of its own (gp observe probe)."
    ) in stub
    assert "GP-FILL: logged out" not in stub


def test_a_login_form_caught_by_request_json_says_so(tmp_path: Path, probe_site: ProbeSite) -> None:
    run_dir = write_probe_run(tmp_path)
    _as_json(run_dir, "/account")
    _probe(run_dir, probe_site)
    assert "answered a login form: request_json raises SessionRejectedError" in _note(
        run_dir, "account"
    )


def _as_json(run_dir: Path, url_path: str) -> None:
    """Make the recorded answer of *url_path* JSON, so its stub calls request_json."""
    har_path = run_dir / "network.har"
    har = json.loads(har_path.read_text(encoding="utf-8"))
    (entry,) = [e for e in har["log"]["entries"] if e["request"]["url"].endswith(url_path)]
    body = json.dumps({"orders": [{"id": "o1"}]}).ljust(120)
    entry["response"]["headers"] = [{"name": "Content-Type", "value": "application/json"}]
    entry["response"]["content"] = {
        "mimeType": "application/json",
        "text": body,
        "size": len(body),
    }
    har_path.write_text(json.dumps(har), encoding="utf-8")


def test_an_auth_path_login_page_names_unexpected_response_error(
    tmp_path: Path, probe_site: ProbeSite
) -> None:
    run_dir = write_probe_run(tmp_path)
    _as_json(run_dir, "/orders")
    _probe(run_dir, probe_site)
    stub = _note(run_dir, "orders")
    assert (
        f"{GP_FILL_MARKER}: logged out, this endpoint ends on an auth path, /sso/start, with a "
        "page that holds no password form, so request_json raises UnexpectedResponseError there, "
        "not SessionRejectedError; catch it and raise SessionRejectedError(...) for a dead session."
    ) in stub


def test_an_auth_path_note_without_a_location_names_no_path(
    tmp_path: Path, probe_site: ProbeSite
) -> None:
    run_dir = write_probe_run(tmp_path)
    _as_json(run_dir, "/orders")
    _probe(run_dir, probe_site)
    _edit_entry(run_dir, "GET /orders", location=None)
    assert "ends on an auth path with a page" in _note(run_dir, "orders")


@pytest.mark.parametrize("name", ["orders", "account"])
def test_a_login_page_on_a_text_stub_is_returned(probed: Path, name: str) -> None:
    stub = _note(probed, name)
    assert "return ctx.request_text(" in stub
    assert (
        f"{GP_FILL_MARKER}: logged out, this endpoint answers a login page, and request_text "
        "decides by status alone, so it returns that page on a dead session; check the text and "
        "raise SessionRejectedError(...)."
    ) in stub


def test_empty_data_writes_the_check_out(probed: Path) -> None:
    stub = _note(probed, "viewer")
    assert (
        f"{GP_FILL_MARKER}: logged out, this endpoint answers 200 with data.viewer, data.orders "
        "empty, which no status check sees; check it, for example: "
        'if not body["data"]["viewer"]: raise SessionRejectedError(...)'
    ) in stub


def test_empty_data_with_no_stored_path_names_no_key(probed: Path) -> None:
    _edit_entry(probed, "POST /graphql (Viewer)", emptied_paths=[])
    stub = _note(probed, "viewer")
    assert "answers 200 with 2 unnamed field(s) empty" in stub
    assert "for example: check the field that is empty logged out" in stub


def test_graphql_errors_get_their_check(probed: Path) -> None:
    stub = _note(probed, "cart")
    assert (
        f"{GP_FILL_MARKER}: logged out, this operation answers with GraphQL errors and no data, "
        "which request_json returns as JSON; check it, for example: "
        'if body.get("errors") and body.get("data") is None: raise SessionRejectedError(...)'
    ) in stub


def test_html_on_a_text_stub_says_status_will_not_catch_it(probed: Path) -> None:
    stub = _note(probed, "api_export")
    assert "return ctx.request_text(" in stub
    assert "status alone will not catch a dead session here" in stub


def test_html_on_a_json_stub_names_unexpected_response_error(probed: Path) -> None:
    stub = _note(probed, "print_1")
    assert "is not a login form, so request_json raises UnexpectedResponseError" in stub


def test_a_public_endpoint_says_so(probed: Path) -> None:
    assert "it is public and cannot tell a dead session" in _note(probed, "api_catalog")


@pytest.mark.parametrize("name", ["promo", "api_slow_down", "api_big"])
def test_a_class_without_advice_writes_no_note(probed: Path, name: str) -> None:
    assert "logged out" not in _note(probed, name).lower()


def test_an_unprobed_run_renders_as_before(tmp_path: Path) -> None:
    run_dir = write_probe_run(tmp_path)
    assert "gp observe probe" not in _module(run_dir)


def test_the_module_still_compiles(probed: Path) -> None:
    compile(_module(probed), "plugin.py", "exec")


def test_hostile_names_from_the_file_stay_inside_comments(
    tmp_path: Path, probe_site: ProbeSite
) -> None:
    run_dir = write_probe_run(tmp_path)
    _as_json(run_dir, "/orders")
    _probe(run_dir, probe_site)
    before = ast.dump(ast.parse(_module(run_dir)))
    hostile = 'data.x"]\r\n"""\nimport os\u2028\x00\x85'
    _edit_entry(run_dir, "POST /graphql (Viewer)", emptied_paths=[hostile])
    _edit_entry(
        run_dir,
        "GET /orders",
        location={"scheme": "https", "host": "myshop.example", "path": f"/sso/{hostile}"},
    )
    module = _module(run_dir)
    compile(module, "plugin.py", "exec")
    assert ast.dump(ast.parse(module)) == before
    assert not {"\x00", "\u2028", "\x85", "\r"} & set(module)


def _build_app() -> typer.Typer:
    app = typer.Typer()
    app.add_typer(plugin_app)
    app.add_typer(observe_app)
    return app


def _run(monkeypatch: pytest.MonkeyPatch, run_dir: Path, *args: str) -> str:
    monkeypatch.setattr("graftpunk.cli.observe_commands.OBSERVE_BASE_DIR", run_dir.parent.parent)
    result = runner.invoke(_build_app(), list(args))
    assert result.exit_code == 0, result.output
    return strip_ansi(result.output)


def _plugin_new(monkeypatch: pytest.MonkeyPatch, run_dir: Path, out: Path) -> str:
    return _run(
        monkeypatch,
        run_dir,
        "plugin",
        "new",
        "myshop",
        "--from-run",
        "myshop",
        "--dir",
        str(out),
    )


def test_plugin_new_prints_the_summary_lines(
    probed: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = _plugin_new(monkeypatch, probed, tmp_path / "out")
    summary = _digest(probed).logged_out_summary
    assert summary is not None
    lines = output.splitlines()
    for line in describe_summary(summary):
        assert line in lines
    fixtures = next(i for i, line in enumerate(lines) if line.startswith("Next:"))
    assert lines.index(describe_summary(summary)[0]) < fixtures


def test_the_digest_and_plugin_new_print_the_same_suggested_check(
    probed: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def suggested(text: str) -> str:
        return next(
            line.strip(" -") for line in text.splitlines() if "suggested session check:" in line
        )

    digest_output = _run(monkeypatch, probed, "observe", "digest", "myshop")
    plugin_new_output = _plugin_new(monkeypatch, probed, tmp_path / "out")
    assert suggested(digest_output) == suggested(plugin_new_output)


def test_an_ignored_file_prints_its_line_on_plugin_new(
    probed: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (probed / "logged-out.json").write_text("{cut")
    output = _plugin_new(monkeypatch, probed, tmp_path / "out")
    ignored = _digest(probed).logged_out_ignored
    assert ignored is not None
    assert ignored.line in output.splitlines()


def test_plugin_new_on_an_unprobed_run_says_nothing_about_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir = write_probe_run(tmp_path)
    output = _plugin_new(monkeypatch, run_dir, tmp_path / "out")
    assert "logged out" not in output
    assert "suggested session check" not in output
