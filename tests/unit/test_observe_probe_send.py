"""``observe.probe.send``: the logged-out replay, against the local probe site.

Every request goes through ``probe_site.session``, which serves myshop.example
locally and refuses any other host, so nothing here leaves the machine. The
probe_site fixture clears the proxy variables itself.
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import time
import tracemalloc
import zlib
from collections.abc import Callable
from pathlib import Path

import pytest
import requests
import structlog
import urllib3
from requests.adapters import HTTPAdapter

import graftpunk.exceptions
from graftpunk.devtools.probe_secrets import plan_for, secret_values
from graftpunk.exceptions import SessionRejectedError
from graftpunk.har.digest import primary_scope_root
from graftpunk.har.logged_out import (
    LoggedOutEntry,
    NotProbed,
    ProbeOutcome,
    ProbeResponse,
    classify,
    describe,
    runtime_catches,
    runtime_raises,
)
from graftpunk.har.probe_select import ProbeItem, ProbePlan, select
from graftpunk.observe.probe import MAX_BODY_BYTES, _decompressed, send
from graftpunk.plugins.site_requests import SiteRequests
from tests.unit.probe_har import (
    ACCOUNT,
    AFTER,
    BIG,
    CART,
    CATALOG,
    CUSTOM_HEADER,
    DOWNLOAD,
    EXPORT,
    HANGUP,
    ME,
    ORDERS,
    PATHS,
    PRINT,
    PROMO,
    SLOW_DOWN,
    VIEWER,
    probe_digest,
    write_probe_run,
)
from tests.unit.probe_site import (
    BOMB_BODY_BYTES,
    OFFSITE_BODY_BYTES,
    ProbeRun,
    ProbeSite,
    run_probe,
)


def _by_index(result: ProbeRun) -> dict[int, LoggedOutEntry]:
    return {e.entry_index: e for e in result.entries if e.entry_index is not None}


def test_each_probed_endpoint_gets_its_class(tmp_path, probe_site) -> None:
    got = _by_index(run_probe(write_probe_run(tmp_path), probe_site))
    indexes = (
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
    )
    assert {i: (got[i].probe_class, got[i].login_signal, got[i].not_probed) for i in indexes} == {
        ME: ("rejected", None, None),
        VIEWER: ("empty_data", None, None),
        CART: ("graphql_error", None, None),
        PRINT: ("html_for_non_html", None, None),
        DOWNLOAD: ("rejected", None, None),
        ACCOUNT: ("login_page", "login_form", None),
        ORDERS: ("login_page", "auth_path", None),
        CATALOG: ("same_as_logged_in", None, None),
        PROMO: ("redirect_offsite", None, None),
        HANGUP: (None, None, "request_failed"),
        BIG: ("other", None, None),
        EXPORT: ("html_for_non_html", None, None),
        SLOW_DOWN: ("rate_limited", None, None),
        AFTER: (None, None, "rate_limited"),
    }
    assert got[VIEWER].emptied_paths == ("data.viewer",)
    assert got[PROMO].offsite_host == "elsewhere.example"
    assert got[BIG].body_length == MAX_BODY_BYTES


def test_the_server_never_sees_a_skipped_request(tmp_path, probe_site) -> None:
    run_probe(write_probe_run(tmp_path), probe_site)
    paths = [r.path.split("?")[0] for r in probe_site.received]
    assert not {
        "/logout",
        "/api/search",
        "/api/token-check",
        "/newsletter/unsubscribe",
        "/api/session",
        "/api/after",
    } & set(paths)
    assert all(r.method in ("GET", "POST") for r in probe_site.received)
    bodies = [r.body for r in probe_site.received]
    assert not any(b"mutation" in body or b"persistedQuery" in body for body in bodies)
    assert not any(r.path.startswith("/graphql?") for r in probe_site.received)


def test_no_credential_or_custom_header_reaches_the_server(tmp_path, probe_site) -> None:
    run_probe(write_probe_run(tmp_path), probe_site)
    # /api/me answers Set-Cookie before every later request
    assert probe_site.received[0].path == "/api/me"
    sent = {name.lower() for r in probe_site.received for name, _ in r.headers}
    assert not sent & {
        "cookie",
        "authorization",
        "proxy-authorization",
        "referer",
        "origin",
        CUSTOM_HEADER.lower(),
    }


def test_the_headers_on_the_wire(tmp_path, probe_site) -> None:
    result = run_probe(write_probe_run(tmp_path), probe_site)
    for r in probe_site.received:
        headers = {n.lower(): v for n, v in r.headers}
        assert headers["accept-encoding"] == "gzip, deflate"
        assert "connection" not in headers
        assert headers["user-agent"] == "Mozilla/5.0 (probe test)"
    on_wire = {n.lower() for r in probe_site.received for n, _ in r.headers}
    listed = {
        n.lower() for o in result.outcomes if isinstance(o, ProbeResponse) for n in o.headers_sent
    }
    assert on_wire == listed


def test_a_429_stops_the_run(tmp_path, probe_site) -> None:
    run_probe(write_probe_run(tmp_path), probe_site)
    assert probe_site.received[-1].path == "/api/slow-down"


def test_an_off_scope_redirect_is_not_requested(tmp_path, probe_site) -> None:
    # The refusing adapter would raise AssertionError on elsewhere.example.
    run_probe(write_probe_run(tmp_path), probe_site)
    assert [r.path for r in probe_site.received].count("/promo") == 1


def test_a_failed_request_does_not_stop_the_run(tmp_path, probe_site) -> None:
    run_probe(write_probe_run(tmp_path), probe_site)
    paths = [r.path for r in probe_site.received]
    assert paths.index("/api/hangup") < paths.index("/api/big")


def test_https_proxy_is_handed_to_the_transport(tmp_path, probe_site, monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.myshop.example:3128")
    result = run_probe(write_probe_run(tmp_path), probe_site)
    assert (
        requests.utils.select_proxy("https://myshop.example/api/me", probe_site.proxies_seen[0])
        == "http://proxy.myshop.example:3128"
    )
    assert all(o.proxy_used for o in result.outcomes if isinstance(o, ProbeResponse))


def test_a_host_in_no_proxy_goes_direct(tmp_path, probe_site, monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.myshop.example:3128")
    monkeypatch.setenv("NO_PROXY", "myshop.example")
    result = run_probe(write_probe_run(tmp_path), probe_site)
    assert (
        requests.utils.select_proxy("https://myshop.example/api/me", probe_site.proxies_seen[0])
        is None
    )
    assert not any(o.proxy_used for o in result.outcomes if isinstance(o, ProbeResponse))


def test_a_netrc_adds_no_authorization(tmp_path, probe_site, monkeypatch) -> None:
    netrc = tmp_path / "home" / ".netrc"
    netrc.parent.mkdir()
    netrc.write_text("machine myshop.example login ada password secret\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("HOME", str(netrc.parent))
    monkeypatch.setenv("NETRC", str(netrc))
    run_probe(write_probe_run(tmp_path), probe_site)
    assert all(
        "authorization" not in {n.lower() for n, _ in r.headers} for r in probe_site.received
    )


def test_at_most_five_redirects_are_followed(tmp_path, probe_site) -> None:
    d, entries = probe_digest(write_probe_run(tmp_path))
    me = select(d, entries, set(), limit=1).items[0]
    loop = ProbeItem(
        recording=me.recording, url="https://myshop.example/loop", headers=me.headers, body=None
    )
    plan = ProbePlan(
        host="myshop.example", items=(loop,), skipped=(), scope_root=primary_scope_root(d)
    )
    (outcome,) = send(plan, session_factory=probe_site.session, delay=0)
    assert [r.path for r in probe_site.received] == ["/loop"] * 6
    assert isinstance(outcome, ProbeResponse) and outcome.final_status == 302


def test_requests_are_a_delay_apart(tmp_path, probe_site) -> None:
    d, entries = probe_digest(write_probe_run(tmp_path))
    waits: list[float] = []
    send(
        select(d, entries, secret_values(d, entries), limit=3),
        session_factory=probe_site.session,
        delay=0.25,
        sleep=waits.append,
    )
    assert waits == [0.25, 0.25]


def test_request_json_agrees_with_runtime_catches(tmp_path, probe_site) -> None:
    """The stub comments rest on this: request_json raises SessionRejectedError exactly
    where runtime_catches says it does, on the same server answers."""
    result = run_probe(write_probe_run(tmp_path), probe_site)
    site_requests = SiteRequests(probe_site.session(), "myshop", "https://myshop.example")
    checked = set()
    for entry in result.entries:
        expected = runtime_raises(entry, "request_json")
        if entry.method != "GET" or expected is None:
            continue
        assert entry.entry_index is not None
        with pytest.raises(getattr(graftpunk.exceptions, expected)):
            site_requests.json("GET", PATHS[entry.entry_index])
        checked.add((entry.probe_class, entry.login_signal))
    assert checked == {
        ("rejected", None),
        ("login_page", "login_form"),
        ("login_page", "auth_path"),
        ("html_for_non_html", None),
    }


def test_request_text_agrees_with_runtime_catches(tmp_path, probe_site) -> None:
    """The same pin for request_text stubs: it raises SessionRejectedError only where
    runtime_catches(entry, "request_text") says so, and returns the page otherwise."""
    result = run_probe(write_probe_run(tmp_path), probe_site)
    site_requests = SiteRequests(probe_site.session(), "myshop", "https://myshop.example")
    for entry in result.entries:
        if entry.method != "GET" or entry.probe_class not in ("rejected", "login_page"):
            continue
        assert entry.entry_index is not None
        if runtime_catches(entry, "request_text"):
            with pytest.raises(SessionRejectedError):
                site_requests.text("GET", PATHS[entry.entry_index])
        else:
            assert isinstance(site_requests.text("GET", PATHS[entry.entry_index]), str)


def _site_url(path_or_url: str) -> str:
    return path_or_url if "://" in path_or_url else f"https://myshop.example{path_or_url}"


def _send_paths(
    tmp_path: Path,
    probe_site: ProbeSite,
    *paths: str,
    method: str = "GET",
    body: str | None = None,
    delay: float = 0,
    sleep: Callable[[float], None] | None = None,
    session_factory: Callable[[], requests.Session] | None = None,
    headers: tuple[tuple[str, str], ...] | None = None,
    body_seconds: float = 10,
    on_request: Callable[[int, ProbeItem], None] | None = None,
) -> tuple[ProbePlan, list[ProbeOutcome]]:
    """Send one item per path of the local site, each carrying ME's headers."""
    d, entries = probe_digest(write_probe_run(tmp_path))
    me = select(d, entries, set(), limit=1).items[0]
    recording = dataclasses.replace(me.recording, method=method)
    headers = (headers or me.headers) + (
        (("Content-Type", "application/json"),) if body is not None else ()
    )
    items = tuple(
        ProbeItem(recording=recording, url=_site_url(p), headers=headers, body=body) for p in paths
    )
    plan = ProbePlan(
        host="myshop.example", items=items, skipped=(), scope_root=primary_scope_root(d)
    )
    outcomes = send(
        plan,
        session_factory=session_factory or probe_site.session,
        delay=delay,
        sleep=sleep or (lambda _: None),
        body_seconds=body_seconds,
        on_request=on_request,
    )
    return plan, outcomes


