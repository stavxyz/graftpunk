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
from graftpunk.devtools.scaffold.render import ScaffoldSpec, render, render_command
from graftpunk.devtools.scaffold.selection import CommandSelection, planned_commands
from graftpunk.har.digest import DigestSource, RunDigest, digest
from graftpunk.har.logged_out import describe_summary, run_facts
from graftpunk.observe.probe import write_logged_out
from tests.unit.cli_harness import strip_ansi
from tests.unit.probe_har import CUSTOM_HEADER, write_probe_run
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
    _edit_entry(probed, "GET /api/me", withheld_headers=[])
    stub = _note(probed, "api_me")
    assert (
        "Logged out, this endpoint answered HTTP 401: request_json raises SessionRejectedError "
        "then, so it needs no session check of its own (gp observe probe)."
    ) in stub
    assert "GP-FILL: logged out" not in stub


_WITHHELD = (
    "The probe did not send {}, which the recording did, so {} may be for the missing "
    "header rather than the missing session"
)


@pytest.mark.parametrize(
    ("names", "unnamed", "shown"),
    [
        (["X-Api-Key"], 0, "X-Api-Key"),
        ([], 1, "a header whose name is not shown"),
        (["X-Api-Key"], 1, "X-Api-Key and a header whose name is not shown"),
        (["X-Api-Key"], 2, "X-Api-Key and 2 headers whose names are not shown"),
        (
            [f"X-Part-{c}" for c in "ABCDEFG"],
            0,
            "X-Part-A, X-Part-B, X-Part-C, X-Part-D, X-Part-E, 2 more",
        ),
    ],
)
def test_a_refusal_names_the_headers_the_probe_left_out(
    probed: Path, names: list[str], unnamed: int, shown: str
) -> None:
    for key in ("GET /api/me", "GET /print/1", "GET /api/export"):
        _edit_entry(probed, key, withheld_headers=names, withheld_unnamed=unnamed)
    me = _note(probed, "api_me")
    assert "answered HTTP 401: request_json raises SessionRejectedError then" in me
    assert "needs no session check" not in me
    assert _WITHHELD.format(shown, "the refusal") in me
    # A page answered with a 200 refused nothing.
    for name in ("print_1", "api_export"):
        assert _WITHHELD.format(shown, "this answer") in _note(probed, name)


def test_other_answers_say_nothing_of_a_withheld_header(probed: Path) -> None:
    for name in ("viewer", "cart", "account", "orders", "api_catalog"):
        assert "did not send" not in _note(probed, name)


def test_the_recordings_custom_headers_are_the_withheld_ones(probed: Path) -> None:
    doc = json.loads((probed / "logged-out.json").read_text(encoding="utf-8"))
    (me,) = [e for e in doc["entries"] if e["endpoint_key"] == "GET /api/me"]
    # The recording also sent a Cookie, an Authorization, a Referer, and an Origin.
    assert me["withheld_headers"] == [CUSTOM_HEADER]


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


def test_an_auth_path_note_names_where_the_chain_ended(
    tmp_path: Path, probe_site: ProbeSite
) -> None:
    run_dir = write_probe_run(tmp_path)
    _as_json(run_dir, "/orders")
    _probe(run_dir, probe_site)
    location = {"scheme": "https", "host": "myshop.example", "path": "/welcome"}
    _edit_entry(run_dir, "GET /orders", location=location)
    stub = _note(run_dir, "orders")
    assert "ends on an auth path, /sso/start, with a page" in stub and "/welcome" not in stub


def test_an_auth_path_note_without_a_final_path_names_none(
    tmp_path: Path, probe_site: ProbeSite
) -> None:
    run_dir = write_probe_run(tmp_path)
    _as_json(run_dir, "/orders")
    _probe(run_dir, probe_site)
    _edit_entry(run_dir, "GET /orders", final_path="")
    assert "ends on an auth path with a page" in _note(run_dir, "orders")


@pytest.mark.parametrize(("probe_class", "signal"), [("other", None), ("login_page", "auth_path")])
def test_a_form_the_recorded_page_holds_too_is_said(
    tmp_path: Path, probe_site: ProbeSite, probe_class: str, signal: str | None
) -> None:
    run_dir = write_probe_run(tmp_path)
    _as_json(run_dir, "/orders")
    _probe(run_dir, probe_site)
    _edit_entry(
        run_dir,
        "GET /orders",
        **{"class": probe_class},
        login_signal=signal,
        holds_login_form=True,
        recorded_media_type="text/html",
    )
    stub = _note(run_dir, "orders")
    assert (
        "Logged out, this endpoint answered a login form: request_json raises "
        "SessionRejectedError then (gp observe probe). The page recorded logged in holds a login "
        "form too, so request_json raises it on that page as well."
    ) in stub
    assert "holds no password form" not in stub and "needs no session check" not in stub


