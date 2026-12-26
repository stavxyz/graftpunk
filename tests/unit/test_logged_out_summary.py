"""har/logged_out.py: the ranking and every display line."""

from __future__ import annotations

from typing import Any

import pytest

from graftpunk.har.logged_out import (
    Location,
    LoggedOut,
    LoggedOutEntry,
    describe,
    describe_summary,
    summarize,
)


def _e(probe_class: Any = None, **kw: Any) -> LoggedOutEntry:
    values: dict[str, Any] = {
        "endpoint_key": "GET /api/me",
        "entry_index": 0,
        "method": "GET",
        "graphql": False,
        "recorded_size": 100,
        "recorded_status": 200,
        "recorded_media_type": "application/json",
        "recorded_json": True,
        "emptied_check": "empty" if kw.get("emptied_paths") else None,
    }
    values.update(kw)
    return LoggedOutEntry(probe_class=probe_class, **values)


def _out(*entries: LoggedOutEntry) -> LoggedOut:
    return LoggedOut(1, "2026-11-27T00:00:00Z", (), False, tuple(entries))


def test_counts_per_class_and_reason() -> None:
    s = summarize(
        _out(
            _e("rejected"),
            _e("rejected", entry_index=1),
            _e("empty_data", entry_index=2),
            _e(not_probed="not_a_query", entry_index=3),
        )
    )
    assert s.counts == {"rejected": 2, "empty_data": 1}
    assert s.not_probed == {"not_a_query": 1}


def test_the_suggested_check_is_the_smallest_caught_get() -> None:
    small = _e(
        "login_page",
        login_signal="login_form",
        endpoint_key="GET /account",
        entry_index=5,
        recorded_size=300,
    )
    s = summarize(
        _out(
            _e("rejected", recorded_size=900),
            small,
            _e("rejected", method="POST", entry_index=6, recorded_size=10),
            _e("empty_data", graphql=True, entry_index=7),
            _e("rejected", entry_index=8, recorded_size=20, recorded_media_type="text/html"),
            _e("rejected", entry_index=9, recorded_size=20, recorded_status=None),
            _e("rejected", entry_index=10, recorded_size=20, recorded_status=403),
            _e("rejected", entry_index=11, recorded_size=20, recorded_json=False),
        )
    )
    assert s.suggested == small


def test_a_size_tie_goes_to_the_earlier_entry() -> None:
    first = _e("rejected", entry_index=1)
    assert summarize(_out(_e("rejected", entry_index=4), first)).suggested == first


def test_without_a_caught_get_the_graphql_empty_data_with_fewest_paths_wins() -> None:
    fewest = _e(
        "empty_data",
        method="POST",
        graphql=True,
        entry_index=9,
        emptied_paths=("data.viewer",),
        emptied_count=1,
    )
    s = summarize(
        _out(
            _e(
                "empty_data",
                method="POST",
                graphql=True,
                entry_index=2,
                emptied_paths=("data.cart",),
                emptied_count=3,
            ),
            fewest,
            _e("login_page", login_signal="auth_path", entry_index=1),
        )
    )
    assert s.suggested == fewest


@pytest.mark.parametrize("kw", [{"recorded_json": False}, {"emptied_check": None}])
def test_an_emptied_path_that_proves_nothing_is_not_suggested(kw: dict[str, Any]) -> None:
    entry = _e("empty_data", graphql=True, emptied_paths=("data.count",), emptied_count=1, **kw)
    assert summarize(_out(entry)).suggested is None


def test_no_candidate_means_no_suggestion() -> None:
    s = summarize(
        _out(_e("same_as_logged_in"), _e("login_page", login_signal="auth_path", entry_index=1))
    )
    assert s.suggested is None
    assert describe_summary(s)[1] == ("suggested session check: none chosen")


def test_every_probed_endpoint_rejected_warns_of_bot_defence() -> None:
    assert summarize(_out(_e("rejected"), _e(not_probed="method", entry_index=1))).client_refused
    assert not summarize(_out(_e("rejected"), _e("other", entry_index=1))).client_refused
    assert not summarize(_out(_e(not_probed="method"))).client_refused