def _header_names(received) -> set[str]:  # noqa: ANN001
    return {name.lower() for name, _ in received.headers}


def test_a_backslash_before_the_at_sign_is_judged_by_where_it_would_go(
    tmp_path, probe_site
) -> None:
    # urlsplit reads myshop.example after the @; urllib3 ends the host at the
    # backslash and would send to elsewhere.example, where _Refuse raises.
    plan, (outcome,) = _send_paths(tmp_path, probe_site, "/backslash")
    assert isinstance(outcome, ProbeResponse)
    assert outcome.offsite_host == "elsewhere.example"
    assert classify(outcome, plan.items[0].recording).probe_class == "redirect_offsite"
    assert [r.path for r in probe_site.received] == ["/backslash"]


def test_a_location_no_url_can_be_read_from_fails_that_request_only(tmp_path, probe_site) -> None:
    _, outcomes = _send_paths(tmp_path, probe_site, "/bad-ipv6", "/echo")
    assert outcomes[0] == NotProbed("request_failed", "ValueError")
    assert isinstance(outcomes[1], ProbeResponse) and outcomes[1].final_status == 200
    assert [r.path for r in probe_site.received] == ["/bad-ipv6", "/echo"]


def test_a_redirect_body_is_read_only_up_to_the_cap(tmp_path, probe_site) -> None:
    responses: list[requests.Response] = []

    def recording_session() -> requests.Session:
        session = probe_site.session()
        plain = session.request

        def request(*args, **kwargs) -> requests.Response:  # noqa: ANN002, ANN003
            response = plain(*args, **kwargs)
            responses.append(response)
            return response

        session.request = request  # ty: ignore[invalid-assignment]
        return session

    _, (outcome,) = _send_paths(
        tmp_path, probe_site, "/big-offsite", session_factory=recording_session
    )
    assert isinstance(outcome, ProbeResponse) and outcome.offsite_host == "elsewhere.example"
    assert outcome.body_length == MAX_BODY_BYTES
    # raw.tell() counts the bytes pulled off the wire, so a full read would be 3 MiB.
    assert responses[0].raw.tell() <= MAX_BODY_BYTES < OFFSITE_BODY_BYTES