@pytest.mark.parametrize("name", ["orders", "account"])
def test_a_login_page_on_a_text_stub_is_returned(probed: Path, name: str) -> None:
    stub = _note(probed, name)
    assert "return ctx.request_text(" in stub
    assert (
        f"{GP_FILL_MARKER}: logged out, this endpoint answers a login page, and request_text "
        "decides by status alone, so it returns that page on a dead session; check the text and "
        "raise SessionRejectedError(...)."
    ) in stub


def _condition(note: str) -> str:
    """The condition of the check the note suggests."""
    match = re.search(r"if (not body.*?): raise SessionRejectedError", note)
    assert match
    return match.group(1)


def test_empty_data_writes_the_check_out(probed: Path) -> None:
    stub = _note(probed, "viewer")
    assert (
        f"{GP_FILL_MARKER}: logged out, this endpoint answers 200 with data.viewer, data.orders "
        "empty, which no status check sees; check it, for example: "
        'if not body["data"].get("viewer"): raise SessionRejectedError(...)'
    ) in stub


@pytest.mark.parametrize(
    ("body", "dead"),
    [
        ({"data": {}}, True),
        ({"data": {"viewer": None}}, True),
        ({"data": {"viewer": {"id": "u1"}}}, False),
    ],
)
def test_the_suggested_condition_reads_a_dead_body(probed: Path, body: dict, dead: bool) -> None:
    assert bool(eval(_condition(_note(probed, "viewer")), {"body": body})) is dead  # noqa: S307 - the generator's own expression


def test_a_single_key_path_is_read_with_get(probed: Path) -> None:
    _edit_entry(probed, "POST /graphql (Viewer)", emptied_paths=["user"])
    condition = _condition(_note(probed, "viewer"))
    assert condition == 'not body.get("user")'
    assert eval(condition, {"body": {}})  # noqa: S307 - the generator's own expression


def test_empty_data_on_a_text_stub_parses_first(probed: Path) -> None:
    _edit_entry(
        probed,
        "GET /orders",
        **{"class": "empty_data"},
        login_signal=None,
        final_status=200,
        emptied_paths=["data.viewer"],
        emptied_check="empty",
        emptied_count=1,
    )
    stub = _note(probed, "orders")
    assert "return ctx.request_text(" in stub
    assert (
        f"{GP_FILL_MARKER}: logged out, this endpoint answers 200 with data.viewer empty, which "
        "request_text returns as text, deciding by status alone; parse what it returns and check "
        'it, for example: body = json.loads(text), then if not body["data"].get("viewer"): raise '
        "SessionRejectedError(...)"
    ) in stub


def test_graphql_error_on_a_text_stub_parses_first(probed: Path) -> None:
    _edit_entry(
        probed, "GET /orders", **{"class": "graphql_error"}, login_signal=None, final_status=200
    )
    stub = _note(probed, "orders")
    assert "request_json" not in stub
    assert (
        f"{GP_FILL_MARKER}: logged out, this endpoint answers with errors and no data, "
        "which request_text returns as text, deciding by status alone; parse what it returns and "
        'check it, for example: body = json.loads(text), then if body.get("errors") and '
        'body.get("data") is None: raise SessionRejectedError(...)'
    ) in stub


@pytest.mark.parametrize(
    ("key", "name", "probe_class"),
    [
        ("POST /graphql (Viewer)", "viewer", "empty_data"),
        ("POST /graphql (Cart)", "cart", "graphql_error"),
        ("GET /api/catalog", "api_catalog", "same_as_logged_in"),
        ("GET /api/export", "api_export", "html_for_non_html"),
        ("GET /print/1", "print_1", "html_for_non_html"),
        ("GET /orders", "orders", "login_page"),
    ],
)
def test_a_status_error_answer_writes_no_note(
    probed: Path, key: str, name: str, probe_class: str
) -> None:
    signal = "auth_path" if probe_class == "login_page" else None
    _edit_entry(probed, key, **{"class": probe_class}, login_signal=signal, final_status=400)
    assert "logged out" not in _note(probed, name).lower()


