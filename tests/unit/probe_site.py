"""A local site answering the probe recording (``probe_har``) as a logged-out
client would be answered, and the session that reaches it.

:meth:`ProbeSite.session` mounts an adapter that serves ``https://myshop.example``
from a local ``ThreadingHTTPServer`` and an adapter that refuses every other
``http://`` and ``https://`` URL, so no test that sends leaves the machine.

Routes (logged-out answers):
    GET  /api/me           401 JSON, ``Set-Cookie: sid=fresh; Path=/``
    POST /graphql          a body naming ``Viewer``: data emptied; ``Cart``: an error
    GET  /print/1          200 HTML
    GET  /download/1       403 HTML
    GET  /account          302 to /login
    GET  /login            200 HTML with a password form
    GET  /orders           302 to /sso/start
    GET  /sso/start        200 HTML with no form
    GET  /api/catalog      200 JSON shaped as the recording
    GET  /promo            302 to https://elsewhere.example/landing?ref=promo
    GET  /api/hangup       closes the connection without answering
    GET  /api/big          200 JSON of 300 KiB
    GET  /api/export       200 HTML
    GET  /api/slow-down    429, ``Retry-After: 30``
    GET  /api/after        200 JSON
    GET  /loop             302 to /loop

Routes for single-request tests (GET, and POST where a method is kept or changed):
    /see-other, /moved, /found, /temporary, /permanent
                           303, 301, 302, 307, 308 to /echo
    /echo                  200 JSON
    /backslash             302 to https://elsewhere.example\\@myshop.example/x
    /bad-ipv6              302 to http://[::1/x (no URL can be read from it)
    /mailto                302 to mailto:help@myshop.example
    /userinfo-redirect     302 to https://user:pw@myshop.example/x
    /hop1 to /hop5         302 to the next; /hop6 302 to http://[::1/x
    GET  /ok-bad-location  200 ``ok``, with ``Location: http://[::1/x``
    GET  /base64           200 HTML declaring ``charset=base64``
    GET  /busy             503, ``Retry-After: 5``
    GET  /down             503, no ``Retry-After``
    /empty-label           302 to https://a..myshop.example/x (no host can be looked up)
    /long-label            302 to a host whose first label is 64 characters
    /port-zero, /port-high 302 to https://myshop.example:0/x and :99999/x
    /port-zero-offsite     302 to https://elsewhere.example:0/x
    /unicode-host          302 to https://b\u00fccher.myshop.example/x, as raw UTF-8
    GET  /at-the-cap       200 text of exactly 256 KiB
    GET  /gzip, /gzip-big  200 text, gzipped: ``hello``, and 300 KiB in a small body
    GET  /x-gzip, /deflate, /raw-deflate, /identity
                           200 text ``hello``, under that encoding (raw-deflate has no
                           zlib header)
    GET  /brotli           200 text ``hello``, brotli, which the probe does not ask for
    GET  /stacked, /stacked-six
                           200 text ``hello``, gzipped twice and six times
    GET  /brotli-denied    401, brotli; /brotli-moved 302 to /login, brotli
    GET  /not-gzip         200 text, plain bytes declared as gzip
    GET  /corrupt-gzip     200 text, gzip broken after ``hello``
    GET  /gzip-bomb        200 text, 64 MiB of zeros gzipped
    GET  /gzip-events      200 gzip whose blocks are all empty, one each 50 ms for up
                           to 5 seconds, after ``hello``; /gzip-empty has no ``hello``
    GET  /events           200 event stream, an event each 50 ms for up to 5 seconds
    GET  /stall            200 event stream, one event and then nothing for up to 5 seconds
    GET  /big-offsite      302 to https://elsewhere.example/landing, a 3 MiB body
    GET  /bad-charset      200 HTML whose charset parameter the email parser fails on
    GET  /no-type          200 ``ok``, with no Content-Type
    GET  /limited-corrupt, /limited-short
                           429 whose body cannot be read: broken gzip, and one that
                           ends before its Content-Length
    GET  /busy-corrupt     503, ``Retry-After: 5``, broken gzip
    GET  /short            200 text that ends before its Content-Length
    GET  /json-loop        302 to /json-loop, declaring JSON
    GET  /api/emptied      200 JSON, ``{"data": {"viewer": null}}``
    GET  /api/errors       200 JSON, a list of errors and null data
    /members               302 to /signin, which is 302 to itself
    /to-offsite-later      301 to /promo
    GET  /two-lengths, /many-headers, /long-header
                           429 whose headers no HTTP client accepts: Content-Length
                           ``3, 5``, 150 headers, and one of 70,000 bytes
    /to-action             302 to /newsletter/unsubscribe?u=1
    /to-action-later       302 to /to-action
    /to-logout             302 to /logout
    /to-plain-http         302 to http://myshop.example/echo
"""