def test_a_charset_that_is_not_a_text_encoding_reads_as_utf8(tmp_path, probe_site) -> None:
    _, (outcome,) = _send_paths(tmp_path, probe_site, "/base64")
    assert isinstance(outcome, ProbeResponse)
    assert outcome.text == "<html><body>café</body></html>"
    assert outcome.media_type == "text/html"


def test_a_location_on_an_answer_that_is_not_a_redirect_is_ignored(tmp_path, probe_site) -> None:
    _, (outcome,) = _send_paths(tmp_path, probe_site, "/ok-bad-location")
    assert isinstance(outcome, ProbeResponse)
    assert (outcome.final_status, outcome.text, outcome.first_location) == (200, "ok", "")


def test_a_303_continues_as_a_get_without_the_body(tmp_path, probe_site) -> None:
    _send_paths(tmp_path, probe_site, "/see-other", method="POST", body='{"query": "q"}')
    first, second = probe_site.received
    assert (first.method, first.body) == ("POST", b'{"query": "q"}')
    assert (second.method, second.path, second.body) == ("GET", "/echo", b"")
    assert "content-type" not in _header_names(second)


@pytest.mark.parametrize("path", ["/moved", "/found"])
def test_a_301_or_302_after_a_post_continues_as_a_get_without_the_body(
    tmp_path, probe_site, path
) -> None:
    _send_paths(tmp_path, probe_site, path, method="POST", body='{"query": "q"}')
    second = probe_site.received[1]
    assert (second.method, second.path, second.body) == ("GET", "/echo", b"")
    assert "content-type" not in _header_names(second)