def test_add_command_stubs_carry_the_note(probed: Path) -> None:
    d = _digest(probed)
    (command,) = planned_commands(d, (CommandSelection("api_me", "GET", "/api/me", ""),))
    rendered = render_command(command, d, "https://myshop.example")
    assert "answered HTTP 401: request_json raises" in _flat("\n".join(rendered.lines))


def test_empty_data_with_no_stored_path_names_no_key(probed: Path) -> None:
    _edit_entry(probed, "POST /graphql (Viewer)", emptied_paths=[], emptied_lists=[])
    stub = _note(probed, "viewer")
    assert "answers 200 with 2 unnamed field(s) empty" in stub
    assert (
        "which no status check sees; check the field that is empty logged out, unless it is a "
        "list, which may also be empty with a live session"
    ) in stub
    assert "for example" not in stub


def test_empty_data_with_no_stored_path_on_a_text_stub(probed: Path) -> None:
    _edit_entry(
        probed,
        "GET /orders",
        **{"class": "empty_data"},
        login_signal=None,
        final_status=200,
        emptied_count=1,
    )
    stub = _note(probed, "orders")
    assert (
        "parse what it returns (body = json.loads(text)) and check the field that is empty "
        "logged out, unless it is a list"
    ) in stub


def test_graphql_errors_get_their_check(probed: Path) -> None:
    stub = _note(probed, "cart")
    assert (
        f"{GP_FILL_MARKER}: logged out, this operation answers with GraphQL errors and no data, "
        "which request_json returns as JSON; check it, for example: "
        'if body.get("errors") and body.get("data") is None: raise SessionRejectedError(...)'
    ) in stub


def test_errors_of_an_endpoint_that_is_not_graphql_are_not_called_graphql(probed: Path) -> None:
    _edit_entry(probed, "GET /api/catalog", **{"class": "graphql_error"})
    stub = _note(probed, "api_catalog")
    assert (
        "logged out, this endpoint answers with errors and no data, which request_json returns "
        "as JSON; check it"
    ) in stub
    assert "GraphQL" not in stub


def test_graphql_errors_on_a_text_stub_keep_the_name(probed: Path) -> None:
    _edit_entry(
        probed,
        "GET /orders",
        **{"class": "graphql_error"},
        login_signal=None,
        final_status=200,
        graphql=True,
    )
    assert "this endpoint answers with GraphQL errors and no data" in _note(probed, "orders")


def test_html_on_a_text_stub_says_status_will_not_catch_it(probed: Path) -> None:
    stub = _note(probed, "api_export")
    assert "return ctx.request_text(" in stub
    assert "status alone will not catch a dead session here" in stub


def test_html_on_a_json_stub_names_unexpected_response_error(probed: Path) -> None:
    stub = _note(probed, "print_1")
    assert "is not a login form, so request_json raises UnexpectedResponseError" in stub


def test_a_public_endpoint_says_so(probed: Path) -> None:
    assert (
        "Logged out, this endpoint answers the same shape as logged in, so its shape cannot tell "
        "a dead session; it may be public, or a value in it may differ (gp observe probe)."
    ) in _note(probed, "api_catalog")


@pytest.mark.parametrize("name", ["promo", "api_slow_down", "api_big"])
def test_a_class_without_advice_writes_no_note(probed: Path, name: str) -> None:
    assert "logged out" not in _note(probed, name).lower()


def test_an_unprobed_run_renders_as_before(tmp_path: Path) -> None:
    run_dir = write_probe_run(tmp_path)
    module = _module(run_dir)
    assert "gp observe probe" not in module
    assert "logged out" not in module.lower()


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
        final_path=f"/sso/{hostile}",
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


