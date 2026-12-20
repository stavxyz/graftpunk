"""Which recorded requests the logged-out probe replays without the session."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from graftpunk.devtools.probe_secrets import plan_for, secret_values
from graftpunk.har.digest import RunDigest, flagged_values_of
from graftpunk.har.graphql import UNPARSED
from graftpunk.har.parser import HAREntry
from graftpunk.har.probe_select import (
    UNSAFE_SEGMENTS,
    MissingUserAgentError,
    ProbePlan,
    describe_plan,
    looks_like_jwt,
    select,
)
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
        TOKEN_CHECK: "jwt",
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
        ("?extensions=%7B%22other%22%3A1%7D", None),
        ("?extensions=not-json", None),
    ],
)
def test_a_get_on_a_graphql_path_is_read_as_graphql(
    run: Run, query: str, reason: str | None
) -> None:
    d, entries = run
    entries = _with_url(entries, CATALOG, f"https://myshop.example/api/GraphQL{query}")
    assert _reasons(select(d, entries, set())).get(CATALOG) == reason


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


def test_a_recording_whose_url_left_the_scope_is_skipped(run: Run) -> None:
    d, entries = run
    entries = list(entries)
    request = replace(entries[CATALOG].request, url="https://elsewhere.example/api/catalog")
    entries[CATALOG] = replace(entries[CATALOG], request=request)
    assert _reasons(select(d, entries, set()))[CATALOG] == "off_scope_host"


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
def test_looks_like_jwt(text: str, jwt: bool) -> None:
    assert looks_like_jwt(text) is jwt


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
    assert lines[-4:] == [
        "These requests go to the live site from this machine.",
        "No cookies or credentials are sent.",
        "URLs and GraphQL variables are sent as recorded and may hold account ids.",
        "The site may log them or rate-limit this address.",
    ]
    assert SESSION_VALUE not in "\n".join(lines) and JWT not in "\n".join(lines)