@pytest.mark.parametrize(
    ("entry", "line"),
    [
        (
            _e("rejected", first_status=401, final_status=401, media_type="application/json"),
            "logged out: 401 application/json, rejected",
        ),
        (
            _e(
                "login_page",
                login_signal="login_form",
                first_status=302,
                location=Location("https", "myshop.example", "/login"),
                final_status=200,
                media_type="text/html",
            ),
            "logged out: 302 to /login, then 200 text/html, login_page (login_form)",
        ),
        (
            _e(
                "redirect_offsite",
                first_status=302,
                final_status=302,
                offsite_host="elsewhere.example",
                location=Location("https", "elsewhere.example", "/landing"),
            ),
            "logged out: 302 to elsewhere.example, redirect_offsite",
        ),
        (
            _e(
                "empty_data",
                first_status=200,
                final_status=200,
                media_type="application/json",
                emptied_paths=("data.viewer", "data.orders"),
                emptied_count=2,
            ),
            "logged out: 200 application/json, empty_data (data.viewer, data.orders)",
        ),
        (
            _e(
                "empty_data",
                first_status=200,
                final_status=200,
                media_type="application/json",
                emptied_paths=("data",),
                emptied_count=2,
            ),
            "logged out: 200 application/json, empty_data (data, 1 more)",
        ),
        (
            _e(
                "empty_data",
                first_status=200,
                final_status=200,
                emptied_paths=(),
                emptied_count=2,
            ),
            "logged out: 200, empty_data (2 not shown)",
        ),
        (
            _e(
                "other",
                first_status=302,
                final_status=302,
                location=Location("https", "myshop.example", "/x"),
                media_type="text/html",
            ),
            "logged out: 302 to /x, text/html, other",
        ),
        (
            _e(
                "redirect_offsite",
                first_status=301,
                location=Location("https", "myshop.example", "/start"),
                redirects=1,
                final_status=302,
                final_location=Location("https", "idp.example", "/authorize"),
                offsite_host="idp.example",
            ),
            "logged out: 301 to /start, then 302 to idp.example, redirect_offsite",
        ),
        (
            _e(
                "redirect_offsite",
                host="myshop.example",
                first_status=302,
                location=Location("https", "sso.myshop.example", "/start"),
                redirects=1,
                final_status=302,
                final_location=Location("https", "idp.example", "/authorize"),
                offsite_host="idp.example",
                media_type="text/html",
            ),
            "logged out: 302 to sso.myshop.example/start, then 302 to idp.example, text/html, "
            "redirect_offsite",
        ),
        (
            _e(
                "other",
                host="myshop.example",
                first_status=302,
                location=Location("https", "myshop.example", "/start"),
                redirects=1,
                final_status=302,
                final_location=Location("http", "myshop.example", "/start"),
                media_type="text/html",
                unfollowed=True,
            ),
            "logged out: 302 to /start, then 302 to /start, text/html, redirects did not end, "
            "other",
        ),
        (
            _e(
                "other",
                host="myshop.example",
                first_status=302,
                location=Location("https", "myshop.example", "/loop"),
                redirects=5,
                final_status=302,
                media_type="text/html",
                unfollowed=True,
            ),
            "logged out: 302 to /loop, then 302 text/html, redirects did not end, other",
        ),
        (
            _e(
                "rejected",
                host="b\u00fccher.myshop.example",
                first_status=302,
                location=Location("https", "xn--bcher-kva.myshop.example", "/x"),
                final_status=401,
            ),
            "logged out: 302 to /x, then 401, rejected",
        ),
        (_e(not_probed="secret_value"), "logged out: not probed (secret_value)"),
        (_e(not_probed="request_failed"), "logged out: request failed"),
        (
            _e(not_probed="request_failed", error="SSLError"),
            "logged out: request failed (SSLError)",
        ),
        (
            _e("other", first_status=200, final_status=200, media_type="text/html", cut=True),
            "logged out: 200 text/html, cut, other",
        ),
        (
            _e("other", first_status=200, final_status=200, cut=True),
            "logged out: 200, cut, other",
        ),
    ],
)
def test_describe(entry: LoggedOutEntry, line: str) -> None:
    assert describe(entry) == line