@pytest.mark.parametrize("path", ["/temporary", "/permanent"])
def test_a_307_or_308_keeps_the_method_and_body(tmp_path, probe_site, path) -> None:
    _send_paths(tmp_path, probe_site, path, method="POST", body='{"query": "q"}')
    second = probe_site.received[1]
    assert (second.method, second.path, second.body) == ("POST", "/echo", b'{"query": "q"}')
    assert "content-type" in _header_names(second)


def test_a_location_with_another_scheme_names_the_scheme(tmp_path, probe_site) -> None:
    _, (outcome,) = _send_paths(tmp_path, probe_site, "/mailto")
    assert isinstance(outcome, ProbeResponse) and outcome.offsite_host == "mailto"
    assert [r.path for r in probe_site.received] == ["/mailto"]


def test_a_503_with_retry_after_stops_the_run(tmp_path, probe_site) -> None:
    _, outcomes = _send_paths(tmp_path, probe_site, "/busy", "/echo")
    assert outcomes[1] == NotProbed("rate_limited")
    assert [r.path for r in probe_site.received] == ["/busy"]


def test_a_503_without_retry_after_does_not_stop_the_run(tmp_path, probe_site) -> None:
    _, outcomes = _send_paths(tmp_path, probe_site, "/down", "/echo")
    assert isinstance(outcomes[1], ProbeResponse) and outcomes[1].final_status == 200
    assert [r.path for r in probe_site.received] == ["/down", "/echo"]


def test_a_redirect_hop_waits_the_delay_too(tmp_path, probe_site) -> None:
    waits: list[float] = []
    _send_paths(tmp_path, probe_site, "/account", "/echo", delay=0.25, sleep=waits.append)
    assert [r.path for r in probe_site.received] == ["/account", "/login", "/echo"]
    assert waits == [0.25, 0.25]


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://elsewhere.example\\@myshop.example/api/me", "off_scope_host"),
        ("https://user:pw@myshop.example/api/me", "secret_value"),
        ("https://user@myshop.example/api/me", "secret_value"),
    ],
)
def test_a_recorded_url_send_may_not_send_is_skipped_by_select_and_never_sent(
    tmp_path, probe_site, url, reason
) -> None:
    run_dir = write_probe_run(tmp_path)
    har_path = run_dir / "network.har"
    har = json.loads(har_path.read_text(encoding="utf-8"))
    har["log"]["entries"][ME]["request"]["url"] = url
    har_path.write_text(json.dumps(har), encoding="utf-8")
    d, entries = probe_digest(run_dir)
    plan = plan_for(d, entries, limit=50)
    assert {s.recording.entry_index: s.reason for s in plan.skipped}[ME] == reason
    send(plan, session_factory=probe_site.session, delay=0)
    assert "/api/me" not in [r.path for r in probe_site.received]
    assert all("authorization" not in _header_names(r) for r in probe_site.received)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        # urlsplit reads myshop.example after the @; requests would connect to
        # elsewhere.example.
        ("https://elsewhere.example\\@myshop.example/api/me", "off_scope_host"),
        # requests would send these as Authorization: Basic.
        ("https://user:pw@myshop.example/api/me", "secret_value"),
        ("https://user@myshop.example/api/me", "secret_value"),
    ],
)
def test_send_itself_refuses_an_item_url_it_may_not_send(tmp_path, probe_site, url, reason) -> None:
    # The local mount is a string prefix these URLs do not start with, so the
    # proof is what the server received and the outcome, not _Refuse alone.
    _, outcomes = _send_paths(tmp_path, probe_site, url, "/echo")
    assert outcomes[0] == NotProbed(reason)
    assert [r.path for r in probe_site.received] == ["/echo"]
    assert all("authorization" not in _header_names(r) for r in probe_site.received)


