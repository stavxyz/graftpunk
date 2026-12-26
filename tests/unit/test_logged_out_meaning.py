"""What a probe says about ordinary sites, from the recording to the printed line:
each run here is one a site can give, and each statement about it must be true."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import requests

from graftpunk.devtools.scaffold.render import render_command
from graftpunk.devtools.scaffold.selection import CommandSelection, planned_commands
from graftpunk.exceptions import CommandError, SessionRejectedError
from graftpunk.har.digest import DigestSource, Endpoint, RunDigest, digest
from graftpunk.har.logged_out import (
    PROBE_CLASSES,
    ProbeClass,
    ProbeResponse,
    describe,
    describe_summary,
    run_facts,
)
from graftpunk.har.parser import parse_har_file
from graftpunk.har.paths import template_path
from graftpunk.har.probe_select import select
from graftpunk.observe.probe import finish, write_logged_out
from graftpunk.plugins.site_requests import SiteRequests
from tests.unit.probe_site import ProbeSite, run_probe

_SITE = "https://myshop.example"
_JSON = "application/json"
_HTML = "text/html"
_FORM = '<form><input name="u"><input type="password" name="p"></form>'
_NONE_CHOSEN = "suggested session check: none chosen"


def _text(body: object) -> str:
    return body if isinstance(body, str) else json.dumps(body)


def _recorded(
    path: str,
    body: object,
    *,
    status: int = 200,
    media_type: str = _JSON,
    operation: str = "",
    method: str = "GET",
    data: object = None,
    captured: bool = True,
) -> dict:
    """One recorded exchange. *operation* makes it a GraphQL query of that name, *data*
    is its JSON body, and *captured* False leaves the answer's text out."""
    text = _text(body)
    request: dict = {
        "method": "POST" if operation else method,
        "url": f"{_SITE}{path}",
        "headers": [{"name": "User-Agent", "value": "Mozilla/5.0 (probe test)"}],
        "cookies": [],
        "queryString": [],
    }
    if operation:
        data = {"operationName": operation, "query": f"query {operation} {{ a }}"}
    if data is not None:
        request["postData"] = {"mimeType": _JSON, "text": json.dumps(data)}
    content = {"mimeType": media_type, "size": len(text)}
    if captured:
        content["text"] = text
    return {
        "startedDateTime": "2026-11-27T10:00:00.000Z",
        "time": 1,
        "request": request,
        "response": {
            "status": status,
            "statusText": "",
            "headers": [{"name": "Content-Type", "value": media_type}],
            "cookies": [],
            "content": content,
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
        # A login post is no command, so only what was probed has a stub.
        {e.key: _stub(d, e) for e, _ in rows if e.key in answers},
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


def _check(note: str) -> str | None:
    """The condition of the check a stub's note writes, None when it writes none."""
    match = re.search(r"for example: (?:.*?then )?if (.+?): raise SessionRejectedError", note)
    return match and match[1]


def _raises(condition: str, body: object) -> bool:
    return bool(eval(condition, {"body": body}))  # noqa: S307 - the generator's own expression


_USER = {"id": "u1"}
_ERRORS = {"errors": [{"message": "no"}]}

# The logged-in answer, the logged-out one, and the condition the stub writes.
_CHECKS: list[tuple[object, object, str | None]] = [
    ({"data": {"viewer": _USER}}, {"data": {"viewer": None}}, 'not body["data"].get("viewer")'),
    ({"data": {"viewer": _USER}}, {"data": {}}, 'not body.get("data")'),
    ({"data": {"viewer": _USER}}, {"data": None}, 'not body.get("data")'),
    ({"viewer": _USER}, {"viewer": []}, 'not body.get("viewer")'),
    ({"viewer": _USER}, {"viewer": {}}, 'not body.get("viewer")'),
    ({"name": "Ada"}, {"name": None}, 'not body.get("name")'),
    ({"cartCount": 0}, {"cartCount": None}, 'body.get("cartCount") is None'),
    ({"admin": False}, {"error": "login"}, 'body.get("admin") is None'),
    ({"total": 1.5}, {}, 'body.get("total") is None'),
    ({"orders": [_USER]}, {"orders": None}, 'body.get("orders") is None'),
    ({"data": {"orders": [1]}}, {"data": {"error": 1}}, 'body["data"].get("orders") is None'),
    ({"orders": [_USER]}, {"orders": []}, None),
    # No simple check tells these from a live answer.
    ({"cartCount": 0}, {"cartCount": []}, None),
    ({"orders": [_USER]}, {"orders": {}}, None),
    # The kind that tells most comes first, whatever the recorded order.
    (
        {"orders": [1], "admin": False, "count": 0, "name": "Ada", "user": _USER},
        {},
        'not body.get("user")',
    ),
    ({"orders": [1], "count": 0, "name": "Ada"}, {}, 'not body.get("name")'),
    ({"orders": [1], "count": 0}, {}, 'body.get("count") is None'),
    ({"count": 0, "orders": [1]}, {"count": []}, 'body.get("orders") is None'),
    ({"data": {"viewer": _USER}}, {**_ERRORS, "data": None}, "errors"),
    ({"data": {"viewer": _USER}, **_ERRORS}, _ERRORS, "errors"),
    # A live answer that is a list has no .get() to call.
    ([_USER], _ERRORS, None),
    ({**_ERRORS, "data": None}, _ERRORS, None),
]


@pytest.mark.parametrize("operation", ["", "Home"])
@pytest.mark.parametrize(("live", "dead", "written"), _CHECKS)
def test_every_check_passes_the_live_answer_and_raises_on_the_dead_one(
    tmp_path: Path, live: object, dead: object, written: str | None, operation: str
) -> None:
    key = "POST /graphql (Home)" if operation else "GET /api/home"
    path = "/graphql" if operation else "/api/home"
    said = _probe(tmp_path, [_recorded(path, live, operation=operation)], {key: _answer(dead)})
    condition = _check(said.notes[key])
    if written == "errors":
        written = 'body.get("errors") and body.get("data") is None'
    assert condition == written
    if condition is None:
        assert said.suggested == _NONE_CHOSEN
        return
    assert not _raises(condition, live)
    assert _raises(condition, dead)
    if not operation:
        assert said.suggested == _NONE_CHOSEN
    elif written.startswith("not "):
        assert said.suggested.endswith(" is not empty")
    elif "errors" in written:
        assert said.suggested.endswith(f"if {written}: raise SessionRejectedError(...)")
    else:
        assert said.suggested.endswith(" is not missing or null")


class _Fixed(requests.Session):
    """A session that answers every request with one response, and sends nothing."""

    def __init__(self, status: int, media_type: str, text: str) -> None:
        super().__init__()
        self._answer = (status, media_type, text)

    def request(self, method: str, url: str, **_kwargs: Any) -> requests.Response:  # ty: ignore[invalid-method-override]
        status, media_type, text = self._answer
        response = requests.Response()
        response.status_code = status
        response.headers["Content-Type"] = media_type
        response._content = text.encode("utf-8")
        response.url = url
        response.request = requests.Request(method, url).prepare()
        return response


def _request_json(status: int, media_type: str, text: str) -> object:
    session = _Fixed(status, media_type, text)
    return SiteRequests(session, "myshop", _SITE).json("GET", "/api/home")


_LIVE_BODIES = [live for live, _, _ in _CHECKS] + [')]}\',\n{"a": 1}', "{cut", ""]


@pytest.mark.parametrize("live", _LIVE_BODIES)
@pytest.mark.parametrize("dead", [_REJECTED, _answer(_FORM, media_type=_HTML)])
def test_a_request_json_suggestion_returns_the_live_answer_and_rejects_the_dead_one(
    tmp_path: Path, live: object, dead: ProbeResponse
) -> None:
    said = _probe(tmp_path, [_recorded("/api/home", live)], {"GET /api/home": dead})
    if isinstance(live, str):
        # What request_json cannot parse it raises on, with a live session too.
        assert said.suggested == _NONE_CHOSEN
        return
    assert "GET /api/home" in said.suggested and "request_json raises" in said.suggested
    assert _request_json(200, _JSON, _text(live)) == live
    with pytest.raises(SessionRejectedError):
        _request_json(dead.final_status, dead.media_type, dead.text)


def test_an_answer_whose_body_was_not_captured_is_not_suggested(tmp_path: Path) -> None:
    said = _probe(
        tmp_path,
        [
            _recorded("/graphql", {"data": 1}, operation="Home"),
            _recorded("/graphql", {"data": 1}, operation="Other", captured=False),
            _recorded("/graphql", "", operation="Other", status=304),
        ],
        {
            "POST /graphql (Home)": _answer({"data": 2}),
            "POST /graphql (Other)": _answer(_ERRORS),
        },
    )
    assert said.suggested == _NONE_CHOSEN


def _login(status: int = 200, path: str = "/api/login") -> dict:
    data = {"email": "ada@myshop.example", "password": "hunter2x"}
    return _recorded(path, {"ok": status < 400}, status=status, method="POST", data=data)


_ANON = _recorded("/api/me", {"user": None})
_ME = _recorded("/api/me", {"user": _USER})
_X = _recorded("/api/x", {"a": 1})
_NO_BASELINE = "The run holds no answer from this endpoint known to come from a live session"


def _me_line(tmp_path: Path, *recorded: dict) -> str:
    """What the digest says of GET /api/me when it answers ``{"user": null}``."""
    keys = {f"GET {r['request']['url'].removeprefix(_SITE)}" for r in recorded} & {
        "GET /api/me",
        "GET /api/x",
    }
    said = _probe(tmp_path, list(recorded), dict.fromkeys(keys, _answer({"user": None})))
    without = _NO_BASELINE in said.notes["GET /api/me"]
    line = said.lines["GET /api/me"]
    assert not (without and "empty_data" in line)
    return line.rpartition("application/json, ")[2]


@pytest.mark.parametrize("status", [400, 409])
def test_a_refused_password_post_after_the_login_changes_nothing(
    tmp_path: Path, status: int
) -> None:
    # A wrong confirm-password, and a double click on the login button.
    assert _me_line(tmp_path, _login(), _ME, _login(status), _X) == "empty_data (user)"
    assert _me_line(tmp_path / "click", _login(), _login(status), _ME) == "empty_data (user)"
    # Before any login there is no live session to keep.
    assert _me_line(tmp_path / "first", _login(status), _ANON) == "other"


def test_a_second_accepted_login_keeps_the_answers_of_the_first(tmp_path: Path) -> None:
    assert _me_line(tmp_path, _login(), _ME, _login(), _X) == "empty_data (user)"
    # The one after the last login is preferred.
    run = (_login(), _ANON, _login(), _ME)
    assert _me_line(tmp_path / "both", *run) == "empty_data (user)"


def test_a_note_without_a_live_answer_says_so(tmp_path: Path) -> None:
    said = _probe(tmp_path, [_ME, _login()], {"GET /api/me": _REJECTED})
    assert _NO_BASELINE in said.notes["GET /api/me"]


@pytest.mark.parametrize(
    "last",
    [
        _recorded("/api/me", {"user": _USER}, captured=False),
        _recorded("/api/me", "", captured=False),
        _recorded("/api/me", ""),
        _recorded("/api/me", "", status=204),
    ],
    ids=["not captured", "not captured, no size", "empty", "204"],
)
def test_a_last_recording_without_a_body_does_not_hide_an_earlier_one(
    tmp_path: Path, last: dict
) -> None:
    assert _me_line(tmp_path, _login(), _ME, last) == "empty_data (user)"


def test_a_row_with_no_body_at_all_is_compared_with_its_last_answer(tmp_path: Path) -> None:
    empty = [_recorded("/api/ping", "", status=status) for status in (200, 204)]
    said = _probe(tmp_path, [_login(), *empty], {"GET /api/ping": _REJECTED})
    assert _NO_BASELINE not in said.notes["GET /api/ping"]


def _mutation(name: str, kind: str = "mutation") -> dict:
    data = {"operationName": name, "query": f"{kind} {name} {{ a }}"}
    return _recorded("/graphql", {"data": {"a": True}}, method="POST", data=data)


@pytest.mark.parametrize(
    "logout",
    [
        _recorded("/api/session", {"ok": 1}, method="DELETE"),
        _recorded("/api/auth/token", {"ok": 1}, method="DELETE"),
        *(_mutation(name) for name in ("Logout", "LogoutUser", "SignOutAll", "log_off")),
        _recorded("/doLogout", "bye", media_type=_HTML),
        _recorded("/api/logout/all", {"ok": 1}, method="POST"),
        _recorded("/logout/everywhere", "bye", media_type=_HTML),
        _recorded("/logout/callback?state=1", "bye", media_type=_HTML),
        _recorded("/sso%2FsignOut/done", "bye", media_type=_HTML),
        _recorded("/account/sign-out/", "bye", media_type=_HTML),
        _recorded("/logout.php;v=2?a=1", "bye", media_type=_HTML),
        *(
            _recorded(f"/index.php?{query}", "bye", media_type=_HTML)
            for query in ("action=logout", "logout=1", "x=1&do=sign-off", "do=logOut", "%6Cogout")
        ),
    ],
    ids=lambda recorded: recorded["request"]["url"].removeprefix(_SITE),
)
def test_an_answer_after_a_logout_is_not_a_logged_in_one(tmp_path: Path, logout: dict) -> None:
    har = [_login(), _ME, logout, _ANON]
    assert _baseline(tmp_path, har) == {"user": _USER}


@pytest.mark.parametrize(
    "other",
    [
        _recorded("/help?returnUrl=/logout", {"a": 1}),
        _recorded("/help?next=%2Flogout%3Fa%3D1", {"a": 1}),
        _recorded("/collect?el=logout_button", {"a": 1}),
        _recorded("/collect;el=logout_button/all", {"a": 1}),
        _recorded("/api/cart/items/1", {"a": 1}, method="DELETE"),
        _mutation("LogoutStatus", "query"),
        _mutation("Blogout"),
        _mutation("UpdateLogoutUrl"),
    ],
    ids=lambda recorded: recorded["request"]["url"].removeprefix(_SITE),
)
def test_what_only_mentions_a_logout_ends_nothing(tmp_path: Path, other: dict) -> None:
    assert _baseline(tmp_path, [_login(), _ANON, other, _ME]) == {"user": _USER}


def _baseline(tmp_path: Path, recorded: list[dict]) -> object:
    """The logged-in answer GET /api/me is compared with."""
    path = tmp_path / "network.har"
    path.write_text(json.dumps({"log": {"version": "1.2", "entries": recorded}}))
    plan = select(digest(DigestSource.from_har(path)), parse_har_file(path).entries, set())
    (body,) = [i.recording.body for i in plan.items if i.recording.endpoint_key == "GET /api/me"]
    return body and json.loads(body)


def _probe_site(tmp_path: Path, site: ProbeSite, recorded: list[dict]) -> RunDigest:
    """The digest of a run of *recorded*, probed against the local site."""
    run_dir = tmp_path / "myshop" / "run-1"
    run_dir.mkdir(parents=True)
    har = {"log": {"version": "1.2", "entries": recorded}}
    (run_dir / "network.har").write_text(json.dumps(har), encoding="utf-8")
    result = run_probe(run_dir, site)
    write_logged_out(run_dir, result.entries, run_facts(result.outcomes))
    return digest(DigestSource.from_run_dir(run_dir, session="myshop", run_id="run-1"))


@pytest.mark.parametrize(
    "path", ["/members", "/loop", "/json-loop", "/to-action", "/to-plain-http"]
)
@pytest.mark.parametrize("media_type", [_JSON, "text/csv"])
def test_a_chain_that_does_not_end_is_no_page(
    tmp_path: Path, probe_site: ProbeSite, path: str, media_type: str
) -> None:
    d = _probe_site(tmp_path, probe_site, [_recorded(path, {"id": "u1"}, media_type=media_type)])
    (row,) = d.endpoints
    assert row.logged_out is not None and d.logged_out_summary is not None
    assert (row.logged_out.probe_class, row.logged_out.login_signal) == ("other", None)
    assert ", redirects did not end, other" in describe(row.logged_out)
    assert "logged out" not in _stub(d, row).lower()
    assert describe_summary(d.logged_out_summary)[1] == _NONE_CHOSEN


def test_the_line_of_a_chain_names_each_redirects_own_target(
    tmp_path: Path, probe_site: ProbeSite
) -> None:
    d = _probe_site(tmp_path, probe_site, [_recorded("/to-offsite-later", {"id": "u1"})])
    (row,) = d.endpoints
    assert row.logged_out is not None
    assert describe(row.logged_out) == (
        "logged out: 301 to /promo, then 302 to elsewhere.example, text/html, redirect_offsite"
    )


_ANSWERED: dict[str, tuple[ProbeClass, object]] = {
    # The class of each path's answer, and what the path is recorded with.
    "/api/me": ("rejected", {"id": "u1"}),
    "/download/1": ("rejected", {"id": "u1"}),
    "/account": ("login_page", {"id": "u1"}),
    "/orders": ("login_page", {"id": "u1"}),
    "/print/1": ("html_for_non_html", {"id": "u1"}),
    "/api/catalog": ("same_as_logged_in", {"items": [{"sku": "a1"}]}),
    "/api/emptied": ("empty_data", {"data": {"viewer": {"id": "u1"}}}),
    "/api/errors": ("graphql_error", {"data": {"viewer": {"id": "u1"}}}),
    "/api/gone": ("not_found", {"id": "u1"}),
    "/down": ("server_error", {"id": "u1"}),
    "/promo": ("redirect_offsite", {"id": "u1"}),
    "/to-offsite-later": ("redirect_offsite", {"id": "u1"}),
    "/gzip": ("other", {"id": "u1"}),
    "/loop": ("other", {"id": "u1"}),
    "/members": ("other", {"id": "u1"}),
    "/json-loop": ("other", {"id": "u1"}),
    # Last, because it ends the run.
    "/busy": ("rate_limited", {"id": "u1"}),
}


@pytest.mark.parametrize(
    ("call", "media_type"), [("request_json", _JSON), ("request_text", "text/csv")]
)
def test_a_note_names_what_the_request_call_raises_on_every_class(
    tmp_path: Path, probe_site: ProbeSite, call: str, media_type: str
) -> None:
    d = _probe_site(
        tmp_path,
        probe_site,
        [_recorded(path, live, media_type=media_type) for path, (_, live) in _ANSWERED.items()],
    )
    rows = {row.template: row for row in d.endpoints if row.logged_out is not None}
    classes = {path: row.logged_out.probe_class for path, row in rows.items() if row.logged_out}
    assert classes == {template_path(path)[0]: told for path, (told, _) in _ANSWERED.items()}
    assert set(classes.values()) == set(PROBE_CLASSES)
    site = SiteRequests(probe_site.session(), "myshop", _SITE)
    send = {"request_json": site.json, "request_text": site.text}[call]
    for path in _ANSWERED:
        stub = _stub(d, rows[template_path(path)[0]])
        assert f"ctx.{call}(" in stub
        raised = None
        try:
            send("GET", path)
        except (CommandError, requests.RequestException, AssertionError) as exc:
            # The site's session refuses another host with an AssertionError.
            raised = type(exc).__name__
        named = re.search(rf"{call} raises (\w+Error)", stub)
        if named:
            assert named[1] == raised, path
        elif "logged out" in stub.lower():
            assert raised is None, path
        else:
            assert raised != "SessionRejectedError", path