from __future__ import annotations

import contextlib
import gzip
import threading
import time
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import brotli
import pytest
import requests
from requests.adapters import HTTPAdapter

from graftpunk.devtools.probe_secrets import plan_for
from graftpunk.har.logged_out import LoggedOutEntry, ProbeOutcome
from graftpunk.har.probe_select import ProbePlan
from tests.unit.probe_har import probe_digest

SITE = "https://myshop.example"
PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)
BIG_BODY_BYTES = 300 * 1024
OFFSITE_BODY_BYTES = 3 * 1024 * 1024
CAP_BODY_BYTES = 256 * 1024
BOMB_BODY_BYTES = 64 * 1024 * 1024
_STREAM_SECONDS = 5.0
# A deflate stored block of no bytes: valid, and it decodes to nothing.
_EMPTY_BLOCK = b"\x00\x00\x00\xff\xff"
# The start of a block of the type deflate reserves, which no decoder accepts.
_BAD_BLOCK = b"\x07"


def _gzip_start(text: bytes) -> bytes:
    """A gzip stream holding *text* and not ended, at a byte boundary."""
    packer = zlib.compressobj(wbits=31)
    return packer.compress(text) + packer.flush(zlib.Z_SYNC_FLUSH)


def _gzipped(text: bytes, times: int) -> bytes:
    for _ in range(times):
        text = gzip.compress(text)
    return text


def _raw_deflate(text: bytes) -> bytes:
    packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return packer.compress(text) + packer.flush()


def _encoded(body: bytes, encoding: str) -> tuple[int, bytes, str, dict[str, str]]:
    return 200, body, "text/plain", {"Content-Encoding": encoding}


_STREAMS: dict[str, tuple[dict[str, str], bytes, bytes, float]] = {
    # headers, first bytes, repeated bytes, seconds between them
    "/events": ({}, b"", b"data: tick\n\n", 0.05),
    "/stall": ({}, b"", b"data: tick\n\n", _STREAM_SECONDS),
    "/gzip-events": ({"Content-Encoding": "gzip"}, _gzip_start(b"hello"), _EMPTY_BLOCK, 0.05),
    "/gzip-empty": ({"Content-Encoding": "gzip"}, _gzip_start(b""), _EMPTY_BLOCK, 0.05),
}

_JSON = "application/json"
_HTML = "text/html; charset=utf-8"
_LOGIN_PAGE = (
    b'<html><body><form method="post"><input type="text" name="user">'
    b'<input type="password" name="pw"></form></body></html>'
)


@dataclass(frozen=True)
class Received:
    """One request as the local server read it."""

    method: str
    path: str
    headers: list[tuple[str, str]]
    body: bytes