@pytest.mark.parametrize("text", ["{cut", '{"schema": 99}'])
@pytest.mark.parametrize("flag", ["--json", "--endpoints-json"])
def test_an_ignored_file_is_said_on_stderr_beside_json(
    probed: Path, monkeypatch: pytest.MonkeyPatch, flag: str, text: str
) -> None:
    monkeypatch.setattr("graftpunk.cli.observe_commands.OBSERVE_BASE_DIR", probed.parent.parent)
    path = probed / "logged-out.json"
    args = ["observe", "digest", "myshop", flag]
    known = runner.invoke(_build_app(), args)
    assert "logged-out.json" not in known.stderr
    path.write_text(text)
    ignored = runner.invoke(_build_app(), args)
    line = _digest(probed).logged_out_ignored
    assert line is not None
    assert strip_ansi(ignored.stderr).splitlines() == [line.line]
    path.unlink()
    without = json.loads(runner.invoke(_build_app(), args).stdout)
    printed = json.loads(ignored.stdout)
    # --json names the file it was given; the run itself reads as an unprobed one.
    printed["source"].pop("logged_out", None)
    assert printed == without


def test_an_ignored_file_is_said_on_stderr_by_add_command(
    probed: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    _plugin_new(monkeypatch, probed, out)
    (probed / "logged-out.json").write_text("{cut")
    (project,) = [path.parent for path in out.rglob("pyproject.toml")]
    args = ["plugin", "add-command", "myshop", "--from-run", "myshop", "--dir", str(project)]
    result = runner.invoke(_build_app(), [*args, "--command", "again=GET /api/me"])
    assert result.exit_code == 0, result.output
    line = _digest(probed).logged_out_ignored
    assert line is not None
    assert line.line in strip_ansi(result.stderr).splitlines()
    assert line.line not in strip_ansi(result.stdout)


def test_plugin_new_on_an_unprobed_run_says_nothing_about_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir = write_probe_run(tmp_path)
    output = _plugin_new(monkeypatch, run_dir, tmp_path / "out")
    assert "logged out" not in output
    assert "suggested session check" not in output


@pytest.mark.parametrize(
    ("lists", "said"),
    [
        (
            ["data.orders"],
            "an empty list at data.orders. The list may also be empty with a live session, so it "
            "cannot tell a dead session",
        ),
        (
            [f"data.rows{letter}" for letter in "ABCDEF"],
            "empty lists at data.rowsA, data.rowsB, data.rowsC, data.rowsD, data.rowsE, 1 more. "
            "The lists may also be empty with a live session, so they cannot tell a dead session",
        ),
    ],
)
@pytest.mark.parametrize(
    ("key", "name"), [("POST /graphql (Viewer)", "viewer"), ("GET /orders", "orders")]
)
def test_emptied_lists_alone_write_no_check(
    probed: Path, key: str, name: str, lists: list[str], said: str
) -> None:
    _edit_entry(
        probed,
        key,
        **{"class": "empty_data"},
        login_signal=None,
        final_status=200,
        emptied_paths=[],
        emptied_lists=lists,
        emptied_count=len(lists),
    )
    stub = _note(probed, name)
    assert f"Logged out, this endpoint answers 200 with {said} (gp observe probe)." in stub
    assert "raise SessionRejectedError" not in stub


def test_an_emptied_field_without_a_name_beside_a_list_is_still_checked(probed: Path) -> None:
    _edit_entry(
        probed,
        "POST /graphql (Viewer)",
        emptied_paths=[],
        emptied_check=None,
        emptied_lists=["data.orders"],
        emptied_count=2,
    )
    stub = _note(probed, "viewer")
    assert "data.orders, 1 more empty, which no status check sees; check the field" in stub
    assert "cannot tell a dead session" not in stub


def test_an_empty_data_note_names_at_most_five_fields(probed: Path) -> None:
    names = [f"data.field{letter}" for letter in "ABCDEFG"]
    _edit_entry(
        probed, "POST /graphql (Viewer)", emptied_paths=names, emptied_lists=[], emptied_count=9
    )
    stub = _note(probed, "viewer")
    assert (
        "answers 200 with data.fieldA, data.fieldB, data.fieldC, data.fieldD, data.fieldE, 4 more "
        "empty, which"
    ) in stub


_NO_BASELINE = (
    "The run holds no answer from this endpoint known to come from a live session, so a live "
    "session may be answered the same way."
)


def test_a_note_without_a_baseline_says_so(probed: Path) -> None:
    assert _NO_BASELINE not in _note(probed, "api_me")
    _edit_entry(probed, "GET /api/me", recorded_status=None, recorded_media_type="")
    stub = _note(probed, "api_me")
    assert "Logged out, this endpoint answered HTTP 401" in stub and _NO_BASELINE in stub
    _edit_entry(probed, "GET /promo", recorded_status=None, recorded_media_type="")
    assert _NO_BASELINE not in _note(probed, "promo")
