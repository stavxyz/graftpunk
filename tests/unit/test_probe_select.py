"""Which recorded requests the logged-out probe replays without the session."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import pytest

from graftpunk.devtools.probe_secrets import plan_for, secret_values
from graftpunk.har import probe_select
from graftpunk.har.digest import RunDigest, flagged_values_of
from graftpunk.har.graphql import UNPARSED
from graftpunk.har.parser import HAREntry
from graftpunk.har.probe_select import (
    MissingUserAgentError,
    ProbePlan,
    describe_plan,
    describe_request,
    select,
)
from graftpunk.har.probe_url import UNSAFE_SEGMENTS, holds_a_jwt
from graftpunk.testing.recorded import RunUnreadableError
from tests.unit.probe_har import (
    ACCOUNT,
    ADD_TO_CART,
    AFTER,
    BIG,
    CART,
    CATALOG,
    CSRF_VALUE,
    CUSTOM_HEADER,
    DELETE_ITEM,
    DOWNLOAD,
    EXPORT,
    GET_MUTATION,
    HANGUP,
    JWT,
    LOGOUT,
    ME,
    MIXED,
    ORDERS,
    PATHS,
    PERSISTED_GET,
    PRINT,
    PROMO,
    SEARCH,
    SESSION_API,
    SESSION_VALUE,
    SLOW_DOWN,
    TOKEN_CHECK,
    UNSUBSCRIBE,
    VIEWER,
    WISHLIST,
    probe_digest,
    write_probe_run,
)

Run = tuple[RunDigest, list[HAREntry]]


@pytest.fixture
def run(tmp_path: Path) -> Run:
    return probe_digest(write_probe_run(tmp_path))


def _edit_har(run_dir: Path, index: int, edit) -> None:
    path = run_dir / "network.har"
    har = json.loads(path.read_text(encoding="utf-8"))
    edit(har["log"]["entries"][index])
    path.write_text(json.dumps(har), encoding="utf-8")


def _reasons(plan: ProbePlan) -> dict[int | None, str]:
    return {s.recording.entry_index: s.reason for s in plan.skipped}


def test_every_recorded_request_is_a_row(run: Run) -> None:
    d, _ = run
    indices = {e.fixture_entry_index for e in d.endpoints if not e.family_members}
    assert (
        set(PATHS) <= indices
    )  # if this fails, change the entry in probe_har.py, not this assertion


def test_the_session_cookie_value_is_known(run: Run) -> None:
    d, entries = run
    assert flagged_values_of(d, entries)["sid"] == frozenset({SESSION_VALUE})
    assert {SESSION_VALUE, CSRF_VALUE} <= secret_values(d, entries)


def test_the_plan_replays_exactly_the_safe_rows(run: Run) -> None:
    d, entries = run
    plan = select(d, entries, secret_values(d, entries))
    assert [i.recording.entry_index for i in plan.items] == [
        ME,
        VIEWER,
        CART,
        PRINT,
        DOWNLOAD,
        ACCOUNT,
        ORDERS,
        CATALOG,
        PROMO,
        HANGUP,
        BIG,
        EXPORT,
        SLOW_DOWN,
        AFTER,
    ]
    assert plan.host == "myshop.example"
    assert plan.scope_root == "myshop.example"


def test_each_skip_has_its_reason(run: Run) -> None:
    d, entries = run
    plan = select(d, entries, secret_values(d, entries))
    assert _reasons(plan) == {
        ADD_TO_CART: "not_a_query",
        MIXED: "not_a_query",
        WISHLIST: "persisted_query",
        DELETE_ITEM: "method",
        LOGOUT: "logout_url",
        SEARCH: "secret_value",
        # The run also sends this token as Authorization, so it is a recorded secret.
        TOKEN_CHECK: "secret_value",
        UNSUBSCRIBE: "unsafe_segment",
        SESSION_API: "auth_url",
        GET_MUTATION: "not_a_query",
        PERSISTED_GET: "persisted_query",
    }


def test_plan_for_is_secret_values_then_select(run: Run) -> None:
    d, entries = run
    assert plan_for(d, entries) == select(d, entries, secret_values(d, entries))
    assert plan_for(d, entries, limit=2) == select(d, entries, secret_values(d, entries), limit=2)


def test_without_the_secret_values_the_search_row_falls_to_the_jwt_rule_only(run: Run) -> None:
    # The session value in SEARCH's query is caught only through secret_values.
    d, entries = run
    reasons = _reasons(select(d, entries, set()))
    assert SEARCH not in reasons
    assert reasons[TOKEN_CHECK] == "jwt"


def test_a_secret_in_a_percent_encoded_path_segment_is_caught(run: Run) -> None:
    d, entries = run
    assert _reasons(select(d, entries, {"1"}))[PRINT] == "secret_value"
    entries = list(entries)
    request = replace(entries[CATALOG].request, url="https://myshop.example/api/a%2Db")
    entries[CATALOG] = replace(entries[CATALOG], request=request)
    assert _reasons(select(d, entries, {"a-b"}))[CATALOG] == "secret_value"


def test_a_secret_in_a_matrix_parameter_is_caught(run: Run) -> None:
    d, entries = run
    entries = list(entries)
    url = f"https://myshop.example/api/catalog;jsessionid={SESSION_VALUE}"
    entries[CATALOG] = replace(entries[CATALOG], request=replace(entries[CATALOG].request, url=url))
    assert _reasons(select(d, entries, {SESSION_VALUE}))[CATALOG] == "secret_value"


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("/api/catalog/Delete;v=2", "unsafe_segment"),
        ("/api/%6Cogout", "logout_url"),
        ("/api/%6Cogin", "auth_url"),
    ],
)
def test_an_encoded_or_parameterised_action_path_is_skipped(
    run: Run, path: str, reason: str
) -> None:
    d, entries = run
    entries = list(entries)
    url = f"https://myshop.example{path}"
    entries[CATALOG] = replace(entries[CATALOG], request=replace(entries[CATALOG].request, url=url))
    assert _reasons(select(d, entries, set()))[CATALOG] == reason


def _with_url(entries: list[HAREntry], index: int, url: str) -> list[HAREntry]:
    entries = list(entries)
    entries[index] = replace(entries[index], request=replace(entries[index].request, url=url))
    return entries


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("?query=red%20shoes", "unparsed_document"),
        ("?query=query%20Q%20%7B%20a%20%7D&extensions=%7B%22persistedQuery%22%3A%7B%7D%7D", None),
        ("?extensions=%7B%22persistedQuery%22%3A%7B%7D%7D", "persisted_query"),
        ("?extensions=%7B%22other%22%3A1%7D", "persisted_query"),
        ("?extensions=not-json", "persisted_query"),
    ],
)
def test_a_get_on_a_graphql_path_is_read_as_graphql(
    run: Run, query: str, reason: str | None
) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"https://myshop.example/api/GraphQL{query}")
    assert _reasons(select(d, entries, set())).get(CATALOG) == reason


_VIEWER_ARGUMENTS = "query=" + quote("query Q { a }")
_DROP_BODY = quote(json.dumps({"query": "mutation Drop { drop }"}))


@pytest.mark.parametrize(
    ("tail", "reason"),
    [
        *(
            (f"/graphql{tail}", "persisted_query")
            for tail in (
                *("?documentId=77", "?doc_id=77", "?query_hash=ab12", "?id=77", "?page=1"),
                *("/a1b2c3/CreateTweet", "/a1b2c3/CreateTweet?variables=%7B%7D", "/a1b2c3"),
                *("?variables=%7B%22id%22%3A1%7D", "?%64oc_id=77"),
                "?body=" + quote(json.dumps({"extensions": {"persistedQuery": {}}})),
            )
        ),
        ("/graphql", None),
        ("/graphql/", None),
        (f"/graphql?{_VIEWER_ARGUMENTS}&documentId=77", None),
        ("/graphql?document=" + quote("query Q { a }"), None),
        ("/graphql?body=" + quote(json.dumps({"query": "query Q { a }"})), None),
        ("/graphql?doc=red", "unparsed_document"),
        ("/graphql?body=red", "unparsed_document"),
        *(
            (f"{path}?{query}", "not_a_query")
            for path in ("/graphql", "/a")
            for query in (
                *(f"{name}={quote('mutation Drop { drop }')}" for name in ("document", "Doc")),
                f"body={_DROP_BODY}",
                f"body={quote(_DROP_BODY)}",
                f"body={quote(json.dumps([{'query': 'query Q { a }'}]))}",
            )
        ),
        *((f"/a?{name}=red", None) for name in ("doc", "document", "body", "doc_id", "id")),
    ],
)
def test_a_get_is_sent_only_with_a_query_document_in_its_url(
    run: Run, tail: str, reason: str | None
) -> None:
    assert _reason_for(run, tail) == reason


@pytest.mark.parametrize("tail", ["/graphql?opname=Viewer", "/graphql/Viewer"])
def test_a_posts_document_is_in_its_body_whatever_its_url_adds(run: Run, tail: str) -> None:
    d, entries = run
    entries = _with_url(entries, VIEWER, f"{_SITE}{tail}")
    assert VIEWER not in _reasons(select(d, entries, set()))


def test_an_unparsed_query_parameter_off_a_graphql_path_is_a_search_term(run: Run) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, "https://myshop.example/api/catalog?query=red%20shoes")
    plan = select(d, entries, set())
    assert CATALOG not in _reasons(plan)
    assert CATALOG in [i.recording.entry_index for i in plan.items]


@pytest.mark.parametrize(
    "path", ["/api/catalog/delete.json", "/api/catalog%2Fdelete", "/api/catalog%2FRemove.v2;x=1"]
)
def test_an_action_hidden_by_an_extension_or_an_encoded_slash_is_skipped(
    run: Run, path: str
) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"https://myshop.example{path}")
    assert _reasons(select(d, entries, set()))[CATALOG] == "unsafe_segment"


def test_a_segment_that_only_contains_an_action_word_is_replayed(run: Run) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, "https://myshop.example/api/deleted-items")
    assert CATALOG not in _reasons(select(d, entries, set()))


_QUERY = {"operationName": "Viewer", "query": "query Viewer { viewer { id } }"}


@pytest.mark.parametrize(
    ("batch", "reason"),
    [
        ([_QUERY, {"operationName": "Drop", "query": "mutation Drop { drop }"}], "not_a_query"),
        (
            [
                _QUERY,
                {
                    "operationName": "Wishlist",
                    "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "d" * 64}},
                },
            ],
            "persisted_query",
        ),
        ([_QUERY, {"operationName": "Odd", "query": {"not": "a string"}}], "unparsed_document"),
    ],
)
def test_a_batch_is_judged_by_every_element(run: Run, batch: list, reason: str) -> None:
    d, entries = run
    entries = list(entries)
    request = replace(entries[VIEWER].request, post_data=json.dumps(batch))
    entries[VIEWER] = replace(entries[VIEWER], request=request)
    assert _reasons(select(d, entries, set()))[VIEWER] == reason


def test_a_negative_limit_is_refused(run: Run) -> None:
    d, entries = run
    with pytest.raises(ValueError, match="limit must be 0 or more"):
        select(d, entries, set(), limit=-1)
    assert select(d, entries, set(), limit=0).items == ()


def test_a_jwt_in_a_path_segment_is_caught(run: Run) -> None:
    d, entries = run
    entries = list(entries)
    request = replace(entries[CATALOG].request, url=f"https://myshop.example/api/{JWT}")
    entries[CATALOG] = replace(entries[CATALOG], request=request)
    assert _reasons(select(d, entries, set()))[CATALOG] == "jwt"


def test_a_login_flow_row_is_skipped(run: Run) -> None:
    d, entries = run
    d = replace(
        d,
        endpoints=tuple(
            replace(e, login_flow=True) if e.fixture_entry_index == CATALOG else e
            for e in d.endpoints
        ),
    )
    assert _reasons(select(d, entries, set()))[CATALOG] == "login_flow"


def test_an_unparsed_document_is_never_replayed(run: Run, monkeypatch) -> None:
    d, entries = run
    monkeypatch.setattr("graftpunk.har.probe_select.document_definitions", lambda _doc: UNPARSED)
    assert _reasons(select(d, entries, set()))[VIEWER] == "unparsed_document"


def test_a_row_without_a_recording_is_skipped(run: Run) -> None:
    d, entries = run
    d = replace(
        d,
        endpoints=tuple(
            replace(e, fixture_entry_index=None) if e.fixture_entry_index == CATALOG else e
            for e in d.endpoints
        ),
    )
    plan = select(d, entries, set())
    skip = next(s for s in plan.skipped if s.reason == "no_recording")
    assert skip.recording.endpoint_key == "GET /api/catalog"
    assert skip.recording.entry_index is None
    assert plan.skipped[-1] is skip  # a row with no recording sorts last


def test_a_host_off_the_primary_scope_is_skipped(run: Run) -> None:
    d, entries = run
    plan = select(replace(d, primary_host="elsewhere.example"), entries, set())
    assert plan.items == () and {s.reason for s in plan.skipped} == {"off_scope_host"}
    assert plan.host == "elsewhere.example"


def test_a_recording_on_another_host_than_its_rows_is_never_sent(run: Run) -> None:
    d, entries = run
    entries = list(entries)
    request = replace(entries[CATALOG].request, url="https://elsewhere.example/api/catalog")
    entries[CATALOG] = replace(entries[CATALOG], request=request)
    plan = select(d, entries, set())
    assert _reasons(plan)[CATALOG] == "no_recording"
    assert all("elsewhere" not in i.url for i in plan.items)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        # urlsplit reads myshop.example; requests would connect to elsewhere.example.
        ("https://elsewhere.example\\@myshop.example/api/catalog", "off_scope_host"),
        # requests would send these as Authorization: Basic.
        ("https://user:pw@myshop.example/api/catalog", "secret_value"),
        ("https://user@myshop.example/api/catalog", "secret_value"),
    ],
)
def test_a_recorded_url_send_would_refuse_is_skipped(run: Run, url: str, reason: str) -> None:
    d, entries = run
    entries = list(entries)
    entries[CATALOG] = replace(entries[CATALOG], request=replace(entries[CATALOG].request, url=url))
    plan = select(d, entries, set())
    assert _reasons(plan)[CATALOG] == reason
    assert CATALOG not in [i.recording.entry_index for i in plan.items]


def test_plans_with_different_scopes_differ(run: Run) -> None:
    d, entries = run
    here = select(d, entries, set())
    there = replace(here, scope_root="elsewhere.example")
    assert here != there
    assert here.in_scope("api.myshop.example") and not there.in_scope("api.myshop.example")
    assert there.in_scope("elsewhere.example")


def test_rows_past_the_limit_are_over_limit(run: Run) -> None:
    d, entries = run
    plan = select(d, entries, set(), limit=3)
    assert [i.recording.entry_index for i in plan.items] == [ME, VIEWER, CART]
    assert [s.recording.entry_index for s in plan.skipped if s.reason == "over_limit"][:2] == [
        PRINT,
        DOWNLOAD,
    ]


def test_an_item_carries_only_the_three_recorded_headers(run: Run) -> None:
    d, entries = run
    plan = select(d, entries, set())
    get = next(i for i in plan.items if i.recording.entry_index == ME)
    post = next(i for i in plan.items if i.recording.entry_index == VIEWER)
    assert [n for n, _ in get.headers] == ["User-Agent", "Accept", "Accept-Language"]
    assert dict(post.headers)["Content-Type"] == "application/json"
    assert post.body is not None and "Viewer" in post.body and get.body is None
    assert dict(get.headers)["User-Agent"] == "Mozilla/5.0 (probe test)"
    sent = " ".join(f"{n}: {v}" for item in plan.items for n, v in item.headers)
    for held in (SESSION_VALUE, JWT, CUSTOM_HEADER, "Cookie", "Referer", "Origin"):
        assert held not in sent


def test_an_item_is_the_recorded_url_and_recording(run: Run) -> None:
    d, entries = run
    plan = select(d, entries, set())
    me = plan.items[0]
    assert me.url == "https://myshop.example/api/me"
    assert me.recording.endpoint_key == "GET /api/me"
    assert me.recording.method == "GET" and not me.recording.graphql
    assert me.recording.media_type == "application/json"
    assert me.recording.body == '{"id": "u1", "name": "Ada"}'
    assert me.recording.body_size == len(me.recording.body)
    viewer = plan.items[1]
    assert viewer.recording.graphql and viewer.recording.method == "POST"
    assert viewer.recording.endpoint_key == "POST /graphql (Viewer)"
    download = next(i for i in plan.items if i.recording.entry_index == DOWNLOAD)
    assert download.recording.body_size == 50000


def test_body_size_falls_back_to_the_text_length(run: Run) -> None:
    d, entries = run
    entries = list(entries)
    entries[ME] = replace(entries[ME], response=replace(entries[ME].response, body_size=0))
    me = select(d, entries, set()).items[0]
    assert me.recording.body_size == len(b'{"id": "u1", "name": "Ada"}')


def test_headers_are_looked_up_without_regard_to_case(run: Run) -> None:
    d, entries = run
    entries = list(entries)
    request = entries[ME].request
    headers = {k.lower(): v for k, v in request.headers.items() if k != "Accept-Language"}
    entries[ME] = replace(entries[ME], request=replace(request, headers=headers))
    me = select(d, entries, set()).items[0]
    assert me.headers == (
        ("User-Agent", "Mozilla/5.0 (probe test)"),
        ("Accept", "application/json, text/html;q=0.9"),
    )


def test_a_recording_without_a_user_agent_refuses_the_run(tmp_path: Path) -> None:
    run_dir = write_probe_run(tmp_path)

    def without_user_agent(entry: dict) -> None:
        headers = entry["request"]["headers"]
        entry["request"]["headers"] = [h for h in headers if h["name"] != "User-Agent"]

    _edit_har(run_dir, ME, without_user_agent)
    d, entries = probe_digest(run_dir)
    with pytest.raises(MissingUserAgentError, match="GET /api/me") as raised:
        select(d, entries, set())
    assert str(raised.value) == (
        "GET /api/me: the recording holds no User-Agent header for it, and the probe "
        "sends none of its own; record the run again"
    )
    assert isinstance(raised.value, ValueError)


def test_a_safe_recording_without_a_user_agent_gives_way_to_one_that_has_it(
    tmp_path: Path,
) -> None:
    def bare(query: str) -> dict:
        recorded = _me("eve", query=query)
        recorded["request"]["headers"] = []
        return recorded

    with_agent = _me("ada", query="?v=1")
    (item,) = plan_for(*_own_run(tmp_path, with_agent, bare("?v=2"))).items
    assert (item.url, item.recording.body) == (f"{_SITE}/api/me?v=1", _ADA)
    # An unsafe one does not stand in, whatever headers it has.
    unsafe = _me("ada", query="?key=color")
    with pytest.raises(MissingUserAgentError, match="GET /api/me"):
        plan_for(*_own_run(tmp_path / "unsafe", unsafe, bare("?v=2")))
    with pytest.raises(MissingUserAgentError, match="GET /api/me"):
        plan_for(*_own_run(tmp_path / "none", bare("?v=1"), bare("?v=2")))


@pytest.mark.parametrize(
    ("query", "variables", "reason"),
    [
        ('{ shop { metafield(namespace: "x", key: "color") { value } } }', {}, None),
        ('query Q { country(code: "US") { name } }', {}, None),
        (
            "query Q($key: String, $code: Int) { a(key: $key, code: $code) }",
            {"key": "x", "code": 1},
            None,
        ),
        ("query Q($f: F) { a(f: $f) }", {"f": {"filters": [{"key": "size"}]}}, None),
        ("query Q($k: String) { a(apiKey: $k) }", {"k": "x"}, "secret_value"),
        ('query Q { a(key: "x") }', {"token": "x"}, "secret_value"),
        ("query Q($key: String) { a(key: $key) }", {"key": SESSION_VALUE}, "secret_value"),
        (f'{{ a(code: "{JWT}") }}', {}, "jwt"),
        # A URL in a string is judged as a URL.
        ("query Q($u: String) { a(url: $u) }", {"u": "/cb?code=abc"}, "secret_value"),
    ],
)
def test_a_graphql_key_or_code_is_no_credential_name(
    tmp_path: Path, query: str, variables: dict, reason: str | None
) -> None:
    body = {"query": query, "variables": variables}
    d, har = _own_run(tmp_path, _get(f"{_SITE}/graphql", body=body, method="POST"))
    plan = select(d, har, {SESSION_VALUE})
    assert [s.reason for s in plan.skipped] == ([reason] if reason else [])


def test_a_key_in_graphql_in_a_url_is_still_a_credential_name(run: Run) -> None:
    document = quote('{ a(key: "x") }')
    assert _reason_for(run, f"/graphql?query={document}") == "secret_value"


def test_an_unreadable_run_raises_before_any_plan(tmp_path: Path) -> None:
    run_dir = write_probe_run(tmp_path)

    def body_in_a_missing_file(entry: dict) -> None:
        entry["response"]["content"] = {"_bodyFile": "bodies/gone.html"}

    _edit_har(run_dir, ORDERS, body_in_a_missing_file)
    d, entries = probe_digest(run_dir)
    with pytest.raises(RunUnreadableError, match="bodies/gone.html"):
        secret_values(d, entries)
    with pytest.raises(RunUnreadableError, match="bodies/gone.html"):
        plan_for(d, entries)


@pytest.mark.parametrize(
    ("text", "jwt"), [(JWT, True), ("eyJhbGciOiJIUzI1NiJ9", False), ("abc.def.ghi", False)]
)
def test_a_jwt_is_found_anywhere_in_a_url(text: str, jwt: bool) -> None:
    nested = quote(f"/cb?ref=t:{text}", safe="")
    assert holds_a_jwt(f"/a/{text}", "") is jwt
    assert holds_a_jwt(f"/a/x-{text}.json", "") is jwt
    assert holds_a_jwt("/a", f"next={nested}") is jwt


@pytest.mark.parametrize("segment", sorted(UNSAFE_SEGMENTS))
def test_every_unsafe_segment_is_skipped_in_any_case(run: Run, segment: str) -> None:
    d, entries = run
    entries = list(entries)
    url = f"https://myshop.example/api/{segment.upper()}/catalog"
    entries[CATALOG] = replace(entries[CATALOG], request=replace(entries[CATALOG].request, url=url))
    assert _reasons(select(d, entries, set()))[CATALOG] == "unsafe_segment"


def test_describe_plan(run: Run) -> None:
    d, entries = run
    lines = describe_plan(select(d, entries, secret_values(d, entries)))
    assert lines[0] == "host: myshop.example"
    assert lines[1] == "requests: 14, one at a time"
    assert "  GET /api/me" in lines
    assert "skipped: 11" in lines
    assert "  GET /api/search: secret_value" in lines
    assert any(line.endswith(": secret_value") for line in lines)
    assert lines[-5:] == [
        "These requests go to the live site from this machine.",
        "No cookies or credential headers are sent.",
        "URLs and GraphQL bodies are sent as recorded and may hold account ids.",
        "A redirect within the site is followed.",
        "The site may log them or rate-limit this address.",
    ]
    assert SESSION_VALUE not in "\n".join(lines) and JWT not in "\n".join(lines)


def _own_run(tmp_path: Path, *recorded: dict) -> Run:
    """The digest and entries of a run holding *recorded* alone."""
    run_dir = write_probe_run(tmp_path)
    har = {"log": {"version": "1.2", "entries": list(recorded)}}
    (run_dir / "network.har").write_text(json.dumps(har), encoding="utf-8")
    return probe_digest(run_dir)


def _get(
    url: str,
    *,
    headers: tuple[tuple[str, str], ...] = (),
    set_cookie: str | None = None,
    body: object | None = None,
    method: str = "GET",
) -> dict:
    """One recorded request with a User-Agent and *headers* alone."""
    sent = [("User-Agent", "Mozilla/5.0 (probe test)"), *headers]
    answered = [("Content-Type", "application/json")]
    if set_cookie is not None:
        answered.append(("Set-Cookie", set_cookie))
    request: dict = {
        "method": method,
        "url": url,
        "headers": [{"name": n, "value": v} for n, v in sent],
        "cookies": [],
        "queryString": [],
    }
    if body is not None:
        request["postData"] = {"mimeType": "application/json", "text": json.dumps(body)}
    return {
        "startedDateTime": "2026-11-27T10:00:00.000Z",
        "time": 5,
        "request": request,
        "response": {
            "status": 200,
            "statusText": "OK",
            "headers": [{"name": n, "value": v} for n, v in answered],
            "cookies": [],
            "content": {"mimeType": "application/json", "text": '{"ok": true}', "size": 12},
        },
    }


@pytest.mark.parametrize(
    "base",
    [
        "http://127.0.0.1:8000",
        "http://192.168.1.10:8443",
        "http://[::1]:8000",
        "http://localhost:8000",
        "https://myshop.example:8443",
    ],
)
def test_a_site_at_an_address_with_a_port_is_probed(tmp_path: Path, base: str) -> None:
    plan = plan_for(*_own_run(tmp_path, _get(f"{base}/api/me")))
    assert [i.url for i in plan.items] == [f"{base}/api/me"]


def test_another_port_of_an_ip_site_is_out_of_the_plans_scope(tmp_path: Path) -> None:
    plan = plan_for(*_own_run(tmp_path, _get("http://127.0.0.1:8000/api/me")))
    assert plan.in_scope("127.0.0.1:8000")
    assert not plan.in_scope("127.0.0.1:9000") and not plan.in_scope("127.0.0.1")


_MUTATION = {"operationName": "Drop", "query": "mutation Drop { drop }"}


@pytest.mark.parametrize("body", [_MUTATION, _QUERY, {"plain": "json"}])
def test_a_get_with_a_recorded_body_is_never_replayed(tmp_path: Path, body: object) -> None:
    plan = plan_for(*_own_run(tmp_path, _get("https://myshop.example/graphql", body=body)))
    assert plan.items == () and [s.reason for s in plan.skipped] == ["method"]


@pytest.mark.parametrize(
    "missing",
    [
        {"post_data_not_captured": True},
        {"post_data_omitted": "over_max_body_size"},
        {"post_data_binary": True},
    ],
)
def test_a_get_whose_body_the_recorder_did_not_keep_is_skipped(run: Run, missing: dict) -> None:
    d, entries = run
    entries = list(entries)
    request = replace(entries[CATALOG].request, **missing)
    entries[CATALOG] = replace(entries[CATALOG], request=request)
    assert _reasons(select(d, entries, set()))[CATALOG] == "method"


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("/graphql?query=mutation%20Drop%20%7B%20drop%20%7D", "not_a_query"),
        ("/graphql?query=red%20shoes", "unparsed_document"),
        ("/graphql?extensions=%7B%22persistedQuery%22%3A%7B%7D%7D", "persisted_query"),
        ("/logout", "logout_url"),
        ("/login", "auth_url"),
        ("/api/delete/graphql", "unsafe_segment"),
    ],
)
def test_a_graphql_posts_url_is_checked_as_a_gets_is(run: Run, path: str, reason: str) -> None:
    d, entries = run
    entries = _with_url(entries, VIEWER, f"https://myshop.example{path}")
    assert _reasons(select(d, entries, set()))[VIEWER] == reason


def test_a_graphql_post_in_the_login_flow_is_skipped(run: Run) -> None:
    d, entries = run
    d = replace(
        d,
        endpoints=tuple(
            replace(e, login_flow=True) if e.fixture_entry_index == VIEWER else e
            for e in d.endpoints
        ),
    )
    assert _reasons(select(d, entries, set()))[VIEWER] == "login_flow"


@pytest.mark.parametrize(
    "name",
    [
        *("token", "access_token", "id_token", "refresh_token", "api_key", "apikey", "key"),
        *("sig", "signature", "password", "passwd", "pwd", "secret", "client_secret", "auth"),
        *("authorization", "session", "sid", "jwt", "code", "otp"),
        *("X-Amz-Signature", "x-amz-date", "X-Goog-Credential", "Key-Pair-Id", "API-KEY"),
        *("AWSAccessKeyId", "PHPSESSID", "filter[apiKey]", "clientsecret", "csrfToken"),
    ],
)
def test_a_query_parameter_named_as_a_credential_is_skipped(run: Run, name: str) -> None:
    d, entries = run
    for index, query in ((CATALOG, f"page=1&{name}=v1"), (VIEWER, f"{name}=v1")):
        path = PATHS[index]
        changed = _with_url(entries, index, f"https://myshop.example{path}?{query}")
        assert _reasons(select(d, changed, set()))[index] == "secret_value"


@pytest.mark.parametrize(
    "tail",
    ["?a=1;token=v1", ";jsessionid=v1", "?%74oken=v1", "?token"],
    ids=["semicolon", "matrix", "encoded name", "no value"],
)
def test_a_credential_name_is_read_however_it_is_written(run: Run, tail: str) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"https://myshop.example/api/catalog{tail}")
    assert _reasons(select(d, entries, set()))[CATALOG] == "secret_value"


@pytest.mark.parametrize(
    "name", ["page", "keyword", "country_code", "zipCode", "author", "sidebar", "monkey", "design"]
)
def test_an_ordinary_query_parameter_is_replayed(run: Run, name: str) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"https://myshop.example/api/catalog?{name}=v1")
    assert CATALOG not in _reasons(select(d, entries, set()))


_RAW = "ab%3D%2FcdEf9182zz%2B%3D"
_DECODED = "ab=/cdEf9182zz+="


@pytest.mark.parametrize("secret", [_RAW, _DECODED, f'"{_RAW}"', f"%22{_RAW}%22"])
@pytest.mark.parametrize("tail", [f"/{_RAW}", f"?ref={_RAW}", f"?{_RAW}", f"?ref=%22{_RAW}%22"])
def test_a_secret_is_found_raw_decoded_and_quoted(run: Run, secret: str, tail: str) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"https://myshop.example/api/catalog{tail}")
    assert _reasons(select(d, entries, {secret}))[CATALOG] == "secret_value"


def test_a_secret_with_a_plus_or_a_slash_written_raw_is_found(run: Run) -> None:
    d, entries = run
    for tail in ("?ref=ab+cd/ef91", "?ab+cd/ef91"):
        changed = _with_url(entries, CATALOG, f"https://myshop.example/api/catalog{tail}")
        assert _reasons(select(d, changed, {"ab+cd/ef91"}))[CATALOG] == "secret_value"


_BEARER = "oPaQ7u3T0k3nVal9xZ2w"


def _secrets_of(tmp_path: Path, *recorded: dict) -> set[str]:
    return secret_values(*_own_run(tmp_path, *recorded))


def test_an_authorization_value_is_a_secret_with_and_without_its_scheme(tmp_path: Path) -> None:
    url = "https://myshop.example/api/me"
    found = _secrets_of(tmp_path, _get(url, headers=(("authorization", f"Bearer {_BEARER}"),)))
    assert {f"Bearer {_BEARER}", _BEARER} <= found


@pytest.mark.parametrize(
    ("credentials", "expected"),
    [
        ("YWRhOnB3OjE=", {"ada:pw:1", "pw:1"}),
        ("YWRhbG92ZWxhY2U6cHc6MQ==", {"adalovelace:pw:1", "adalovelace", "pw:1"}),
        ("YWRhbG92ZWxhY2U6", {"adalovelace:", "adalovelace"}),
    ],
    ids=["short user", "long user", "no password"],
)
def test_a_basic_authorization_gives_its_password_and_a_long_enough_user(
    tmp_path: Path, credentials: str, expected: set[str]
) -> None:
    header = (("Authorization", f"Basic {credentials}"),)
    found = _secrets_of(tmp_path, _get("https://myshop.example/api/me", headers=header))
    assert found == {f"Basic {credentials}", credentials} | expected


def test_a_basic_authorization_that_does_not_decode_is_kept_whole(tmp_path: Path) -> None:
    url = "https://myshop.example/api/me"
    found = _secrets_of(tmp_path, _get(url, headers=(("Authorization", "Basic !"),)))
    assert found == {"Basic !"}


def test_a_cookie_only_a_response_set_is_a_secret(tmp_path: Path) -> None:
    run = _own_run(
        tmp_path,
        _get(
            f"https://myshop.example/api/me?ref={SESSION_VALUE}",
            set_cookie=f"sid={SESSION_VALUE}; HttpOnly",
        ),
    )
    assert flagged_values_of(*run)["sid"] is None
    assert SESSION_VALUE in secret_values(*run)
    assert [s.reason for s in plan_for(*run).skipped] == ["secret_value"]


def test_a_short_cookie_or_token_value_is_no_secret_whatever_its_name(tmp_path: Path) -> None:
    url = "https://myshop.example/api/me"
    found = _secrets_of(
        tmp_path, _get(url, headers=(("Cookie", 'sid=a1b2; cart=c3d4; box="e5f6"'),))
    )
    assert not {"a1b2", "c3d4", '"e5f6"', "e5f6"} & found


@pytest.mark.parametrize(
    "tail",
    [
        *("/remove-item", "/cancel_order", "/deleteItem", "/x:delete", "/items.delete"),
        *("/DELETE-all", "/HTMLReset", "/x;do=delete", "/a%2Fremove-item"),
        *("?action=delete", "?do=cancelOrder", "?do=x%3Aremove", "?delete"),
        *("?delete=3", "?removeItem=1", "?page=1&cancel_order=7", "?%64elete=3"),
        *("/APIdelete", "/XMLremoveItem", "?do=APIcancel"),
    ],
)
def test_an_action_word_inside_a_segment_or_a_query_value_is_skipped(run: Run, tail: str) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"https://myshop.example/api/catalog{tail}")
    assert _reasons(select(d, entries, set()))[CATALOG] == "unsafe_segment"


@pytest.mark.parametrize("path", ["/api/deleted-items", "/api/removals", "/api/items?view=deleted"])
def test_a_longer_word_that_starts_as_an_action_is_replayed(run: Run, path: str) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"https://myshop.example{path}")
    assert CATALOG not in _reasons(select(d, entries, set()))


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("/logout.php", "logout_url"),
        ("/account/logout.aspx", "logout_url"),
        ("/logout;v=2", "logout_url"),
        ("/%6Cogout%2Ephp", "logout_url"),
        ("/login.jsp;v=2", "auth_url"),
        ("/session.json", "auth_url"),
    ],
)
def test_a_login_or_logout_path_with_an_extension_is_skipped(
    run: Run, path: str, reason: str
) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"https://myshop.example{path}")
    assert _reasons(select(d, entries, set()))[CATALOG] == reason


def test_describe_plan_names_every_host_and_marks_the_other_ones(tmp_path: Path) -> None:
    run = _own_run(
        tmp_path,
        _get("https://myshop.example/api/me"),
        _get("https://myshop.example/api/you"),
        _get("https://billing.myshop.example/invoices"),
        _get("https://billing.myshop.example/logout"),
        _get("https://myshop.example/logout.php"),
    )
    lines = describe_plan(plan_for(*run))
    assert lines[:8] == [
        "hosts: myshop.example, billing.myshop.example",
        "requests: 3, one at a time",
        "  GET /api/me",
        "  GET /api/you",
        "  GET billing.myshop.example/invoices",
        "skipped: 2",
        "  GET billing.myshop.example/logout: logout_url",
        "  GET /logout.php: logout_url",
    ]


@pytest.mark.parametrize(
    ("query", "shown"),
    [
        ("do=purge_account&uid=77", " (query: do=purge_account, uid)"),
        ("page=2", " (query: page)"),
        ("%64o=purge%5Faccount", " (query: do=purge_account)"),
        ("a=&b", " (query: a, b)"),
        ("note=two+words&sort=price", " (query: note, sort=price)"),
        ("a=1&b=2&c=3&d=4&e=5&f=6&g=7", " (query: a, b, c, d, e, 2 more)"),
        ("a=1&aB3xK9qLm2Zt7=1", " (query: a, 1 more)"),
        ("aB3xK9qLm2Zt7=1&q%0A=1", " (query: 2 not shown)"),
        ("do=x%0Ay", " (query: do)"),
        ("", ""),
    ],
)
def test_the_plan_shows_what_a_sent_url_does(run: Run, query: str, shown: str) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"{_SITE}/api/catalog?{query}")
    lines = describe_plan(select(d, entries, set()))
    assert f"  GET /api/catalog{shown}" in lines


def test_the_plan_shows_the_query_of_a_graphql_post(run: Run) -> None:
    d, entries = run
    entries = _with_url(entries, VIEWER, f"{_SITE}/graphql?op=Viewer")
    lines = describe_plan(select(d, entries, set()))
    assert "  POST /graphql (Viewer) (query: op=Viewer)" in lines


def test_describe_plan_names_the_one_host_requests_go_to(tmp_path: Path) -> None:
    pages = (_get(f"https://myshop.example/{path}") for path in ("login", "logout"))
    run = _own_run(tmp_path, _get("https://api.myshop.example/api/me"), *pages)
    lines = describe_plan(plan_for(*run))
    assert lines[:3] == [
        "host: api.myshop.example",
        "requests: 1, one at a time",
        "  GET api.myshop.example/api/me",
    ]


def test_a_flag_cookie_does_not_skip_every_url_holding_its_value(tmp_path: Path) -> None:
    flag = (("Cookie", "remember_me=1"), ("Authorization", "Bearer 1"))
    plan = plan_for(*_own_run(tmp_path, _get("https://myshop.example/items/1", headers=flag)))
    assert [i.url for i in plan.items] == ["https://myshop.example/items/1"]
    named = _own_run(tmp_path / "named", _get("https://myshop.example/items?remember_me=1"))
    assert [skip.reason for skip in plan_for(*named).skipped] == ["secret_value"]


def test_a_short_basic_password_is_still_a_secret(tmp_path: Path) -> None:
    # base64 of ada:pw:1
    basic = (("Authorization", "Basic YWRhOnB3OjE="),)
    run = _own_run(tmp_path, _get("https://myshop.example/find/pw:1", headers=basic))
    assert [skip.reason for skip in plan_for(*run).skipped] == ["secret_value"]
    named = _own_run(tmp_path / "user", _get("https://myshop.example/users/ada", headers=basic))
    assert [i.url for i in plan_for(*named).items] == ["https://myshop.example/users/ada"]


_SITE = "https://myshop.example"


def _answering(recorded: dict, answer: object, *, status: int = 200) -> dict:
    """*recorded* with its response replaced: *answer* as JSON, under *status*."""
    text = json.dumps(answer)
    recorded["response"]["status"] = status
    recorded["response"]["content"] = {
        "mimeType": "application/json",
        "text": text,
        "size": len(text),
    }
    return recorded


def _me(user: object, *, status: int = 200, query: str = "") -> dict:
    return _answering(_get(f"{_SITE}/api/me{query}"), {"user": user}, status=status)


def _login(*, status: int = 200, failed: bool = False) -> dict:
    post = _get(f"{_SITE}/login", body={"username": "ada", "password": "pw"}, method="POST")
    if failed:
        post["request"]["_userMarkedFailed"] = True
    return _answering(post, {"ok": True}, status=status)


def _me_baseline(tmp_path: Path, *recorded: dict) -> tuple[int | None, str | None]:
    """The recorded status and body GET /api/me is compared with."""
    plan = plan_for(*_own_run(tmp_path, *recorded))
    (item,) = [i for i in plan.items if i.recording.endpoint_key == "GET /api/me"]
    return item.recording.status, item.recording.body


def test_a_baseline_with_no_content_type_has_an_empty_media_type(tmp_path: Path) -> None:
    recorded = _me("ada")
    recorded["response"]["headers"] = []
    recorded["response"]["content"]["mimeType"] = ""
    (item,) = plan_for(*_own_run(tmp_path, recorded)).items
    assert (item.recording.status, item.recording.media_type) == (200, "")


_ANON = '{"user": null}'
_ADA = '{"user": "ada"}'
_LOGOUT_PATHS = ("/logout", "/logout.php", "/%6Cogout", "/account/sign-out;v=2")


def test_the_baseline_is_the_last_answer_when_no_login_is_known(tmp_path: Path) -> None:
    assert _me_baseline(tmp_path, _me(None), _me("ada")) == (200, _ADA)


@pytest.mark.parametrize("path", _LOGOUT_PATHS)
def test_the_baseline_comes_before_the_first_logout(tmp_path: Path, path: str) -> None:
    got = _me_baseline(tmp_path, _me("ada"), _get(f"{_SITE}{path}"), _me(None))
    assert got == (200, _ADA)


def test_a_graphql_logout_ends_the_logged_in_part(tmp_path: Path) -> None:
    logout = {"operationName": "Logout", "query": "mutation Logout { logout }"}
    post = _get(f"{_SITE}/graphql", body=logout, method="POST")
    assert _me_baseline(tmp_path, _me("ada"), post, _me(None)) == (200, _ADA)


def test_an_image_named_for_the_logout_button_ends_nothing(tmp_path: Path) -> None:
    icon = _get(f"{_SITE}/static/logout.svg")
    assert _me_baseline(tmp_path, _me(None), icon, _me("ada")) == (200, _ADA)


def test_the_baseline_comes_between_the_login_and_the_logout(tmp_path: Path) -> None:
    run = (_me(None), _login(), _me("ada"), _get(f"{_SITE}/logout"), _me(None))
    assert _me_baseline(tmp_path, *run) == (200, _ADA)


def test_a_second_login_opens_a_second_logged_in_part(tmp_path: Path) -> None:
    run = (_login(), _me("ada"), _get(f"{_SITE}/logout"), _me(None), _login(), _me("grace"))
    assert _me_baseline(tmp_path, *run) == (200, '{"user": "grace"}')
    assert _me_baseline(tmp_path / "ended", *run[:-1]) == (200, _ADA)


@pytest.mark.parametrize("failure", [{"status": 422}, {"failed": True}])
def test_an_answer_after_a_failed_login_is_no_baseline(tmp_path: Path, failure: dict) -> None:
    failed = _login(**failure)
    assert _me_baseline(tmp_path, failed, _me(None)) == (None, None)
    assert _me_baseline(tmp_path / "then", failed, _me(None), _login()) == (None, None)
    assert _me_baseline(tmp_path / "both", failed, _me(None), _login(), _me("ada")) == (200, _ADA)


def test_a_row_answered_only_before_the_login_is_replayed_without_a_baseline(
    tmp_path: Path,
) -> None:
    plan = plan_for(*_own_run(tmp_path, _me(None, query="?v=1"), _me(None, query="?v=2"), _login()))
    (item,) = plan.items
    recording = item.recording
    assert item.url.endswith("?v=1") and recording.entry_index == 0
    assert (recording.status, recording.media_type, recording.body, recording.body_size) == (
        None,
        "",
        None,
        0,
    )


def test_a_row_with_no_2xx_recording_is_replayed_without_a_baseline(tmp_path: Path) -> None:
    assert _me_baseline(tmp_path, _me(None, status=403)) == (None, None)
    # The later refusal is not the logged-in answer either.
    assert _me_baseline(tmp_path / "two", _me("ada"), _me(None, status=401)) == (200, _ADA)


def test_the_request_replayed_is_the_baselines_own(tmp_path: Path) -> None:
    d, har = _own_run(tmp_path, _me(None, query="?v=1"), _me("ada", query="?v=2"))
    (item,) = plan_for(d, har).items
    assert item.url == f"{_SITE}/api/me?v=2" and item.recording.body == _ADA
    # The entry still joins its row by the row's own recording.
    assert item.recording.entry_index == d.endpoints[0].fixture_entry_index == 0


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        (f"?ref={SESSION_VALUE}", "secret_value"),
        ("?access_token=v1", "secret_value"),
        (f"?t={JWT}", "jwt"),
        ("?do=delete", "unsafe_segment"),
    ],
)
def test_the_last_safe_recording_is_the_one_replayed(
    tmp_path: Path, query: str, reason: str
) -> None:
    cookie = (("Cookie", f"sid={SESSION_VALUE}"),)

    def me(user: str, tail: str) -> dict:
        return _answering(_get(f"{_SITE}/api/me{tail}", headers=cookie), {"user": user})

    first, second = me("grace", "?v=1"), me("ada", "?v=2")
    unsafe = me("eve", query)
    for name, run in (("last", (first, second, unsafe)), ("first", (unsafe, first, second))):
        plan = plan_for(*_own_run(tmp_path / name, *run))
        (item,) = plan.items
        assert plan.skipped == ()
        assert (item.url, item.recording.body) == (f"{_SITE}/api/me?v=2", _ADA)
    # With no safe one the row is skipped, for the reason of the last.
    secret = me("eve", "?password=v1")
    skipped = plan_for(*_own_run(tmp_path / "none", secret, unsafe))
    assert skipped.items == () and [s.reason for s in skipped.skipped] == [reason]


def test_a_safe_recording_without_a_body_is_sent_before_an_unsafe_one_with_it(
    tmp_path: Path,
) -> None:
    unsafe, bare = _me("ada", query="?key=color"), _me("ada", query="?v=2")
    del bare["response"]["content"]["text"]
    (item,) = plan_for(*_own_run(tmp_path, unsafe, bare)).items
    assert item.url.endswith("?v=2") and (item.recording.status, item.recording.body) == (200, None)


def test_a_recording_made_logged_out_never_stands_in_for_an_unsafe_one(tmp_path: Path) -> None:
    run = (_me(None), _login(), _me("ada", query="?key=color"))
    plan = plan_for(*_own_run(tmp_path, *run))
    assert plan.items == ()
    reasons = {s.recording.endpoint_key: s.reason for s in plan.skipped}
    assert reasons["GET /api/me"] == "secret_value"


def test_a_safe_graphql_body_is_sent_when_a_later_one_holds_a_secret(tmp_path: Path) -> None:
    safe, unsafe = (
        _get(f"{_SITE}/graphql", body={**_QUERY, "variables": {"id": value}}, method="POST")
        for value in ("u1", SESSION_VALUE)
    )
    d, har = _own_run(tmp_path, safe, unsafe)
    (item,) = select(d, har, {SESSION_VALUE}).items
    assert item.body == safe["request"]["postData"]["text"]


def test_a_batch_is_never_the_recording_replayed(tmp_path: Path) -> None:
    alone = _get(f"{_SITE}/graphql", body=_QUERY, method="POST")
    batch = _get(f"{_SITE}/graphql", body=[_QUERY, _QUERY], method="POST")
    (item,) = plan_for(*_own_run(tmp_path, alone, batch)).items
    assert item.body == json.dumps(_QUERY)


_API = "https://api.myshop.example"


def _items_on(host: str, answer: object, *, query: str = "") -> dict:
    return _answering(_get(f"{host}/items{query}"), answer)


def test_a_row_is_described_by_the_recordings_of_its_own_host(tmp_path: Path) -> None:
    """One template on two hosts of the site is one row, kept under the first host."""
    recorded = (_items_on(_SITE, {"on": "shop"}), _items_on(_API, {"on": "api"}))
    for name, order in (("first", recorded), ("last", recorded[::-1])):
        d, har = _own_run(tmp_path / name, *order)
        (row,) = d.endpoints
        plan = plan_for(d, har)
        (item,) = plan.items
        assert item.host == row.host
        assert json.loads(item.recording.body or "")["on"] == ("shop" if name == "first" else "api")


def test_a_row_is_not_sent_as_another_hosts_safe_recording(tmp_path: Path) -> None:
    unsafe = _items_on(_SITE, {"on": "shop"}, query="?token=v1")
    plan = plan_for(*_own_run(tmp_path, unsafe, _items_on(_API, {"on": "api"})))
    assert plan.items == ()
    assert [(s.host, s.reason) for s in plan.skipped] == [("myshop.example", "secret_value")]


def test_a_row_whose_fixture_is_on_another_host_is_read_from_its_own(tmp_path: Path) -> None:
    d, har = _own_run(
        tmp_path,
        _items_on(_SITE, {"on": "shop"}),
        _answering(_get(f"{_API}/items"), {"on": "api"}, status=500),
    )
    (row,) = d.endpoints
    d = replace(d, endpoints=(replace(row, fixture_entry_index=1),))
    (item,) = select(d, har, set()).items
    assert item.url == f"{_SITE}/items"
    # With no recording on its own host at all, there is nothing to send for the row.
    d = replace(d, endpoints=(replace(row, recording_indices=(1,), fixture_entry_index=1),))
    assert [s.reason for s in select(d, har, set()).skipped] == ["no_recording"]


def test_only_the_recordings_before_the_one_sent_are_judged(tmp_path: Path, monkeypatch) -> None:
    judged: list[str] = []
    reason = probe_select._reason

    def counted(row, entry, *args):  # noqa: ANN001, ANN002, ANN202
        judged.append(entry.request.url)
        return reason(row, entry, *args)

    monkeypatch.setattr(probe_select, "_reason", counted)
    recorded = [_me("ada", query=f"?v={n}") for n in range(20)]
    recorded.append(_me("ada", query="?token=v1"))
    (item,) = plan_for(*_own_run(tmp_path, *recorded)).items
    assert item.url == f"{_SITE}/api/me?v=19"
    assert judged == [f"{_SITE}/api/me?token=v1", f"{_SITE}/api/me?v=19"]


def _reason_for(run: Run, tail: str, secrets: set[str] | None = None) -> str | None:
    """Why the catalog request is skipped once recorded at *tail*, or None."""
    d, entries = run
    entries = _with_url(entries, CATALOG, f"{_SITE}{tail}")
    return _reasons(select(d, entries, secrets or set())).get(CATALOG)


def _encoded(text: str, rounds: int) -> str:
    """*text* with every character percent-encoded, *rounds* times over."""
    for _ in range(rounds):
        text = "".join(f"%{byte:02X}" for byte in text.encode())
    return text


@pytest.mark.parametrize(
    "tail",
    [
        f"/feed/{SESSION_VALUE}.ics",
        f"/feed/u-{SESSION_VALUE}",
        f"/a?x=1,{SESSION_VALUE}",
        f"/a?x=ref:{SESSION_VALUE}",
        f"/a?x={SESSION_VALUE}%20",
        f"/a?x[{SESSION_VALUE}]=1",
        f"/a?x%5B{SESSION_VALUE}%5D=1",
        f"/a?x=1%26y={SESSION_VALUE}",
        f"/a?next=/cb?x={SESSION_VALUE}",
        f"/a?next={quote(f'/cb?access_token={SESSION_VALUE}', safe='')}",
        f"/a?q={quote(json.dumps({'t': SESSION_VALUE}))}",
        *(f"/a?x=u-{_encoded(SESSION_VALUE, n)}" for n in (1, 2, 3)),
        f"/a/u-{_encoded(SESSION_VALUE, 2)}",
    ],
)
def test_a_long_secret_is_found_inside_a_larger_piece(run: Run, tail: str) -> None:
    assert _reason_for(run, tail, {SESSION_VALUE}) == "secret_value"


def test_a_long_secret_holding_a_slash_or_a_quote_is_found(run: Run) -> None:
    assert _reason_for(run, "/a/ab+c/dEfgh12==/x", {"ab+c/dEfgh12=="}) == "secret_value"
    assert _reason_for(run, "/a/x-abcdEfgh1234", {'"abcdEfgh1234"'}) == "secret_value"


def test_a_secret_under_twelve_characters_must_be_a_whole_piece(run: Run) -> None:
    eleven, twelve = "abcdEfgh123", "abcdEfgh1234"
    assert _reason_for(run, f"/a/x-{eleven}", {eleven}) is None
    assert _reason_for(run, f"/a/x-{twelve}", {twelve}) == "secret_value"
    for tail in (f"/a/{eleven}", f"/a?x={eleven}", f"/a?x={_encoded(eleven, 2)}"):
        assert _reason_for(run, tail, {eleven}) == "secret_value"


@pytest.mark.parametrize(
    "value",
    ["/cb?access_token=v1", "a=1&token=v1", "https://myshop.example/cb?x=1&sid=v1", "/cb%23key=v1"],
)
@pytest.mark.parametrize("rounds", [0, 1, 2])
def test_a_credential_name_in_a_query_inside_a_value_is_read(
    run: Run, value: str, rounds: int
) -> None:
    for _ in range(rounds):
        value = quote(value, safe="")
    assert _reason_for(run, f"/a?next={value}") == "secret_value"


@pytest.mark.parametrize(
    "value", ["R%26D%20key", "is%20it%20a%20key%3F", "token", "%2Fcb%3Fpage%3D2"]
)
def test_a_value_that_holds_no_credential_parameter_is_replayed(run: Run, value: str) -> None:
    assert _reason_for(run, f"/a?q={value}") is None


@pytest.mark.parametrize(
    ("tail", "reason"),
    [
        ("/%2564elete/1", "unsafe_segment"),
        ("/a?op=%2564elete", "unsafe_segment"),
        ("/log%256Fut", "logout_url"),
        ("/logout%252Ephp", "logout_url"),
        ("/log%25256Fut", "logout_url"),
        ("/%256Cogin", "auth_url"),
        ("/a?to%256Ben=v1", "secret_value"),
    ],
)
def test_every_decoding_round_is_judged(run: Run, tail: str, reason: str) -> None:
    assert _reason_for(run, tail) == reason


@pytest.mark.parametrize(
    "tail",
    [
        *("/index.php?action=logout", "/a?route=account/logout", "/a?logout=1", "/a?logout"),
        *("/a?next=%2Flogout", "/a?cmd=log_out", "/a?do=signout", "/a?do=doLogOut"),
        *("/a?x=1;logout=1", "/a?%6Cogout=1", "/a?do=sign-off"),
        *("/a?btn=Log+Out", "/a?btn=Sign%20Off", "/log%20out", "/a?log+out=1"),
        *("/APIlogout", "/a?do=APIlogOut", "/XMLsignoff/x"),
        *("/logout_user", "/doLogout", "/signoff", "/logout,1", "/logout:now", "/api.logout"),
        *("/user.logout.json", "/api/logoutUser", "/userLogout.php", "/LOGOUT", "/sign_out/x"),
    ],
)
def test_a_logout_is_read_by_its_words_in_the_path_and_the_query(run: Run, tail: str) -> None:
    assert _reason_for(run, tail) == "logout_url"


@pytest.mark.parametrize("tail", ["/blogout", "/catalog-out", "/a?q=log+output", "/a?q=signoffs"])
def test_a_longer_word_that_holds_a_logout_is_replayed(run: Run, tail: str) -> None:
    assert _reason_for(run, tail) is None


@pytest.mark.parametrize(
    "path",
    ["/index.php?action=logout", "/doLogout", "/index.php?btn=Log+Out", "/APIlogout"],
)
def test_a_logout_named_in_the_query_or_by_a_word_ends_the_logged_in_part(
    tmp_path: Path, path: str
) -> None:
    got = _me_baseline(tmp_path, _me("ada"), _get(f"{_SITE}{path}"), _me(None))
    assert got == (200, _ADA)


_DROP = "mutation Drop { drop }"
_VIEW = "query View { viewer { id } }"


@pytest.mark.parametrize(
    "query",
    [
        f"a=1;query={quote(_DROP)}",
        f"Query={quote(_DROP)}",
        f"QUERY={quote(_DROP)}",
        f"%71uery={quote(_DROP)}",
        f"query={quote(quote(_DROP))}",
        f"query={quote(_VIEW)}&query={quote(_DROP)}",
        f"batch={quote(json.dumps([{'query': _DROP}]))}",
        f"queries={quote(json.dumps({'q0': {'document': _VIEW}}))}",
        f"operations={quote(json.dumps({'query': _VIEW}))}",
        f"Operations={quote(_VIEW)}",
        "batch="
        + quote(
            json.dumps(
                [{"operationName": "Drop", "extensions": {"persistedQuery": {"sha256Hash": "d"}}}]
            )
        ),
    ],
)
@pytest.mark.parametrize("path", ["/graphql", "/a"])
def test_graphql_in_a_url_is_never_a_mutation_or_a_batch(run: Run, path: str, query: str) -> None:
    assert _reason_for(run, f"{path}?{query}") == "not_a_query"


@pytest.mark.parametrize(
    "query",
    [
        f"Query={quote(_VIEW)}",
        "batch=20261127",
        "operations=repairs,tuning",
        "queries=%5B%22shoes%22%5D",
        "batch=" + "%5B" * 200_000,
    ],
    ids=["query", "number", "words", "json", "deep json"],
)
def test_a_url_parameter_that_holds_no_graphql_batch_is_replayed(run: Run, query: str) -> None:
    assert _reason_for(run, f"/a?{query}") is None


@pytest.mark.parametrize(
    "name",
    [
        *("pass", "ticket", "pin", "passkey", "appkey", "app_key", "authcode", "loginTicket"),
        *("user[code]", "user%5Bcode%5D", "user[pin]", "code[]"),
        *("pw", "PW", "user_pw", "userPw", "assertion", "client_assertion", "Assertion"),
        *("SAMLResponse", "samlresponse", "SamlResponse", "SAMLRESPONSE"),
        *("sort_key_token", "reorder_key", "sortKey[key]", "group_api_key"),
    ],
)
def test_the_added_credential_names_are_read(run: Run, name: str) -> None:
    assert _reason_for(run, f"/a?{name}=v1") == "secret_value"


@pytest.mark.parametrize(
    "name",
    [
        *("passengers", "compass", "pinned", "tickets", "address[country_code]", "spinner"),
        *("sort_key", "sortKey", "SortKey", "SORT_KEY", "sort-key", "filter[sortKey]"),
        *("order_key", "orderKey", "group_key", "groupKey", "cache_key", "cacheKey"),
        "productSortKey",
    ],
)
def test_a_name_that_only_holds_a_credential_word_is_replayed(run: Run, name: str) -> None:
    assert _reason_for(run, f"/a?{name}=v1") is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("X-Api-Key", _BEARER),
        ("x-auth-token", _BEARER),
        ("X-Session-Ticket", f"Bearer {_BEARER}"),
        ("Authorization", f'Token token="{_BEARER}"'),
        ("Authorization", f"Custom id=7, sig={_BEARER}, v=1"),
        ("Authorization", f'Digest username="{_BEARER}", realm="shop"'),
        ("Authorization", f'Odd "{_BEARER}"'),
    ],
)
def test_a_credential_headers_value_is_a_secret(tmp_path: Path, name: str, value: str) -> None:
    sent = _get(f"{_SITE}/api/me", headers=((name, value),))
    plan = plan_for(*_own_run(tmp_path, sent, _get(f"{_SITE}/feed/{_BEARER}.ics")))
    assert [i.url for i in plan.items] == [f"{_SITE}/api/me"]
    assert [s.reason for s in plan.skipped] == ["secret_value"]


def test_an_ordinary_headers_value_is_no_secret(tmp_path: Path) -> None:
    sent = _get(f"{_SITE}/stores/austin-north-01", headers=(("X-Store", "austin-north-01"),))
    assert len(plan_for(*_own_run(tmp_path, sent)).items) == 1


def test_a_digests_own_uri_does_not_skip_the_request_it_was_sent_with(tmp_path: Path) -> None:
    digest = f'Digest username="adalovelace", uri="/orders/recent", response="{_BEARER}"'
    recorded = _own_run(
        tmp_path, _get(f"{_SITE}/orders/recent", headers=(("Authorization", digest),))
    )
    assert {"adalovelace", _BEARER} <= secret_values(*recorded)
    assert [i.url for i in plan_for(*recorded).items] == [f"{_SITE}/orders/recent"]


_SHOP_COOKIES = (
    f"sid={SESSION_VALUE}; currency=USD; locale=en-US; cart_id=88213377; "
    "last_viewed=blue-shirt-2041; remember_me=1; region=us-east-1; theme=dark; "
    "customer=1048576; store_code=austin-01"
)
_SHOP_SENT = (
    *("/", "/products", "/products/blue-shirt-2041", "/collections/sale?page=2&sort_by=price"),
    *("/search?q=session+musician", "/account", "/account/settings", "/account/addresses"),
    *("/account/security/password", "/account/orders", "/orders/1", "/orders/1/items", "/cart"),
    *("/stores/austin-01", "/api/stores?region=us-east-1"),
    *("/api/shipping?country_code=US&zip=78701", "/api/keywords?keyword=x", "/api/authors/3"),
    *("/api/passes?passengers=2", "/api/compass?compass=n", "/cdn/3f2a9c1b77de4f01/data.json"),
    *("/static/chunks/9Zx81kLmQwErTyUiOpAs/page", "/_next/data/abC123xYz_9/products.json"),
    *("/api/items/deleted-items", "/api/removals", "/api/v1.2/items", "/reviews?sort=verified"),
    "/api/menu?design=1&signal=2",
)


@pytest.mark.parametrize(
    "headers",
    [
        (("Cookie", _SHOP_COOKIES),),
        # base64 of api:shop9: a short user name is in ordinary paths.
        (("Cookie", f"sid={SESSION_VALUE}"), ("Authorization", "Basic YXBpOnNob3A5")),
    ],
    ids=["cookies", "basic"],
)
def test_an_ordinary_shops_pages_are_still_sent(
    tmp_path: Path, headers: tuple[tuple[str, str], ...]
) -> None:
    recorded = [_get(f"{_SITE}{path}", headers=headers) for path in _SHOP_SENT]
    plan = plan_for(*_own_run(tmp_path, *recorded))
    assert plan.skipped == ()
    assert {i.url for i in plan.items} == {f"{_SITE}{path}" for path in _SHOP_SENT}


_WITH_ESCAPES = 's3cr3t/"Zq9XkLm'


@pytest.mark.parametrize(
    ("variables", "reason"),
    [
        ({"id": "u1"}, None),
        ({"session": SESSION_VALUE}, "secret_value"),
        ({"deep": [{"x": f"Bearer {SESSION_VALUE}"}]}, "secret_value"),
        ({SESSION_VALUE: 1}, "secret_value"),
        # Escaped in the JSON text, so only the unescaped value shows it.
        ({"session": _WITH_ESCAPES}, "secret_value"),
        # Too short to be told from an ordinary value.
        ({"city": "austin"}, None),
        ({"id": f"u%2D{SESSION_VALUE}"}, "secret_value"),
        ({"id": _encoded(SESSION_VALUE, 2)}, "secret_value"),
        ({"id": f"t:{JWT}"}, "jwt"),
        ({"deep": [{"x": _encoded(JWT, 1)}]}, "jwt"),
        ({"pw": "x"}, "secret_value"),
        ({"input": [{"accessToken": None}]}, "secret_value"),
        ({"next": "/cb?access_token=v1"}, "secret_value"),
        ({"sortKey": "PRICE", "first": 10}, None),
    ],
)
def test_a_graphql_body_holding_a_recorded_secret_is_skipped(
    tmp_path: Path, variables: dict, reason: str | None
) -> None:
    body = {**_QUERY, "variables": variables}
    d, har = _own_run(tmp_path, _get(f"{_SITE}/graphql", body=body, method="POST"))
    plan = select(d, har, {SESSION_VALUE, _WITH_ESCAPES, "austin"})
    assert [s.reason for s in plan.skipped] == ([reason] if reason else [])


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ('(id: "u1", sortKey: PRICE)', None),
        ('(password: "x")', "secret_value"),
        ("(token: $t)", "secret_value"),
        ('(input: {list: [{apiKey: "x"}]})', "secret_value"),
        (f'(id: "{SESSION_VALUE}")', "secret_value"),
        (f'(id: "\\u{ord(SESSION_VALUE[0]):04x}{SESSION_VALUE[1:]}")', "secret_value"),
        (f'(id: "{JWT}")', "jwt"),
    ],
)
@pytest.mark.parametrize("in_url", [False, True], ids=["body", "url"])
def test_a_graphql_documents_own_arguments_are_judged(
    run: Run, tmp_path: Path, arguments: str, reason: str | None, in_url: bool
) -> None:
    document = f"query Viewer($t: ID) {{ viewer{arguments} {{ id }} }}"
    if in_url:
        query = f"query={quote(document, safe='')}"
        assert _reason_for(run, f"/graphql?{query}", {SESSION_VALUE}) == reason
        return
    body = {"operationName": "Viewer", "query": document}
    d, har = _own_run(tmp_path / "body", _get(f"{_SITE}/graphql", body=body, method="POST"))
    assert [s.reason for s in select(d, har, {SESSION_VALUE}).skipped] == (
        [reason] if reason else []
    )


def test_the_variables_of_a_graphql_url_are_judged_by_name(run: Run) -> None:
    for variables, reason in (({"a": {"password": "x"}}, "secret_value"), ({"a": 1}, None)):
        tail = f"/graphql?{_VIEWER_ARGUMENTS}&variables={quote(json.dumps(variables))}"
        assert _reason_for(run, tail) == reason


_LOGIN_PAGE = (
    '<form method="post" action="/enter"><input name="who">'
    '<input type="password" name="p"><button>Go</button></form>'
)


def _password_post(password: str, how: str) -> list[dict]:
    """The recorded requests of a login that posted *password*."""
    if how == "json":
        body = {"username": "ada", "password": password}
        return [_get(f"{_SITE}/login", body=body, method="POST")]
    if how == "refused":
        body = {"username": "ada", "password": password}
        return [_answering(_get(f"{_SITE}/login", body=body, method="POST"), {}, status=401)]
    if how == "graphql":
        body = {
            "operationName": "SignIn",
            "query": "mutation SignIn($password: String!) { signIn(password: $password) { id } }",
            "variables": {"password": password},
        }
        return [_get(f"{_SITE}/graphql", body=body, method="POST")]
    page = _get(f"{_SITE}/enter")
    page["response"]["headers"] = [{"name": "Content-Type", "value": "text/html"}]
    page["response"]["content"] = {"mimeType": "text/html", "text": _LOGIN_PAGE, "size": 100}
    post = _get(f"{_SITE}/enter", method="POST")
    post["request"]["postData"] = {
        "mimeType": "application/x-www-form-urlencoded",
        "text": f"who=ada&p={quote(password, safe='')}",
    }
    return [page, post]


@pytest.mark.parametrize("how", ["json", "refused", "graphql", "form"])
@pytest.mark.parametrize("password", ["pw:1", "hunter2 x", "correct horse battery"])
def test_a_typed_password_is_a_secret_whatever_its_length(
    tmp_path: Path, how: str, password: str
) -> None:
    login = _password_post(password, how)
    recorded = _own_run(tmp_path, *login)
    assert password in secret_values(*recorded)
    assert "ada" not in secret_values(*recorded)

    def viewer(value: object) -> dict:
        body = {**_QUERY, "variables": {"q": value}}
        return _get(f"{_SITE}/graphql", body=body, method="POST")

    for name, unsafe in (
        ("path", _get(f"{_SITE}/find/{quote(password, safe='')}")),
        ("query", _get(f"{_SITE}/find?q={quote(password)}")),
        ("body", viewer(password)),
        ("encoded", viewer(quote(password, safe=""))),
        ("inline", _inline(password)),
    ):
        plan = plan_for(*_own_run(tmp_path / name, *login, unsafe))
        reasons = {s.recording.endpoint_key: s.reason for s in plan.skipped}
        assert not any(i.recording.graphql or "/find" in i.url for i in plan.items), name
        assert "secret_value" in reasons.values(), name
    # Shorter than the substring length, it is matched only as a whole string.
    kept = plan_for(*_own_run(tmp_path / "kept", *login, viewer(f"x{password[:4]}")))
    assert [i.recording.endpoint_key for i in kept.items if i.recording.graphql] == [
        "POST /graphql (Viewer)"
    ]


def _inline(value: str) -> dict:
    query = f"query Viewer {{ viewer(q: {json.dumps(value)}) {{ id }} }}"
    body = {"operationName": "Viewer", "query": query}
    return _get(f"{_SITE}/graphql", body=body, method="POST")


def test_a_secret_escaped_another_way_in_a_graphql_body_is_found(tmp_path: Path) -> None:
    d, har = _own_run(tmp_path, _get(f"{_SITE}/graphql", body=_QUERY, method="POST"))
    text = json.dumps({**_QUERY, "variables": {"s": "PLACE"}})
    escaped = "".join(f"\\u{ord(c):04x}" for c in SESSION_VALUE)
    request = replace(har[0].request, post_data=text.replace("PLACE", escaped))
    plan = select(d, [replace(har[0], request=request)], {SESSION_VALUE})
    assert [s.reason for s in plan.skipped] == ["secret_value"]


def _header_secrets(tmp_path: Path, value: str) -> set[str]:
    recorded = _get(f"{_SITE}/api/me", headers=(("Authorization", value),))
    return secret_values(*_own_run(tmp_path, recorded))


def test_a_digests_public_parts_are_no_secrets(tmp_path: Path) -> None:
    public = 'realm="products", algorithm=SHA-256, qop="auth-int", nc=00000001, uri="/orders/all"'
    header = f'Digest username="adalovelace", {public}, cnonce="{SESSION_VALUE}"'
    found = _header_secrets(tmp_path, header)
    assert {"adalovelace", SESSION_VALUE} <= found
    assert not found & {"products", "SHA-256", "auth-int", "00000001", "/orders/all"}


def test_a_public_part_that_is_a_secret_elsewhere_stays_one(tmp_path: Path) -> None:
    same = _header_secrets(tmp_path / "a", 'Digest username="adalovelace", realm="adalovelace"')
    assert "adalovelace" in same
    # Another scheme's realm is not known to be public.
    assert "adalovelace" in _header_secrets(tmp_path / "b", 'Token realm="adalovelace"')


def test_a_long_header_value_is_read_in_linear_time(tmp_path: Path) -> None:
    started = time.monotonic()
    value = "aB3-" * 16_384
    assert value in _header_secrets(tmp_path, f"Bearer {value}")
    # Quadratic, this takes about 50 s; linear, a small part of one.
    assert time.monotonic() - started < 15


@pytest.mark.parametrize(
    ("password", "tail", "line"),
    [
        ("sesame", "/x?ref=open-sesame-now", "GET /x (query: ref={hidden})"),
        ("sesame", "/x?opensesame=price&sort=price", "GET /x (query: {hidden}, sort=price)"),
        ("sesame", "/find/opensesame/all", "GET /find/{hidden}/all"),
        ("sesame", "/find/opens%65same", "GET /find/{hidden}"),
        ("sesame", "/x?ref=Sesame", "GET /x (query: ref={hidden})"),
        ("open", "/x?ref=reopen", "GET /x (query: ref={hidden})"),
        # Three letters are in ordinary words by chance.
        ("ope", "/x?ref=reopen", "GET /x (query: ref=reopen)"),
    ],
)
def test_the_plan_and_the_progress_hide_a_recorded_secret(
    tmp_path: Path, password: str, tail: str, line: str
) -> None:
    login = _password_post(password, "json")
    plan = plan_for(*_own_run(tmp_path, *login, _get(f"{_SITE}{tail}")))
    assert f"  {line}" in describe_plan(plan)
    (item,) = plan.items
    assert describe_request(plan, 1, item) == f"[1/1] {line.partition(' (query')[0]}"
    # The key is the digest's own, by which an answer finds its row.
    assert "{hidden}" not in item.recording.endpoint_key


def test_a_skipped_line_hides_a_recorded_secret_too(tmp_path: Path) -> None:
    login = _password_post("sesame", "json")
    query = {"operationName": "OpenSesame", "query": "mutation OpenSesame { a }"}
    opened = {"operationName": "Opensesame", "query": "mutation Opensesame { a }"}
    posts = [_get(f"{_SITE}/graphql", body=body, method="POST") for body in (query, opened)]
    recorded = _own_run(tmp_path, *login, _get(f"{_SITE}/find/sesame"), *posts)
    lines = describe_plan(plan_for(*recorded))
    assert "  GET /find/{hidden}: secret_value" in lines
    # A capital changes nothing for a reader of the screen.
    assert "opensesame" not in "\n".join(lines).casefold()
    assert lines.count("  POST /graphql ({hidden}): not_a_query") == 2


def test_the_missing_user_agent_error_hides_a_recorded_secret(tmp_path: Path) -> None:
    bare = _get(f"{_SITE}/open-Sesame")
    bare["request"]["headers"] = []
    with pytest.raises(MissingUserAgentError, match=r"GET /\{hidden\}: ") as raised:
        plan_for(*_own_run(tmp_path, *_password_post("sesame", "json"), bare))
    assert "sesame" not in str(raised.value).casefold()


def test_a_secret_across_segments_hides_the_path(run: Run) -> None:
    d, entries = run
    plan = select(d, entries, {"/api/catalog"})
    assert "  GET /{hidden}: secret_value" in describe_plan(plan)


def test_the_plans_repr_holds_no_secret(run: Run) -> None:
    d, entries = run
    assert "Zebra-secret-1" not in repr(select(d, entries, {"Zebra-secret-1"}))


@pytest.mark.parametrize("value", ["true", "False", "on", "OFF", "yes", "no", "0", "1"])
def test_a_flag_under_a_passwords_name_is_no_password(tmp_path: Path, value: str) -> None:
    flag = _get(f"{_SITE}/settings", body={"password": value}, method="POST")
    assert value not in secret_values(*_own_run(tmp_path / "flag", flag))
    # What was typed into a login form's password field is one, whatever it is.
    assert value in secret_values(*_own_run(tmp_path / "form", *_password_post(value, "form")))


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"query": 'query Viewer($pw: String = "x") { viewer(p: $pw) { id } }'}, "secret_value"),
        ({"query": "query Viewer($pw: String) { viewer(p: $pw) { id } }"}, None),
        ({**_QUERY, "variables": json.dumps({"pw": "x9"})}, "secret_value"),
        ({**_QUERY, "variables": json.dumps({"q": "hunter2"})}, "secret_value"),
        ({**_QUERY, "variables": json.dumps({"id": "u1"})}, None),
        ({**_QUERY, "variables": "{not json"}, None),
        ({"query": 'query Viewer { user(login: "ada") { id } }'}, None),
        ({**_QUERY, "variables": {"login": "ada"}}, None),
        ({**_QUERY, "variables": {"loginToken": "x"}}, "secret_value"),
        ({**_QUERY, "variables": {"next": "/cb?login=x"}}, "secret_value"),
    ],
)
def test_what_a_graphql_body_declares_and_carries_is_judged(
    tmp_path: Path, body: dict, reason: str | None
) -> None:
    d, har = _own_run(tmp_path, _get(f"{_SITE}/graphql", body=body, method="POST"))
    plan = select(d, har, set(), passwords={"hunter2"})
    assert [s.reason for s in plan.skipped] == ([reason] if reason else [])


@pytest.mark.parametrize(
    ("name", "withheld"),
    [
        ("X-Requested-With", ("X-Requested-With",)),
        ("x-requested-with", ("x-requested-with",)),
        ("Referer", ()),
        ("Origin", ()),
    ],
)
def test_x_requested_with_is_a_withheld_header(tmp_path: Path, name: str, withheld: tuple) -> None:
    sent = _get(f"{_SITE}/api/me", headers=((name, "XMLHttpRequest"),))
    (item,) = plan_for(*_own_run(tmp_path, sent)).items
    assert item.recording.withheld_headers == withheld


def test_the_withheld_headers_are_sorted_with_the_custom_ones(tmp_path: Path) -> None:
    headers = (("X-Requested-With", "XMLHttpRequest"), ("X-Store", "a"), ("X-Zone", "b"))
    (item,) = plan_for(*_own_run(tmp_path, _get(f"{_SITE}/api/me", headers=headers))).items
    assert item.recording.withheld_headers == ("X-Requested-With", "X-Store", "X-Zone")


@pytest.mark.parametrize(
    "name",
    [
        *("If-None-Match", "if-modified-since", "If-Match", "If-Unmodified-Since", "If-Range"),
        *("Range", "Purpose", "Sec-Purpose", "DNT", "Sec-GPC", "Save-Data"),
        *("traceparent", "tracestate", "baggage", "sentry-trace"),
        *("DPR", "Device-Memory", "Downlink", "ECT", "RTT", "Viewport-Width", "Width"),
        *("TE", "Service-Worker", "Service-Worker-Navigation-Preload"),
        *("X-Client-Data", "Available-Dictionary"),
    ],
)
def test_a_header_the_browser_adds_by_itself_is_not_withheld(tmp_path: Path, name: str) -> None:
    refused = _get(f"{_SITE}/api/me", headers=((name, "1"),))
    (item,) = plan_for(*_own_run(tmp_path, refused)).items
    assert (item.recording.withheld_headers, item.recording.withheld_unnamed) == ((), 0)


def test_a_csrf_header_is_withheld(tmp_path: Path) -> None:
    sent = _get(f"{_SITE}/api/me", headers=(("X-CSRF-Token", "c1"), ("If-None-Match", "e1")))
    (item,) = plan_for(*_own_run(tmp_path, sent)).items
    assert item.recording.withheld_headers == ("X-CSRF-Token",)


def test_a_withheld_header_whose_name_is_not_shown_is_counted(tmp_path: Path) -> None:
    # The digest drops the first, which holds an id, and prints the second nowhere.
    hidden = (("X-Acct-48213377", "a"), ("x-acct-48213377", "a"), ("X-Kq7ZpWm3Rt9Lx2", "b"))
    recorded = _get(f"{_SITE}/api/me", headers=(*hidden, ("X-Store", "c")))
    (item,) = plan_for(*_own_run(tmp_path, recorded)).items
    assert item.recording.withheld_headers == ("X-Store",)
    assert item.recording.withheld_unnamed == 2