def test_a_redirect_to_a_url_with_userinfo_is_not_followed(tmp_path, probe_site) -> None:
    plan, (outcome,) = _send_paths(tmp_path, probe_site, "/userinfo-redirect")
    assert isinstance(outcome, ProbeResponse)
    assert (outcome.final_status, outcome.offsite_host) == (302, "myshop.example")
    assert classify(outcome, plan.items[0].recording).probe_class == "redirect_offsite"
    assert [r.path for r in probe_site.received] == ["/userinfo-redirect"]
    assert all("authorization" not in _header_names(r) for r in probe_site.received)


def test_the_last_hop_ends_the_chain_without_reading_its_location(tmp_path, probe_site) -> None:
    _, (outcome,) = _send_paths(tmp_path, probe_site, "/hop1")
    assert [r.path for r in probe_site.received] == [f"/hop{n}" for n in range(1, 7)]
    assert isinstance(outcome, ProbeResponse) and outcome.final_status == 302
    assert outcome.first_location == "https://myshop.example/hop2"


_NEXT = "/echo"


def _failed_and_went_on(outcomes: list[ProbeOutcome], error: str) -> bool:
    return (
        outcomes[0] == NotProbed("request_failed", error)
        and isinstance(outcomes[1], ProbeResponse)
        and outcomes[1].final_status == 200
    )


@pytest.mark.parametrize("path", ["/empty-label", "/long-label"])
def test_a_redirect_to_a_host_no_lookup_accepts_fails_that_request_only(
    tmp_path, probe_site, path
) -> None:
    def session() -> requests.Session:
        # A transport for these two hosts only: urllib3 refuses their labels
        # before it looks a name up, so nothing leaves the machine.
        session = probe_site.session()
        session.mount("https://a", HTTPAdapter())
        return session

    _, outcomes = _send_paths(tmp_path, probe_site, path, _NEXT, session_factory=session)
    assert _failed_and_went_on(outcomes, "LocationParseError")