def _big_body() -> bytes:
    # Valid JSON as sent; cut at the probe's cap it no longer parses.
    head, tail = b'{"rows": [', b"0]}"
    return head + b"0, " * ((BIG_BODY_BYTES - len(head) - len(tail)) // 3) + tail


_GET_ROUTES: dict[str, tuple[int, bytes, str, dict[str, str]]] = {
    "/api/me": (401, b'{"error": "login required"}', _JSON, {"Set-Cookie": "sid=fresh; Path=/"}),
    "/print/1": (200, b"<html><body>Print preview</body></html>", _HTML, {}),
    "/download/1": (403, b"<html><body>Forbidden</body></html>", _HTML, {}),
    "/account": (302, b"", _HTML, {"Location": "/login"}),
    "/login": (200, _LOGIN_PAGE, _HTML, {}),
    "/orders": (302, b"", _HTML, {"Location": "/sso/start"}),
    "/sso/start": (200, b"<html><body>Signing you in</body></html>", _HTML, {}),
    "/api/catalog": (200, b'{"items": [{"sku": "b2"}]}', _JSON, {}),
    "/promo": (
        302,
        b"",
        _HTML,
        {"Location": "https://elsewhere.example/landing?ref=promo"},
    ),
    "/api/export": (200, b"<html><body>Session ended</body></html>", _HTML, {}),
    "/api/slow-down": (429, b'{"error": "slow down"}', _JSON, {"Retry-After": "30"}),
    "/api/after": (200, b'{"ok": true}', _JSON, {}),
    "/loop": (302, b"", _HTML, {"Location": "/loop"}),
    "/json-loop": (302, b"{}", _JSON, {"Location": "/json-loop"}),
    "/api/emptied": (200, b'{"data": {"viewer": null}}', _JSON, {}),
    "/api/errors": (200, b'{"errors": [{"message": "no"}], "data": null}', _JSON, {}),
    "/ok-bad-location": (200, b"ok", "text/plain", {"Location": "http://[::1/x"}),
    "/base64": (200, "<html><body>café</body></html>".encode(), "text/html; charset=base64", {}),
    "/gzip": _encoded(gzip.compress(b"hello"), "gzip"),
    "/x-gzip": _encoded(gzip.compress(b"hello"), "X-GZIP"),
    "/deflate": _encoded(zlib.compress(b"hello"), "deflate"),
    "/raw-deflate": _encoded(_raw_deflate(b"hello"), "deflate"),
    "/identity": _encoded(b"hello", "identity"),
    "/not-gzip": _encoded(b"plain text", "gzip"),
    "/corrupt-gzip": _encoded(_gzip_start(b"hello") + _BAD_BLOCK, "gzip"),
    "/brotli": _encoded(brotli.compress(b"hello"), "br"),
    "/stacked": _encoded(_gzipped(b"hello", 2), "gzip, gzip"),
    "/stacked-six": _encoded(_gzipped(b"hello", 6), ", ".join(["gzip"] * 6)),
    "/brotli-denied": (401, brotli.compress(b"no"), "text/plain", {"Content-Encoding": "br"}),
    "/brotli-moved": (
        302,
        brotli.compress(b"moved"),
        _HTML,
        {"Content-Encoding": "br", "Location": "/login"},
    ),
    "/gzip-big": _encoded(gzip.compress(b"x" * BIG_BODY_BYTES), "gzip"),
    "/bad-charset": (200, b"<html>ok</html>", "text/html; charset*=x''%ff; charset*0*=q", {}),
    "/no-type": (200, b"ok", "", {}),
    "/limited-corrupt": (429, b"slow down", "text/plain", {"Content-Encoding": "gzip"}),
    "/limited-short": (429, b"slow", "text/plain", {}),
    "/busy-corrupt": (
        503,
        b"busy",
        "text/plain",
        {"Content-Encoding": "gzip", "Retry-After": "5"},
    ),
    "/short": (200, b"half", "text/plain", {}),
    "/at-the-cap": (200, b"x" * CAP_BODY_BYTES, "text/plain", {}),
    "/busy": (503, b'{"error": "busy"}', _JSON, {"Retry-After": "5"}),
    "/down": (503, b'{"error": "down"}', _JSON, {}),
    "/big-offsite": (
        302,
        b"x" * OFFSITE_BODY_BYTES,
        _HTML,
        {"Location": "https://elsewhere.example/landing"},
    ),
}

# The headers of a 429 that the HTTP client refuses, losing its status.
_REFUSED_HEADERS: dict[str, list[tuple[str, str]]] = {
    "/two-lengths": [("Content-Length", "3, 5")],
    "/many-headers": [(f"X-Header-{n}", "1") for n in range(150)],
    "/long-header": [("X-Long", "a" * 70_000)],
}
# Answers that promise more bytes than they send, and then close.
_SHORT = frozenset({"/short", "/limited-short"})

# Answered the same way to a GET and a POST.
_REDIRECTS: dict[str, tuple[int, str]] = {
    "/see-other": (303, "/echo"),
    "/moved": (301, "/echo"),
    "/found": (302, "/echo"),
    "/temporary": (307, "/echo"),
    "/permanent": (308, "/echo"),
    "/backslash": (302, "https://elsewhere.example\\@myshop.example/x"),
    "/bad-ipv6": (302, "http://[::1/x"),
    "/empty-label": (302, "https://a..myshop.example/x"),
    "/long-label": (302, f"https://{'a' * 64}.myshop.example/x"),
    "/port-zero": (302, "https://myshop.example:0/x"),
    "/port-high": (302, "https://myshop.example:99999/x"),
    "/port-zero-offsite": (302, "https://elsewhere.example:0/x"),
    # send_header writes latin-1, so this puts the UTF-8 bytes on the wire.
    "/unicode-host": (302, "https://b\u00fccher.myshop.example/x".encode().decode("latin-1")),
    "/members": (302, "/signin"),
    "/signin": (302, "/signin"),
    "/to-offsite-later": (301, "/promo"),
    "/to-action": (302, "/newsletter/unsubscribe?u=1"),
    "/to-action-later": (302, "/to-action"),
    "/to-logout": (302, "/logout"),
    "/to-plain-http": (302, "http://myshop.example/echo"),
    "/mailto": (302, "mailto:help@myshop.example"),
    "/userinfo-redirect": (302, "https://user:pw@myshop.example/x"),
    **{f"/hop{n}": (302, f"/hop{n + 1}") for n in range(1, 6)},
    "/hop6": (302, "http://[::1/x"),
}


def _handler(received: list[Received]) -> type[BaseHTTPRequestHandler]:
    class _Site(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def _record(self) -> bytes:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            received.append(Received(self.command, self.path, list(self.headers.items()), body))
            return body

        def _send(self, status: int, body: bytes, content_type: str, **headers: str) -> None:
            self.send_response(status)
            if content_type:
                self.send_header("Content-Type", content_type)
            missing = 100 if self.path in _SHORT else 0
            self.send_header("Content-Length", str(len(body) + missing))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            # The client stops reading at the body cap and closes.
            with contextlib.suppress(OSError):
                self.wfile.write(body)

        def _stream(self, path: str) -> None:
            headers, start, again, pause = _STREAMS[path]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            until = time.monotonic() + _STREAM_SECONDS
            # The write fails once the client has closed.
            with contextlib.suppress(OSError):
                self.wfile.write(start)
                while time.monotonic() < until:
                    self.wfile.write(again)
                    self.wfile.flush()
                    time.sleep(pause)

        def _shared(self, path: str) -> bool:
            """Answer a route that GET and POST share; False when *path* is none."""
            if path in _REDIRECTS:
                status, location = _REDIRECTS[path]
                self._send(status, b"", _HTML, Location=location)
                return True
            if path == "/echo":
                self._send(200, b'{"ok": true}', _JSON)
                return True
            return False

        def do_GET(self) -> None:
            self._record()
            path = self.path.split("?")[0]
            if self._shared(path):
                return
            if path == "/api/hangup":
                self.close_connection = True
                return
            if path in _REFUSED_HEADERS:
                self.send_response(429)
                for name, value in _REFUSED_HEADERS[path]:
                    self.send_header(name, value)
                # The client may close once it has read enough to refuse.
                with contextlib.suppress(OSError):
                    self.end_headers()
                return
            if path in _STREAMS:
                self._stream(path)
                return
            if path == "/gzip-bomb":
                bomb = gzip.compress(bytes(BOMB_BODY_BYTES), 9)
                self._send(200, bomb, "text/plain", **{"Content-Encoding": "gzip"})
                return
            if path == "/api/big":
                self._send(200, _big_body(), _JSON)
                return
            status, body, content_type, headers = _GET_ROUTES.get(
                path, (404, b'{"error": "not found"}', _JSON, {})
            )
            self._send(status, body, content_type, **headers)

        def do_POST(self) -> None:
            body = self._record()
            if self._shared(self.path):
                return
            if self.path == "/graphql" and b"Viewer" in body:
                self._send(200, b'{"data": {"viewer": null, "orders": []}}', _JSON)
            elif self.path == "/graphql" and b"Cart" in body:
                answer = b'{"errors": [{"message": "login required"}], "data": null}'
                self._send(200, answer, _JSON)
            else:
                self._send(404, b'{"error": "not found"}', _JSON)

    return _Site


class _Refuse(HTTPAdapter):
    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"left the machine: {request.url}")


class _ToLocal(HTTPAdapter):
    def __init__(self, site: ProbeSite) -> None:
        super().__init__()
        self._site = site

    def send(
        self, request: requests.PreparedRequest, *args: Any, **kwargs: Any
    ) -> requests.Response:
        self._site.proxies_seen.append(dict(kwargs.get("proxies") or {}))
        local = request.copy()
        local.url = (request.url or "").replace(SITE, self._site.base_url, 1)
        kwargs["proxies"] = {}
        response = super().send(local, *args, **kwargs)
        response.url = request.url or ""
        response.request = request
        return response


@dataclass
class ProbeSite:
    """The local site's base URL, every request it read, and the proxies each
    request was handed."""

    base_url: str
    received: list[Received] = field(default_factory=list)
    proxies_seen: list[dict[str, str]] = field(default_factory=list)

    def session(self) -> requests.Session:
        session = requests.Session()
        session.mount("http://", _Refuse())
        session.mount("https://", _Refuse())
        session.mount(SITE, _ToLocal(self))
        return session


@pytest.fixture
def probe_site(monkeypatch: pytest.MonkeyPatch) -> Iterator[ProbeSite]:
    """The site, served for the test, with no proxy variable set."""
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    received: list[Received] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(received))
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        yield ProbeSite(f"http://127.0.0.1:{server.server_address[1]}", received)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@dataclass(frozen=True)
class ProbeRun:
    """A probe of a recorded run: its plan, each item's outcome, and the entries."""

    plan: ProbePlan
    outcomes: list[ProbeOutcome]
    entries: tuple[LoggedOutEntry, ...]


def run_probe(run_dir: Path, site: ProbeSite, *, delay: float = 0.0) -> ProbeRun:
    """Probe the run at *run_dir* against *site*, as the command does without the prompt."""
    # Imported here so an import error in the probe fails the probe tests only,
    # not the collection of every test through conftest.
    from graftpunk.observe.probe import finish, send

    digest, har = probe_digest(run_dir)
    plan = plan_for(digest, har, limit=50)
    outcomes = send(plan, session_factory=site.session, delay=delay)
    entries, _ = finish(plan, outcomes)
    return ProbeRun(plan, outcomes, entries)
