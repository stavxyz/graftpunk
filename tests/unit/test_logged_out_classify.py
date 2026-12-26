"""har/logged_out.py: classifying a logged-out answer against the logged-in recording."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from graftpunk.har.documents import is_json_media_type, rejected_status
from graftpunk.har.logged_out import (
    Location,
    LoggedInRecording,
    LoggedOutEntry,
    LoginSignal,
    NotProbed,
    ProbeClass,
    ProbeResponse,
    classify,
    entries_from,
    run_facts,
    runtime_catches,
    runtime_raises,
)

LOGIN_FORM = '<form><input name="u"><input type="password" name="p"></form>'
FILLED = '{"data": {"viewer": {"id": "u1"}, "orders": [{"id": "o1"}]}}'


def _rec(**kw: Any) -> LoggedInRecording:
    values: dict[str, Any] = {
        "endpoint_key": "GET /api/me",
        "entry_index": 0,
        "method": "GET",
        "graphql": False,
        "status": 200,
        "media_type": "application/json",
        "body": '{"id": "u1"}',
        "body_size": 12,
    }
    values.update(kw)
    return LoggedInRecording(**values)


def _resp(**kw: Any) -> ProbeResponse:
    values: dict[str, Any] = {
        "first_status": 200,
        "first_location": "",
        "final_status": 200,
        "final_url": "https://myshop.example/api/me",
        "media_type": "application/json",
        "text": "{}",
        "body_length": 2,
    }
    values.update(kw)
    return ProbeResponse(**values)


@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_are_rejected(status: int) -> None:
    entry = classify(_resp(first_status=status, final_status=status), _rec())
    assert (entry.probe_class, entry.login_signal, entry.final_status) == ("rejected", None, status)


def test_a_login_page_served_with_403_is_rejected() -> None:
    entry = classify(_resp(final_status=403, media_type="text/html", text=LOGIN_FORM), _rec())
    assert entry.probe_class == "rejected"


def test_an_offsite_redirect_keeps_the_target_host() -> None:
    entry = classify(
        _resp(
            first_status=302,
            first_location="https://elsewhere.example/landing?ref=promo",
            final_status=302,
            offsite_host="elsewhere.example",
        ),
        _rec(),
    )
    assert entry.probe_class == "redirect_offsite"
    assert entry.offsite_host == "elsewhere.example"
    assert entry.location == Location("https", "elsewhere.example", "/landing")


def test_a_login_form_below_400_is_login_page_with_signal_login_form() -> None:
    entry = classify(
        _resp(
            first_status=302,
            first_location="https://myshop.example/login",
            final_url="https://myshop.example/login",
            media_type="text/html",
            text=LOGIN_FORM,
        ),
        _rec(),
    )
    assert (entry.probe_class, entry.login_signal) == ("login_page", "login_form")
    assert entry.location == Location("https", "myshop.example", "/login")


def test_a_page_ending_on_an_auth_path_is_login_page_with_signal_auth_path() -> None:
    entry = classify(
        _resp(
            final_url="https://myshop.example/sso/start",
            media_type="text/html",
            text="<p>Continue</p>",
        ),
        _rec(),
    )
    assert (entry.probe_class, entry.login_signal) == ("login_page", "auth_path")


def test_json_on_an_auth_path_is_not_a_login_page() -> None:
    entry = classify(_resp(final_url="https://myshop.example/login", text='{"id": "u2"}'), _rec())
    assert entry.probe_class == "same_as_logged_in"


@pytest.mark.parametrize(
    ("status", "retry_after", "expected"),
    [
        (429, False, "rate_limited"),
        (503, True, "rate_limited"),
        (503, False, "server_error"),
        (500, False, "server_error"),
        (404, False, "not_found"),
    ],
)
def test_status_classes(status: int, retry_after: bool, expected: str) -> None:
    entry = classify(_resp(final_status=status, retry_after=retry_after), _rec())
    assert entry.probe_class == expected


def test_errors_with_null_data_are_graphql_error() -> None:
    rec = _rec(method="POST", graphql=True, body=FILLED)
    assert (
        classify(_resp(text='{"errors": [{"message": "x"}], "data": null}'), rec).probe_class
        == "graphql_error"
    )
    assert (
        classify(_resp(text='{"errors": [{"message": "x"}]}'), rec).probe_class == "graphql_error"
    )
    assert classify(_resp(text='{"errors": [], "data": null}'), rec).probe_class != "graphql_error"


def test_emptied_paths_are_empty_data_in_recorded_order() -> None:
    entry = classify(_resp(text='{"data": {"viewer": null, "orders": []}}'), _rec(body=FILLED))
    assert entry.probe_class == "empty_data"
    assert (entry.emptied_paths, entry.emptied_lists) == (("data.viewer",), ("data.orders",))
    assert entry.emptied_count == 2


def test_a_missing_path_counts_as_emptied() -> None:
    entry = classify(_resp(text='{"data": {"viewer": {}}}'), _rec(body=FILLED))
    assert entry.emptied_paths == ("data.viewer", "data.orders")


def test_a_path_still_holding_a_value_is_not_empty_data() -> None:
    entry = classify(
        _resp(text='{"data": {"viewer": null, "orders": [{"id": "o2"}]}}'), _rec(body=FILLED)
    )
    assert entry.probe_class == "other"


def test_the_walk_stops_at_depth_three() -> None:
    rec = _rec(body='{"a": {"b": {"c": {"d": 1}}}}')
    assert classify(_resp(text='{"a": {"b": {"c": {"d": null}}}}'), rec).probe_class == "other"


def test_an_emptied_name_that_reads_as_a_value_is_counted_not_stored() -> None:
    entry = classify(
        _resp(text="{}"), _rec(body='{"Zq9XkLmPwR4t7Bv2Hn8Ks3Jd": {"a": 1}, "data": 1}')
    )
    assert (entry.probe_class, entry.emptied_paths, entry.emptied_count) == (
        "empty_data",
        ("data",),
        2,
    )


@pytest.mark.parametrize("text", ['[{"id": 1}]', "null", '"ok"', "true"])
def test_a_top_level_answer_that_is_not_an_object_is_not_empty_data(text: str) -> None:
    rec = _rec(body='{"data": {"viewer": {"id": "u1"}}}')
    assert classify(_resp(text=text), rec).probe_class == "other"


def test_a_top_level_array_on_both_sides_is_compared_by_shape() -> None:
    rec = _rec(body='[{"id": "a1"}]')
    assert classify(_resp(text='[{"id": "b2"}]'), rec).probe_class == "same_as_logged_in"
    assert classify(_resp(text="[]"), rec).probe_class == "other"


def test_html_where_the_recording_was_not_html() -> None:
    html = _resp(media_type="text/html", text="<p>Print</p>")
    assert classify(html, _rec()).probe_class == "html_for_non_html"
    assert classify(html, _rec(media_type="text/html", body="<p>x</p>")).probe_class == "other"


def test_the_same_shape_is_same_as_logged_in() -> None:
    rec = _rec(body='{"items": [{"sku": "a1"}]}')
    assert (
        classify(_resp(text='{"items": [{"sku": "b2"}]}'), rec).probe_class == "same_as_logged_in"
    )


def test_a_recording_without_a_readable_body_is_other() -> None:
    assert classify(_resp(text='{"id": "u2"}'), _rec(body=None)).probe_class == "other"
    assert classify(_resp(text='{"id": "u2"}'), _rec(body="{not json")).probe_class == "other"


def test_anything_else_is_other_with_its_media_type() -> None:
    entry = classify(_resp(media_type="text/plain", text="hello"), _rec())
    assert (entry.probe_class, entry.media_type) == ("other", "text/plain")


def test_cut_json_is_other() -> None:
    assert classify(_resp(text='{"items": [', body_length=262144), _rec()).probe_class == "other"


def test_not_probed_carries_its_reason_and_no_response_fact() -> None:
    entry = classify(NotProbed("secret_value"), _rec())
    assert (
        entry.probe_class,
        entry.not_probed,
        entry.first_status,
        entry.final_status,
        entry.body_length,
    ) == (None, "secret_value", None, None, None)


def test_the_entry_keeps_the_recordings_identity() -> None:
    entry = classify(
        _resp(final_status=401),
        _rec(
            endpoint_key="POST /graphql (Viewer)",
            entry_index=7,
            method="POST",
            graphql=True,
            body_size=99,
        ),
    )
    assert (
        entry.endpoint_key,
        entry.entry_index,
        entry.method,
        entry.graphql,
        entry.recorded_size,
    ) == ("POST /graphql (Viewer)", 7, "POST", True, 99)


def test_the_location_is_templated_and_drops_the_query() -> None:
    entry = classify(
        _resp(
            first_status=302,
            first_location="https://myshop.example/orders/12345678?next=/x",
            final_url="https://myshop.example/orders/12345678",
        ),
        _rec(),
    )
    assert entry.location == Location("https", "myshop.example", "/orders/{order_id}")


@pytest.mark.parametrize(
    ("probe_class", "signal", "caught"),
    [
        ("rejected", None, True),
        ("login_page", "login_form", True),
        ("login_page", "auth_path", False),
        ("empty_data", None, False),
        ("html_for_non_html", None, False),
        ("same_as_logged_in", None, False),
    ],
)
def test_runtime_catches(probe_class: ProbeClass, signal: LoginSignal | None, caught: bool) -> None:
    entry = LoggedOutEntry(
        "GET /a", 0, "GET", False, 1, probe_class=probe_class, login_signal=signal
    )
    assert runtime_catches(entry) is caught
    assert runtime_catches(entry, "request_text") is (probe_class == "rejected")


_REJECTED = ("SessionRejectedError", "SessionRejectedError")
_FORM = {"final_status": 200, "media_type": "text/html", "holds_login_form": True}
_CUT_HTML = {"final_status": 200, "media_type": "text/html", "cut": True}


@pytest.mark.parametrize(
    ("kw", "json_answer", "text_answer"),
    [
        ({"probe_class": "rejected"}, "SessionRejectedError", "SessionRejectedError"),
        ({"probe_class": "login_page", "login_signal": "login_form"}, "SessionRejectedError", None),
        (
            {"probe_class": "login_page", "login_signal": "auth_path"},
            "UnexpectedResponseError",
            None,
        ),
        ({"probe_class": "html_for_non_html"}, "UnexpectedResponseError", None),
        (
            {"probe_class": "other", "final_status": 200, "media_type": "text/plain"},
            "UnexpectedResponseError",
            None,
        ),
        (
            {"probe_class": "other", "final_status": 200, "media_type": "application/json"},
            None,
            None,
        ),
        ({"probe_class": "rate_limited", "final_status": 429}, None, None),
        ({"probe_class": "not_found", "final_status": 404}, None, None),
        ({"probe_class": "server_error", "final_status": 500}, None, None),
        ({"probe_class": "redirect_offsite", "offsite_host": "elsewhere.example"}, None, None),
        ({"probe_class": "same_as_logged_in"}, None, None),
        ({"not_probed": "request_failed"}, None, None),
        ({"probe_class": "other", **_FORM}, "SessionRejectedError", None),
        ({"probe_class": "html_for_non_html", **_FORM}, "SessionRejectedError", None),
        (
            {"probe_class": "login_page", "login_signal": "auth_path", **_FORM},
            "SessionRejectedError",
            None,
        ),
        ({"probe_class": "other", **_FORM, "cut": True}, None, None),
        ({"probe_class": "server_error", **_FORM, "final_status": 500}, None, None),
        ({"probe_class": "redirect_offsite", **_FORM, "final_status": 302}, None, None),
        ({"probe_class": "other", **_FORM, "final_status": 302, "unfollowed": True}, None, None),
        ({"probe_class": "rejected", "media_type": "text/html", "cut": True}, *_REJECTED),
        ({"probe_class": "login_page", "login_signal": "login_form", **_CUT_HTML}, None, None),
        ({"probe_class": "login_page", "login_signal": "auth_path", **_CUT_HTML}, None, None),
        ({"probe_class": "html_for_non_html", **_CUT_HTML}, None, None),
        ({"probe_class": "other", **_CUT_HTML}, None, None),
        (
            {"probe_class": "other", **_CUT_HTML, "media_type": "text/event-stream"},
            "UnexpectedResponseError",
            None,
        ),
    ],
)
def test_runtime_raises(
    kw: dict[str, Any], json_answer: str | None, text_answer: str | None
) -> None:
    entry = LoggedOutEntry("GET /a", 0, "GET", False, 1, **kw)
    assert runtime_raises(entry, "request_json") == json_answer
    assert runtime_raises(entry, "request_text") == text_answer


def test_a_status_error_comes_before_the_body_at_runtime() -> None:
    html = LoggedOutEntry(
        "GET /a", 0, "GET", False, 1, probe_class="html_for_non_html", final_status=400
    )
    assert runtime_raises(html, "request_json") is None
    other = LoggedOutEntry(
        "GET /a", 0, "GET", False, 1, probe_class="other", final_status=410, media_type="text/plain"
    )
    assert runtime_raises(other, "request_json") is None


def test_an_entry_with_a_class_and_a_reason_is_refused() -> None:
    with pytest.raises(ValueError):
        LoggedOutEntry("GET /a", 0, "GET", False, 1, probe_class="rejected", not_probed="method")
    with pytest.raises(ValueError):
        LoggedOutEntry(
            "GET /a", 0, "GET", False, 1, probe_class="rejected", login_signal="login_form"
        )
    with pytest.raises(ValueError):
        LoggedOutEntry("GET /a", 0, "GET", False, 1, not_probed="method", final_status=200)
    with pytest.raises(ValueError):
        LoggedOutEntry("GET /a", 0, "GET", False, 1)
    with pytest.raises(ValueError):
        LoggedOutEntry("GET /a", 0, "GET", False, 1, not_probed="method", redirects=1)
    with pytest.raises(ValueError):
        LoggedOutEntry("GET /a", 0, "GET", False, 1, not_probed="method", holds_login_form=True)
    with pytest.raises(ValueError):
        LoggedOutEntry("GET /a", 0, "GET", False, 1, probe_class="rejected", unfollowed=True)


def test_a_login_page_without_a_signal_is_refused() -> None:
    with pytest.raises(ValueError, match="login signal"):
        LoggedOutEntry("GET /a", 0, "GET", False, 1, probe_class="login_page")


def test_entries_from_puts_skips_first() -> None:
    skip, probed = _rec(endpoint_key="GET /logout", entry_index=16), _rec(entry_index=0)
    entries = entries_from(
        [(skip, "logout_url")], [(probed, _resp(first_status=401, final_status=401))]
    )
    assert [(e.entry_index, e.not_probed, e.probe_class) for e in entries] == [
        (16, "logout_url", None),
        (0, None, "rejected"),
    ]


def test_run_facts_reduces_the_responses() -> None:
    facts = run_facts(
        [
            _resp(headers_sent=("User-Agent", "Host"), proxy_used=False),
            NotProbed("request_failed"),
            _resp(headers_sent=("user-agent", "Accept-Encoding"), proxy_used=True),
        ]
    )
    assert [n.lower() for n in facts.headers_sent] == ["accept-encoding", "host", "user-agent"]
    assert facts.headers_sent[2] == "User-Agent"
    assert facts.proxy_used is True
    assert run_facts([NotProbed("request_failed")]).proxy_used is False


@pytest.mark.parametrize(
    ("status", "rejected"), [(401, True), (403, True), (400, False), (200, False)]
)
def test_rejected_status(status: int, rejected: bool) -> None:
    assert rejected_status(status) is rejected


@pytest.mark.parametrize(
    ("content_type", "is_json"),
    [
        ("application/json", True),
        ("application/vnd.api+JSON; charset=utf-8", True),
        ("text/html", False),
        ("", False),
    ],
)
def test_is_json_media_type(content_type: str, is_json: bool) -> None:
    assert is_json_media_type(content_type) is is_json


def test_an_emptied_path_with_a_dotted_key_is_counted_not_stored() -> None:
    entry = classify(
        _resp(text='{"data": {"other": 1}}'),
        _rec(body='{"data": {"user.name": "a", "viewer": {"id": "u1"}}}'),
    )
    assert entry.probe_class == "empty_data"
    assert entry.emptied_paths == ("data.viewer",)
    assert entry.emptied_count == 2


_NO_BASELINE = {"status": None, "media_type": "", "body": None, "body_size": 0}


@pytest.mark.parametrize(
    ("answer", "with_baseline"),
    [
        ({"text": '{"id": "u2"}'}, "same_as_logged_in"),
        ({"text": "{}"}, "empty_data"),
        ({"media_type": "text/html", "text": "<p>Print</p>"}, "html_for_non_html"),
    ],
)
def test_nothing_is_claimed_against_a_baseline_the_run_lacks(
    answer: dict[str, Any], with_baseline: str
) -> None:
    assert classify(_resp(**answer), _rec()).probe_class == with_baseline
    assert classify(_resp(**answer), _rec(**_NO_BASELINE)).probe_class == "other"


def test_the_entry_keeps_the_baselines_status_and_media_type() -> None:
    entry = classify(_resp(), _rec(status=206, media_type="application/json"))
    assert (entry.recorded_status, entry.recorded_media_type) == (206, "application/json")
    bare = classify(_resp(), _rec(**_NO_BASELINE))
    assert (bare.recorded_status, bare.recorded_media_type, bare.recorded_size) == (None, "", 0)


@pytest.mark.parametrize(
    ("recorded", "answer", "is_list"),
    [
        ('[{"id": 1}]', "[]", True),
        ('[{"id": 1}]', "null", False),
        ('[{"id": 1}]', "{}", False),
        ('{"id": 1}', "[]", False),
    ],
)
def test_only_a_list_answered_as_an_empty_list_is_an_emptied_list(
    recorded: str, answer: str, is_list: bool
) -> None:
    entry = classify(_resp(text=f'{{"x": {answer}}}'), _rec(body=f'{{"x": {recorded}}}'))
    assert (entry.probe_class, entry.emptied_count) == ("empty_data", 1)
    named = ((), ("x",)) if is_list else (("x",), ())
    assert (entry.emptied_paths, entry.emptied_lists) == named


@pytest.mark.parametrize(
    ("live", "dead"),
    [
        ('{"a": {"b": {"c": [{"id": 1}], "n": 1}}}', '{"a": {"b": {"c": [], "n": 1}}}'),
        ('{"a": [[{"b": {"id": "u1"}}]]}', '{"a": [[{"b": null}]]}'),
        ('{"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}}', '{"a": {"b": {"c": {"d": {"e": {}}}}}}'),
    ],
)
def test_a_difference_below_the_display_depth_is_no_same_answer(live: str, dead: str) -> None:
    assert classify(_resp(text=dead), _rec(body=live)).probe_class == "other"
    assert classify(_resp(text=live), _rec(body=live)).probe_class == "same_as_logged_in"


def test_a_very_deep_answer_is_classed() -> None:
    deep = '{"a":' * 900 + "1" + "}" * 900
    assert classify(_resp(text=deep), _rec(body=deep)).probe_class in {
        "same_as_logged_in",
        "other",
    }


@pytest.mark.parametrize(
    "kw",
    [
        {"media_type": "text/html", "text": "", "final_url": "https://myshop.example/login"},
        {"media_type": "text/html", "text": LOGIN_FORM},
        {"media_type": "text/html", "text": "<p>Moved</p>"},
        {"text": "{}"},
        {"text": '{"id": "u2"}'},
    ],
)
def test_a_redirect_that_was_not_followed_is_no_page(kw: dict[str, Any]) -> None:
    entry = classify(_resp(first_status=302, final_status=302, unfollowed=True, **kw), _rec())
    assert (entry.probe_class, entry.login_signal, entry.unfollowed) == ("other", None, True)
    assert runtime_raises(entry, "request_json") is None
    assert runtime_raises(entry, "request_text") is None


def test_the_entry_keeps_the_request_and_the_last_redirect() -> None:
    answer = _resp(
        first_status=301,
        first_location="https://myshop.example/start",
        final_status=302,
        final_location="https://api.myshop.example/orders/12345678?next=/x",
        redirects=1,
        unfollowed=True,
    )
    rec = _rec(host="myshop.example", withheld_headers=("X-Shop-Client",), withheld_unnamed=2)
    entry = classify(answer, rec)
    assert entry.withheld_unnamed == 2
    assert classify(NotProbed("over_limit"), rec).withheld_unnamed == 2
    assert entry.final_location == Location("https", "api.myshop.example", "/orders/{order_id}")
    assert (entry.redirects, entry.host, entry.withheld_headers) == (
        1,
        "myshop.example",
        ("X-Shop-Client",),
    )


def test_a_key_past_the_twelfth_is_compared() -> None:
    flags = {f"flag{letter}": True for letter in "ABCDEFGHIJKL"}
    rec = _rec(body=json.dumps({**flags, "user": {"id": "u1"}}))
    dead = classify(_resp(text=json.dumps({**flags, "user": None})), rec)
    assert dead.probe_class == "other"
    alive = classify(_resp(text=json.dumps({**flags, "user": {"id": "u2"}})), rec)
    assert alive.probe_class == "same_as_logged_in"


def test_a_login_form_the_recording_holds_too_is_no_login_page() -> None:
    page = _resp(media_type="text/html", text=f"<h1>Hi</h1>{LOGIN_FORM}")
    with_modal = _rec(media_type="text/html", body=f"<h1>Hello Ada</h1>{LOGIN_FORM}")
    entry = classify(page, with_modal)
    assert (entry.probe_class, entry.login_signal, entry.holds_login_form) == ("other", None, True)
    assert runtime_raises(entry, "request_json") == "SessionRejectedError"
    without = _rec(media_type="text/html", body="<h1>Hello Ada</h1>")
    assert classify(page, without).login_signal == "login_form"
    # A redirect to the login page still says so.
    at_login = replace(page, final_url="https://myshop.example/login")
    assert classify(at_login, with_modal).login_signal == "auth_path"


def test_graphql_errors_the_recording_holds_too_are_no_graphql_error() -> None:
    errors = '{"errors": [{"message": "x"}], "data": null}'
    rec = _rec(method="POST", graphql=True, body=errors)
    assert classify(_resp(text=errors), rec).probe_class == "same_as_logged_in"


def test_a_session_id_on_the_login_path_does_not_hide_it() -> None:
    entry = classify(
        _resp(
            final_url="https://myshop.example/login;jsessionid=AB12",
            media_type="text/html",
            text="<p>go</p>",
        ),
        _rec(),
    )
    assert (entry.probe_class, entry.login_signal) == ("login_page", "auth_path")


def test_the_entry_keeps_the_final_path_templated() -> None:
    entry = classify(
        _resp(
            first_status=302,
            first_location="https://myshop.example/welcome",
            final_url="https://myshop.example/login/12345678;jsessionid=AB12?next=/x",
        ),
        _rec(),
    )
    assert entry.location == Location("https", "myshop.example", "/welcome")
    assert "12345678" not in entry.final_path and "AB12" not in entry.final_path
    assert entry.final_path.startswith("/login/{") and "next" not in entry.final_path


@pytest.mark.parametrize("cut", [True, False])
def test_the_entry_says_whether_the_answer_was_cut(cut: bool) -> None:
    assert classify(_resp(cut=cut), _rec()).cut is cut


@pytest.mark.parametrize(
    ("kw", "holds"),
    [
        ({"media_type": "text/html", "text": LOGIN_FORM}, True),
        ({"media_type": "text/html", "text": LOGIN_FORM, "final_status": 403}, True),
        ({"media_type": "", "text": LOGIN_FORM}, True),
        ({"media_type": "text/html", "text": "<p>Hi</p>"}, False),
        # request_json reads this one as JSON, never as a page.
        ({"media_type": "application/json", "text": json.dumps(LOGIN_FORM)}, False),
    ],
)
def test_the_entry_says_whether_the_answer_held_a_login_form(
    kw: dict[str, Any], holds: bool
) -> None:
    assert classify(_resp(**kw), _rec()).holds_login_form is holds