def test_a_header_that_cannot_be_encoded_fails_that_request_only(tmp_path, probe_site) -> None:
    headers = (("User-Agent", "Mozilla/5.0 \u2013 probe"),)
    _, outcomes = _send_paths(tmp_path, probe_site, "/echo", "/echo", headers=headers)
    assert outcomes == [NotProbed("request_failed", "UnicodeEncodeError")] * 2


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("down"),
        urllib3.exceptions.LocationParseError("a..b"),
        urllib3.exceptions.ProtocolError("broken"),
        ValueError("bad value"),
        OSError("no route"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_an_error_from_the_transport_fails_that_request_only(tmp_path, probe_site, error) -> None:
    class _Raise(HTTPAdapter):
        def send(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise error

    def session() -> requests.Session:
        session = probe_site.session()
        session.mount("https://myshop.example/fails", _Raise())
        return session

    _, outcomes = _send_paths(tmp_path, probe_site, "/fails", _NEXT, session_factory=session)
    assert _failed_and_went_on(outcomes, type(error).__name__)


def test_the_refusing_adapters_error_is_not_swallowed(tmp_path, probe_site) -> None:
    with pytest.raises(AssertionError, match="left the machine: https://api.myshop.example/x"):
        _send_paths(tmp_path, probe_site, "https://api.myshop.example/x")


@pytest.mark.parametrize("path", ["/port-zero", "/port-high"])
def test_a_redirect_to_an_unusable_port_of_the_site_is_a_failed_request(
    tmp_path, probe_site, path
) -> None:
    _, outcomes = _send_paths(tmp_path, probe_site, path, _NEXT)
    assert _failed_and_went_on(outcomes, "ValueError")
    assert [r.path for r in probe_site.received] == [path, _NEXT]


def test_an_unusable_port_of_another_host_is_still_off_site(tmp_path, probe_site) -> None:
    _, (outcome,) = _send_paths(tmp_path, probe_site, "/port-zero-offsite")
    assert isinstance(outcome, ProbeResponse)
    assert outcome.offsite_host.startswith("elsewhere.example")


@pytest.mark.parametrize("path", ["/unicode-host", "https://b\u00fccher.myshop.example/x"])
def test_a_unicode_host_of_the_site_is_requested_in_its_idna_form(
    tmp_path, probe_site, path
) -> None:
    # The refusing adapter names the URL it was handed: the host was in scope.
    with pytest.raises(AssertionError, match=r"https://xn--bcher-kva\.myshop\.example/x"):
        _send_paths(tmp_path, probe_site, path)


def test_an_endless_answer_is_cut_at_the_deadline(tmp_path, probe_site) -> None:
    started = time.monotonic()
    _, outcomes = _send_paths(tmp_path, probe_site, "/events", _NEXT, body_seconds=0.4)
    assert time.monotonic() - started < 3
    assert isinstance(outcomes[0], ProbeResponse) and isinstance(outcomes[1], ProbeResponse)
    assert outcomes[0].cut and outcomes[0].text.startswith("data: tick\n\n")
    assert outcomes[0].body_length == len(outcomes[0].text)
    assert (outcomes[1].text, outcomes[1].cut) == ('{"ok": true}', False)


def test_an_answer_that_goes_quiet_keeps_what_arrived(tmp_path, probe_site, monkeypatch) -> None:
    monkeypatch.setattr("graftpunk.observe.probe.TIMEOUT_SECONDS", 0.3)
    _, (outcome,) = _send_paths(tmp_path, probe_site, "/stall")
    assert isinstance(outcome, ProbeResponse)
    assert (outcome.text, outcome.cut) == ("data: tick\n\n", True)


@pytest.mark.parametrize(
    ("path", "cut"), [("/api/big", True), ("/gzip-big", True), ("/at-the-cap", False)]
)
def test_a_body_is_cut_only_when_there_was_more(tmp_path, probe_site, path, cut) -> None:
    _, (outcome,) = _send_paths(tmp_path, probe_site, path)
    assert isinstance(outcome, ProbeResponse)
    assert (outcome.body_length, outcome.cut) == (MAX_BODY_BYTES, cut)


@pytest.mark.parametrize(("path", "text"), [("/gzip-events", "hello"), ("/gzip-empty", "")])
def test_a_compressed_answer_that_decodes_to_nothing_more_is_cut_at_the_deadline(
    tmp_path, probe_site, path, text
) -> None:
    started = time.monotonic()
    _, (outcome,) = _send_paths(tmp_path, probe_site, path, body_seconds=0.4)
    assert time.monotonic() - started < 3
    assert isinstance(outcome, ProbeResponse)
    assert (outcome.text, outcome.cut) == (text, True)


def _raw_deflate(text: bytes) -> bytes:
    packer = zlib.compressobj(9, wbits=-zlib.MAX_WBITS)
    return packer.compress(text) + packer.flush()


_COMPRESS: dict[str, tuple[str, Callable[[bytes], bytes]]] = {
    "gzip": ("gzip", lambda text: gzip.compress(text, 9)),
    "zlib deflate": ("deflate", lambda text: zlib.compress(text, 9)),
    "raw deflate": ("deflate", _raw_deflate),
}


@pytest.mark.parametrize("kind", _COMPRESS)
def test_a_decompression_bomb_is_decoded_only_up_to_the_cap(kind: str) -> None:
    encoding, compress = _COMPRESS[kind]
    raw = compress(bytes(BOMB_BODY_BYTES))
    assert len(raw) < MAX_BODY_BYTES  # all of it is read off the wire
    tracemalloc.start()
    try:
        body, more = _decompressed(raw, encoding, cut=False)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert (len(body), more) == (MAX_BODY_BYTES, True)
    assert peak < 2 * 1024 * 1024


def test_a_bomb_from_the_site_is_cut_at_the_cap(tmp_path, probe_site) -> None:
    _, (outcome,) = _send_paths(tmp_path, probe_site, "/gzip-bomb")
    assert isinstance(outcome, ProbeResponse)
    assert (outcome.body_length, outcome.cut) == (MAX_BODY_BYTES, True)


@pytest.mark.parametrize("kind", _COMPRESS)
def test_a_body_cut_in_the_middle_of_its_compression_keeps_what_decodes(kind: str) -> None:
    encoding, compress = _COMPRESS[kind]
    text = json.dumps([{"n": n} for n in range(5000)]).encode()
    whole = compress(text)
    body, cut = _decompressed(whole[: len(whole) // 2], encoding, cut=True)
    assert cut and body and text.startswith(body)
    assert _decompressed(whole, encoding, cut=False) == (text, False)


def test_a_body_that_decodes_to_exactly_the_cap_is_not_cut() -> None:
    text = b"x" * MAX_BODY_BYTES
    assert _decompressed(gzip.compress(text), "gzip", cut=False) == (text, False)
    assert _decompressed(gzip.compress(text + b"x"), "gzip", cut=False) == (text, True)


def test_every_member_of_a_gzip_is_decoded_and_nothing_after_a_stream_is() -> None:
    members = gzip.compress(b"one ") + gzip.compress(b"") + gzip.compress(b"two")
    assert _decompressed(members + bytes(8), "gzip", cut=False) == (b"one two", False)
    deflated = zlib.compress(b"one") + zlib.compress(b"two")
    assert _decompressed(deflated, "deflate", cut=False) == (b"one", False)
    assert _decompressed(b"", "gzip", cut=False) == (b"", False)


def test_a_compressed_body_with_no_end_keeps_what_decodes_and_is_cut() -> None:
    whole = gzip.compress(json.dumps(list(range(5000))).encode())
    body, cut = _decompressed(whole[: len(whole) // 2], "gzip", cut=False)
    assert body.startswith(b"[0, 1, 2") and cut


def test_a_cut_body_that_is_not_what_its_encoding_says_is_empty() -> None:
    assert _decompressed(b"plain text", "gzip", cut=True) == (b"", True)


@pytest.mark.parametrize("path", ["/brotli", "/stacked", "/stacked-six"])
def test_a_body_under_an_encoding_the_probe_does_not_read_is_empty_and_cut(
    tmp_path, probe_site, path
) -> None:
    _, outcomes = _send_paths(tmp_path, probe_site, path, _NEXT)
    assert isinstance(outcomes[0], ProbeResponse) and isinstance(outcomes[1], ProbeResponse)
    assert (outcomes[0].final_status, outcomes[0].text, outcomes[0].cut) == (200, "", True)
    assert outcomes[1].text == '{"ok": true}'


def test_the_status_and_redirects_of_an_unreadable_body_still_count(tmp_path, probe_site) -> None:
    plan, (denied, moved) = _send_paths(tmp_path, probe_site, "/brotli-denied", "/brotli-moved")
    assert isinstance(denied, ProbeResponse) and isinstance(moved, ProbeResponse)
    assert classify(denied, plan.items[0].recording).probe_class == "rejected"
    assert (moved.first_status, moved.final_status) == (302, 200)
    assert classify(moved, plan.items[1].recording).probe_class == "login_page"


@pytest.mark.parametrize("path", ["/not-gzip", "/corrupt-gzip", "/short"])
def test_a_body_that_cannot_be_read_is_an_empty_cut_body(tmp_path, probe_site, path) -> None:
    _, outcomes = _send_paths(tmp_path, probe_site, path, _NEXT)
    assert isinstance(outcomes[0], ProbeResponse) and isinstance(outcomes[1], ProbeResponse)
    broken = outcomes[0]
    assert (broken.final_status, broken.media_type) == (200, "text/plain")
    assert (broken.text, broken.body_length, broken.cut) == ("", 0, True)
    assert outcomes[1].final_status == 200


@pytest.mark.parametrize("path", ["/limited-corrupt", "/limited-short", "/busy-corrupt"])
def test_a_rate_limit_whose_body_cannot_be_read_stops_the_run(tmp_path, probe_site, path) -> None:
    plan, outcomes = _send_paths(tmp_path, probe_site, path, _NEXT)
    assert classify(outcomes[0], plan.items[0].recording).probe_class == "rate_limited"
    assert outcomes[1] == NotProbed("rate_limited")
    assert [r.path for r in probe_site.received] == [path]


@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("/two-lengths", "InvalidHeader"),
        ("/many-headers", "ConnectionError"),
        ("/long-header", "ConnectionError"),
    ],
)
def test_an_answer_whose_headers_cannot_be_read_stops_the_run(
    tmp_path, probe_site, path, error
) -> None:
    """Its status is lost, and it may have been a 429."""
    plan, outcomes = _send_paths(tmp_path, probe_site, path, _NEXT, _NEXT)
    assert outcomes == [
        NotProbed("request_failed", error),
        NotProbed("unreadable_answer"),
        NotProbed("unreadable_answer"),
    ]
    assert [r.path for r in probe_site.received] == [path]
    entry = classify(outcomes[1], plan.items[1].recording)
    assert describe(entry) == "logged out: not probed (unreadable_answer)"


def test_a_header_the_probe_itself_cannot_send_does_not_stop_the_run(tmp_path, probe_site) -> None:
    headers = (("User-Agent", "Mozilla/5.0\n probe"),)
    _, outcomes = _send_paths(tmp_path, probe_site, "/echo", "/echo", headers=headers)
    assert outcomes == [NotProbed("request_failed", "InvalidHeader")] * 2


def test_a_content_type_the_parser_fails_on_reads_as_utf8(tmp_path, probe_site) -> None:
    _, outcomes = _send_paths(tmp_path, probe_site, "/bad-charset", _NEXT)
    assert isinstance(outcomes[0], ProbeResponse) and isinstance(outcomes[1], ProbeResponse)
    assert (outcomes[0].media_type, outcomes[0].text) == ("text/html", "<html>ok</html>")


def test_an_answer_with_no_content_type_has_an_empty_media_type(tmp_path, probe_site) -> None:
    plan, (outcome,) = _send_paths(tmp_path, probe_site, "/no-type")
    assert isinstance(outcome, ProbeResponse) and outcome.media_type == ""
    assert describe(classify(outcome, plan.items[0].recording)) == "logged out: 200, other"


@pytest.mark.parametrize(
    ("path", "requested"),
    [
        ("/to-action", ["/to-action"]),
        ("/to-action-later", ["/to-action-later", "/to-action"]),
        ("/to-plain-http", ["/to-plain-http"]),
    ],
)
def test_a_redirect_to_an_action_or_to_plain_http_is_not_followed(
    tmp_path, probe_site, path, requested
) -> None:
    _, (outcome,) = _send_paths(tmp_path, probe_site, path)
    assert [r.path for r in probe_site.received] == requested
    assert isinstance(outcome, ProbeResponse)
    assert (outcome.first_status, outcome.final_status, outcome.offsite_host) == (302, 302, "")
    assert outcome.first_location


def test_a_redirect_to_a_login_or_a_logout_is_followed(tmp_path, probe_site) -> None:
    _send_paths(tmp_path, probe_site, "/account", "/to-logout")
    assert [r.path for r in probe_site.received] == ["/account", "/login", "/to-logout", "/logout"]


def test_nothing_a_factory_session_carries_is_sent(tmp_path, probe_site) -> None:
    called: list[str] = []

    def session() -> requests.Session:
        session = probe_site.session()
        session.headers["X-Api-Key"] = "factory-key"
        session.cookies.set("sid", "factory-cookie", domain="myshop.example", path="/")
        session.auth = ("factory-user", "factory-password")
        session.params = {"token": "factory-token"}
        session.cert = "/nowhere/factory.pem"
        session.hooks["response"].append(lambda response, **_: called.append(response.url))
        return session

    _, (outcome,) = _send_paths(tmp_path, probe_site, "/echo", session_factory=session)
    assert isinstance(outcome, ProbeResponse) and outcome.final_status == 200
    (received,) = probe_site.received
    assert received.path == "/echo"
    assert not {"cookie", "authorization", "x-api-key"} & _header_names(received)
    assert called == []


def test_a_failed_request_is_logged_by_its_error_type_alone(tmp_path, probe_site) -> None:
    with structlog.testing.capture_logs() as logs:
        _, (outcome,) = _send_paths(tmp_path, probe_site, "/api/hangup?uid=private-7")
    assert outcome == NotProbed("request_failed", "ConnectionError")
    (line,) = [log for log in logs if log["event"] == "probe_request_failed"]
    assert (line["log_level"], line["error"]) == ("info", "ConnectionError")
    assert "private-7" not in str(line)


@pytest.mark.parametrize("path", ["/gzip", "/x-gzip", "/deflate", "/raw-deflate", "/identity"])
def test_a_compressed_body_is_decoded(tmp_path, probe_site, path) -> None:
    _, (outcome,) = _send_paths(tmp_path, probe_site, path)
    assert isinstance(outcome, ProbeResponse)
    assert (outcome.text, outcome.cut) == ("hello", False)


def test_each_item_is_announced_before_it_is_sent(tmp_path, probe_site) -> None:
    seen: list[tuple[int, str, int]] = []

    def announce(number: int, item: ProbeItem) -> None:
        seen.append((number, item.url, len(probe_site.received)))

    _send_paths(tmp_path, probe_site, "/account", "/busy", "/echo", on_request=announce)
    # /account takes two requests, and /busy stops the run before /echo.
    assert seen == [(1, _site_url("/account"), 0), (2, _site_url("/busy"), 2)]
