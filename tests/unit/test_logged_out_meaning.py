"""What a probe says about ordinary sites, from the recording to the printed line:
each run here is one a site can give, and each statement about it must be true."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from graftpunk.devtools.scaffold.render import render_command
from graftpunk.devtools.scaffold.selection import CommandSelection, planned_commands
from graftpunk.har.digest import DigestSource, Endpoint, RunDigest, digest
from graftpunk.har.logged_out import ProbeResponse, describe, describe_summary
from graftpunk.har.parser import parse_har_file
from graftpunk.har.probe_select import select
from graftpunk.observe.probe import finish, write_logged_out

_SITE = "https://myshop.example"
_JSON = "application/json"
_HTML = "text/html"
_FORM = '<form><input name="u"><input type="password" name="p"></form>'
_NONE_CHOSEN = "suggested session check: none chosen; see the note on each endpoint"


def _text(body: object) -> str:
    return body if isinstance(body, str) else json.dumps(body)


def _recorded(
    path: str, body: object, *, status: int = 200, media_type: str = _JSON, operation: str = ""
) -> dict:
    text = _text(body)
    request: dict = {
        "method": "POST" if operation else "GET",
        "url": f"{_SITE}{path}",
        "headers": [{"name": "User-Agent", "value": "Mozilla/5.0 (probe test)"}],
        "cookies": [],
        "queryString": [],
    }
    if operation:
        query = {"operationName": operation, "query": f"query {operation} {{ a }}"}
        request["postData"] = {"mimeType": _JSON, "text": json.dumps(query)}
    return {
        "startedDateTime": "2026-11-27T10:00:00.000Z",
        "time": 1,
        "request": request,
        "response": {
            "status": status,
            "statusText": "",
            "headers": [{"name": "Content-Type", "value": media_type}],
            "cookies": [],
            "content": {"mimeType": media_type, "text": text, "size": len(text)},
        },
    }


def _answer(
    body: object, *, status: int = 200, media_type: str = _JSON, **kw: Any
) -> ProbeResponse:
    text = _text(body)
    values: dict[str, Any] = {
        "first_status": status,
        "first_location": "",
        "final_status": status,
        "final_url": f"{_SITE}/x",
        "media_type": media_type,
        "text": text,
        "body_length": len(text),
    }
    return ProbeResponse(**{**values, **kw})


_REJECTED = _answer({"error": "login"}, status=401)


@dataclass(frozen=True)
class _Said:
    lines: dict[str, str]
    summary: list[str]
    notes: dict[str, str]

    @property
    def suggested(self) -> str:
        return self.summary[1]


def _stub(d: RunDigest, row: Endpoint) -> str:
    """The generated stub of *row* on one line, its comments unwrapped."""
    selection = CommandSelection("row", row.methods[0], row.template, row.operation)
    (command,) = planned_commands(d, (selection,))
    stub = "\n".join(render_command(command, d, _SITE).lines)
    return " ".join(re.sub(r"(?m)^\s*#\s*", "", stub).split())


def _probe(tmp_path: Path, recorded: list[dict], answers: dict[str, ProbeResponse]) -> _Said:
    """What the digest and the stubs say when each endpoint key answers *answers*."""
    run_dir = tmp_path / "myshop" / "run-1"
    run_dir.mkdir(parents=True)
    har = {"log": {"version": "1.2", "entries": recorded}}
    (run_dir / "network.har").write_text(json.dumps(har), encoding="utf-8")

    def source() -> DigestSource:
        return DigestSource.from_run_dir(run_dir, session="myshop", run_id="run-1")

    plan = select(digest(source()), parse_har_file(source().har_path).entries, set())
    assert {i.recording.endpoint_key for i in plan.items} == set(answers)
    entries, facts = finish(plan, [answers[i.recording.endpoint_key] for i in plan.items])
    write_logged_out(run_dir, entries, facts)
    d = digest(source())
    assert d.logged_out_summary is not None
    rows = [(e, e.logged_out) for e in d.endpoints if e.logged_out is not None]
    return _Said(
        {e.key: describe(entry) for e, entry in rows},
        describe_summary(d.logged_out_summary),
        {e.key: _stub(d, e) for e, _ in rows},
    )


def test_a_refusal_before_the_login_does_not_hide_the_answer_after_it(tmp_path: Path) -> None:
    said = _probe(
        tmp_path,
        [_recorded("/api/me", {"error": "login"}, status=401), _recorded("/api/me", {"id": "u1"})],
        {"GET /api/me": _REJECTED},
    )
    assert said.suggested.startswith("suggested session check: GET /api/me, rejected: ")
    assert "live session" not in said.notes["GET /api/me"]


def test_an_answer_recorded_before_the_login_is_not_the_logged_in_one(tmp_path: Path) -> None:
    said = _probe(
        tmp_path,
        [_recorded("/api/me", {"user": None}), _recorded("/api/me", {"user": {"id": "u1"}})],
        {"GET /api/me": _answer({"user": None})},
    )
    assert said.lines["GET /api/me"].endswith("empty_data (user)")


def test_an_endpoint_a_live_session_is_refused_at_is_not_suggested(tmp_path: Path) -> None:
    said = _probe(
        tmp_path,
        [
            _recorded("/api/admin", {"e": 1}, status=403),
            _recorded("/api/me", {"id": "u1", "name": "Ada", "mail": "x"}),
        ],
        {"GET /api/admin": _answer({"e": 1}, status=403), "GET /api/me": _REJECTED},
    )
    assert said.suggested.startswith("suggested session check: GET /api/me, rejected: ")
    assert "a live session may be answered the same way" in said.notes["GET /api/admin"]


def test_a_page_request_json_cannot_read_is_not_suggested(tmp_path: Path) -> None:
    login = _answer(
        _FORM,
        media_type=_HTML,
        first_status=302,
        first_location=f"{_SITE}/login",
        final_url=f"{_SITE}/login",
    )
    said = _probe(
        tmp_path,
        [
            _recorded("/account", "<h1>Account</h1>", media_type=_HTML),
            _recorded("/api/big", {"rows": ["x" * 100]}),
        ],
        {"GET /account": login, "GET /api/big": _REJECTED},
    )
    assert said.suggested.startswith("suggested session check: GET /api/big, rejected: ")


def test_a_login_modal_on_every_page_tells_nothing(tmp_path: Path) -> None:
    said = _probe(
        tmp_path,
        [_recorded("/", f"<h1>Hi</h1>{_FORM}", media_type=_HTML)],
        {"GET /": _answer(f"<h1>Hi</h1>{_FORM}", media_type=_HTML)},
    )
    assert said.lines == {"GET /": "logged out: 200 text/html, other"}
    assert "logged out" not in said.notes["GET /"].lower()
    assert said.suggested == _NONE_CHOSEN


def test_a_list_that_comes_first_is_not_the_field_to_check(tmp_path: Path) -> None:
    home = {"data": {"orders": [{"id": "o1"}], "viewer": {"id": "u1"}}}
    said = _probe(
        tmp_path,
        [_recorded("/graphql", home, operation="Home")],
        {"POST /graphql (Home)": _answer({"data": {"orders": [], "viewer": None}})},
    )
    assert said.suggested.endswith("empty_data: check that data.viewer is not empty")
    assert 'if not body["data"].get("viewer"): raise' in said.notes["POST /graphql (Home)"]


def test_an_empty_list_alone_is_no_check(tmp_path: Path) -> None:
    orders = {"data": {"orders": [{"id": "o1"}]}}
    said = _probe(
        tmp_path,
        [_recorded("/graphql", orders, operation="Orders")],
        {"POST /graphql (Orders)": _answer({"data": {"orders": []}})},
    )
    assert said.suggested == _NONE_CHOSEN
    assert "may also be empty with a live session" in said.notes["POST /graphql (Orders)"]


def test_the_suggested_graphql_check_is_the_one_its_stub_writes(tmp_path: Path) -> None:
    viewer = {"data": {"viewer": {"id": "u1"}}}
    said = _probe(
        tmp_path,
        [_recorded("/graphql", viewer, operation="Viewer")],
        {"POST /graphql (Viewer)": _answer({"errors": [{"message": "no"}], "data": None})},
    )
    key, _, check = said.suggested.partition(", graphql_error: ")
    assert key == "suggested session check: POST /graphql (Viewer)"
    assert check in said.notes["POST /graphql (Viewer)"]


def test_a_wide_answer_names_five_fields(tmp_path: Path) -> None:
    places = ("home", "work", "billing", "ship")
    wide = {f"{place}{part}": "v" for place in places for part in ("Name", "Street", "City")}
    said = _probe(
        tmp_path,
        [_recorded("/api/profile", wide)],
        {"GET /api/profile": _answer({"error": "login"})},
    )
    named = "homeName, homeStreet, homeCity, workName, workStreet, 7 more"
    assert said.lines["GET /api/profile"].endswith(f"empty_data ({named})")
    assert f"answers 200 with {named} empty" in said.notes["GET /api/profile"]


def test_the_note_names_the_auth_path_the_chain_ended_on(tmp_path: Path) -> None:
    sso = _answer(
        "<p>go</p>",
        media_type=_HTML,
        first_status=302,
        first_location=f"{_SITE}/welcome",
        final_url=f"{_SITE}/login;jsessionid=AB12CD",
    )
    said = _probe(tmp_path, [_recorded("/api/acct", {"id": 1})], {"GET /api/acct": sso})
    assert "ends on an auth path, /login, with a page" in said.notes["GET /api/acct"]


def test_an_endpoint_recorded_with_no_body_is_not_suggested(tmp_path: Path) -> None:
    said = _probe(
        tmp_path,
        [_recorded("/api/ping", ""), _recorded("/api/me", {"id": 1})],
        {"GET /api/ping": _REJECTED, "GET /api/me": _REJECTED},
    )
    assert said.suggested.startswith("suggested session check: GET /api/me, rejected: ")
