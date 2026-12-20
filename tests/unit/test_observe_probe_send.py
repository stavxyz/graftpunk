"""``observe.probe.send``: the logged-out replay, against the local probe site.

Every request goes through ``probe_site.session``, which serves myshop.example
locally and refuses any other host, so nothing here leaves the machine. The
probe_site fixture clears the proxy variables itself.
"""

from __future__ import annotations

import pytest
import requests

import graftpunk.exceptions
from graftpunk.devtools.probe_secrets import secret_values
from graftpunk.exceptions import SessionRejectedError
from graftpunk.har.digest import primary_scope_root
from graftpunk.har.logged_out import LoggedOutEntry, ProbeResponse, runtime_catches, runtime_raises
from graftpunk.har.probe_select import ProbeItem, ProbePlan, select
from graftpunk.observe.probe import MAX_BODY_BYTES, send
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
from tests.unit.probe_site import ProbeRun, run_probe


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
    assert got[VIEWER].emptied_paths == ("data.viewer", "data.orders")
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
        assert headers["accept-encoding"] == "gzip, deflate, br"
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