def test_describe_summary_lines() -> None:
    me = _e("rejected", first_status=401, final_status=401)
    s = summarize(
        _out(
            me,
            _e("rejected", entry_index=1, recorded_size=500),
            _e("empty_data", entry_index=2),
            _e(not_probed="not_a_query", entry_index=3),
            _e(not_probed="not_a_query", entry_index=4),
        )
    )
    assert describe_summary(s) == [
        "probed logged out: 3 (rejected 2, empty_data 1); not probed: 2 (not_a_query 2)",
        "suggested session check: GET /api/me, rejected: request_json raises "
        "SessionRejectedError on a dead session there",
    ]


def test_an_empty_data_suggestion_names_its_first_path() -> None:
    s = summarize(
        _out(
            _e(
                "empty_data",
                endpoint_key="POST /graphql (Viewer)",
                method="POST",
                graphql=True,
                emptied_paths=("data.viewer",),
                emptied_count=1,
            )
        )
    )
    assert describe_summary(s)[1] == (
        "suggested session check: POST /graphql (Viewer), empty_data: "
        "check that data.viewer is not empty"
    )


@pytest.mark.parametrize(
    "emptied", [{"emptied_count": 2}, {"emptied_lists": ("data.orders",), "emptied_count": 1}]
)
def test_empty_data_with_no_named_path_is_not_suggested(emptied: dict[str, Any]) -> None:
    entry = _e("empty_data", method="POST", graphql=True, **emptied)
    assert summarize(_out(entry)).suggested is None


def test_a_login_form_suggestion_and_the_empty_run() -> None:
    s = summarize(_out(_e("login_page", login_signal="login_form")))
    assert describe_summary(s)[1] == (
        "suggested session check: GET /api/me, login_page (login_form): "
        "request_json raises SessionRejectedError on a dead session there"
    )
    assert describe_summary(summarize(_out()))[0] == "probed logged out: 0"


def test_the_warning_lines() -> None:
    lines = describe_summary(summarize(_out(_e("rejected")), unjoined=2))
    assert (
        "warning: every probed endpoint answered 401 or 403, so the site may be refusing this "
        "client rather than the missing session (bot defence); a plugin's requests may be "
        "answered differently"
    ) in lines
    assert lines[-1] == (
        "warning: 2 logged-out entries match no endpoint of this digest; run gp observe probe again"
    )
    assert describe_summary(summarize(_out(_e("other")), unjoined=1))[-1] == (
        "warning: 1 logged-out entry matches no endpoint of this digest; run gp observe probe again"
    )


@pytest.mark.parametrize(("status", "suggested"), [(None, True), (200, True), (400, False)])
def test_empty_data_behind_a_status_error_is_not_suggested(
    status: int | None, suggested: bool
) -> None:
    entry = _e(
        "empty_data",
        method="POST",
        graphql=True,
        final_status=status,
        emptied_paths=("data.viewer",),
        emptied_count=1,
    )
    assert summarize(_out(entry)).suggested == (entry if suggested else None)


def _errors(**kw: Any) -> LoggedOutEntry:
    values: dict[str, Any] = {
        "endpoint_key": "POST /graphql (Cart)",
        "method": "POST",
        "graphql": True,
        "final_status": 200,
    }
    return _e("graphql_error", **{**values, **kw})


def test_a_graphql_error_is_suggested_when_nothing_better_is() -> None:
    small = _errors(entry_index=4, recorded_size=20)
    s = summarize(_out(_errors(entry_index=1), small, _e("same_as_logged_in", entry_index=2)))
    assert s.suggested == small
    assert describe_summary(s)[1] == (
        "suggested session check: POST /graphql (Cart), graphql_error: "
        'if body.get("errors") and body.get("data") is None: raise SessionRejectedError(...)'
    )
    emptied = _e(
        "empty_data", graphql=True, entry_index=9, emptied_paths=("data.viewer",), emptied_count=1
    )
    assert summarize(_out(small, emptied)).suggested == emptied


@pytest.mark.parametrize(
    "kw", [{"final_status": 400}, {"recorded_status": None}, {"recorded_json": False}]
)
def test_a_graphql_error_that_proves_nothing_is_not_suggested(kw: dict[str, Any]) -> None:
    assert summarize(_out(_errors(**kw))).suggested is None


@pytest.mark.parametrize(
    "withheld", [{"withheld_headers": ("X-Api-Key",)}, {"withheld_unnamed": 1}]
)
def test_a_refusal_that_may_be_for_a_withheld_header_is_suggested_last(
    withheld: dict[str, Any],
) -> None:
    doubtful = _e("rejected", entry_index=0, recorded_size=1, **withheld)
    others = (
        _e("rejected", entry_index=1, recorded_size=500),
        # A login page is no refusal of a header.
        _e(
            "login_page",
            login_signal="login_form",
            entry_index=2,
            withheld_headers=("X-Api-Key",),
        ),
        _e("empty_data", graphql=True, entry_index=3, emptied_paths=("data.a",), emptied_count=1),
        _errors(entry_index=4),
    )
    for other in others:
        assert summarize(_out(doubtful, other)).suggested == other
    s = summarize(_out(doubtful, _e("same_as_logged_in", entry_index=5)))
    assert s.suggested == doubtful
    assert describe_summary(s)[1] == (
        "suggested session check: GET /api/me, rejected: request_json raises "
        "SessionRejectedError on a dead session there; the refusal may be for a header the probe "
        "left out"
    )


def test_a_suggestion_on_another_host_names_it() -> None:
    stock = _e("rejected", endpoint_key="GET /stock", host="api.myshop.example")
    s = summarize(_out(stock), primary_host="myshop.example")
    assert describe_summary(s)[1].startswith(
        "suggested session check: GET api.myshop.example/stock, rejected: "
    )
    own = summarize(_out(stock), primary_host="api.myshop.example")
    assert describe_summary(own)[1].startswith("suggested session check: GET /stock, rejected: ")


@pytest.mark.parametrize("probe_class", ["empty_data", "graphql_error"])
def test_a_redirect_that_was_not_followed_holds_no_check(probe_class: str) -> None:
    # Only a hand-edited file could pair these, and it is refused.
    with pytest.raises(ValueError, match="not followed"):
        _e(probe_class, graphql=True, unfollowed=True)


def test_describe_shows_at_most_five_emptied_names() -> None:
    names = tuple(f"data.field{letter}" for letter in "ABCDEF")
    entry = _e(
        "empty_data",
        first_status=200,
        final_status=200,
        emptied_paths=names[:4],
        emptied_lists=names[4:],
        emptied_count=8,
    )
    assert describe(entry) == (
        "logged out: 200, empty_data (data.fieldA, data.fieldB, data.fieldC, data.fieldD, "
        "data.fieldE, 3 more)"
    )


@pytest.mark.parametrize(
    ("reasons", "line"),
    [
        (("request_failed",), "probed logged out: 1 (other 1); failed: 1"),
        (
            ("method", "request_failed", "jwt", "request_failed"),
            "probed logged out: 1 (other 1); failed: 2; not probed: 2 (method 1, jwt 1)",
        ),
    ],
)
def test_a_failed_request_is_counted_apart_from_a_skip(reasons: tuple, line: str) -> None:
    skips = [_e(not_probed=reason, entry_index=n) for n, reason in enumerate(reasons, 1)]
    s = summarize(_out(_e("other"), *skips))
    assert describe_summary(s)[0] == line
    assert "request_failed" not in s.not_probed
