"""gp observe probe as a user runs it: the real command and its own session, over
real sockets, against a local site at an IP with a port and at a named host.

The other probe tests replace the session and record https://myshop.example, so
nothing in them shows what the command does with the address it is given. Every
address here is the local server's, so nothing leaves the machine.
"""

from __future__ import annotations

import json
import stat
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from graftpunk.cli.observe_commands import observe_app
from tests.unit.probe_site import PROXY_VARIABLES, Received

_COOKIE = "Zq9XkLmPwR4t7Bv2Hn8K"
_CUSTOM_HEADER = "X-Shop-Client"
_QUERY = json.dumps({"query": "query V { viewer { id } }"})
_MUTATION = json.dumps({"query": "mutation D { del }"})
_JSON = "application/json"
_HTML = "text/html"


@dataclass
class _Site:
    port: int
    received: list[Received] = field(default_factory=list)


def _handler(received: list[Received]) -> type[BaseHTTPRequestHandler]:
    class _LoggedOut(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def _answer(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            received.append(Received(self.command, self.path, list(self.headers.items()), body))
            status, content_type, text, location = {
                "/api/me": (401, _JSON, '{"error": "login"}', ""),
                "/graphql": (200, _JSON, '{"data": {"viewer": null}}', ""),
                "/account": (302, _HTML, "", "/login"),
                "/login": (200, _HTML, '<form><input type="password" name="p"></form>', ""),
                "/api/items": (200, _JSON, '{"items": [{"sku": "b"}]}', ""),
            }.get(self.path.split("?")[0], (404, _JSON, "{}", ""))
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(text)))
            self.send_header("Set-Cookie", "sid=fresh; Path=/")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(text.encode("utf-8"))

        def do_GET(self) -> None:
            self._answer()

        def do_POST(self) -> None:
            self._answer()

        def do_DELETE(self) -> None:
            self._answer()

    return _LoggedOut


@pytest.fixture
def local_site() -> Iterator[_Site]:
    received: list[Received] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(received))
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        yield _Site(server.server_address[1], received)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _entry(
    method: str, url: str, answer: str, *, media_type: str = _JSON, body: str | None = None
) -> dict:
    headers = {
        "User-Agent": "Mozilla/5.0 (probe test)",
        "Accept": "*/*",
        "Accept-Language": "en-US",
        "Cookie": f"sid={_COOKIE}",
        "Authorization": "Bearer recorded-token-1",
        _CUSTOM_HEADER: "web-7",
    }
    request: dict = {
        "method": method,
        "url": url,
        "headers": [{"name": name, "value": value} for name, value in headers.items()],
        "cookies": [],
        "queryString": [],
    }
    if body is not None:
        request["postData"] = {"mimeType": _JSON, "text": body}
    return {
        "startedDateTime": "2026-11-27T10:00:00.000Z",
        "time": 1,
        "request": request,
        "response": {
            "status": 200,
            "statusText": "OK",
            "headers": [{"name": "Content-Type", "value": media_type}],
            "cookies": [],
            "content": {"size": len(answer), "mimeType": media_type, "text": answer},
        },
    }


def _recording(base: str) -> list[dict]:
    return [
        _entry("GET", f"{base}/api/me", '{"id": 7}'),
        _entry("POST", f"{base}/graphql", '{"data": {"viewer": {"id": 7}}}', body=_QUERY),
        _entry("POST", f"{base}/graphql", '{"data": {"del": true}}', body=_MUTATION),
        _entry("GET", f"{base}/account", "<h1>Hello</h1>", media_type=_HTML),
        _entry("GET", f"{base}/api/items?page=1", '{"items": [{"sku": "a"}]}'),
        _entry("GET", f"{base}/logout", "bye", media_type=_HTML),
        _entry("DELETE", f"{base}/api/items/1", "{}"),
        _entry("GET", f"{base}/api/feed?access_token=v1", "{}"),
    ]


@pytest.fixture(params=["127.0.0.1", "localhost"])
def run_dir(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_site: _Site,
) -> Path:
    """A run recorded on the local site's address, in a HOME whose .netrc holds a
    login for it, with no proxy variable set."""
    for name in (*PROXY_VARIABLES, "NETRC", "GRAFTPUNK_SESSION"):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    netrc = home / ".netrc"
    netrc.write_text(f"machine {request.param} login ada password netrc-password\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("graftpunk.cli.observe_commands.OBSERVE_BASE_DIR", tmp_path / "observe")
    run = tmp_path / "observe" / "myshop" / "run-1"
    run.mkdir(parents=True)
    entries = _recording(f"http://{request.param}:{local_site.port}")
    har = {"log": {"version": "1.2", "entries": entries}}
    (run / "network.har").write_text(json.dumps(har), encoding="utf-8")
    return run


def _probe(*args: str, input: str | None = None):  # noqa: ANN202
    app = typer.Typer()
    app.add_typer(observe_app)
    return CliRunner().invoke(app, ["observe", "probe", "myshop", *args], input=input)


@pytest.mark.parametrize(
    ("args", "answer", "exit_code"),
    [(("--dry-run",), None, 0), ((), "n\n", 1), ((), "", 1)],
    ids=["dry run", "n", "empty stdin"],
)
def test_nothing_is_sent_without_a_yes(run_dir, local_site, args, answer, exit_code) -> None:
    result = _probe(*args, input=answer)
    assert result.exit_code == exit_code, result.output
    assert "requests: 4, one at a time" in result.output
    assert "skipped: 4" in result.output
    assert local_site.received == []
    assert not (run_dir / "logged-out.json").exists()


def test_the_site_sees_the_planned_requests_and_no_credential(run_dir, local_site) -> None:
    result = _probe("--yes", "--delay", "0")
    assert result.exit_code == 0, result.output
    # The mutation, the DELETE, /logout and the token URL never arrive; /login is
    # where /account redirects to.
    assert [(r.method, r.path, r.body) for r in local_site.received] == [
        ("GET", "/api/me", b""),
        ("POST", "/graphql", _QUERY.encode()),
        ("GET", "/account", b""),
        ("GET", "/login", b""),
        ("GET", "/api/items?page=1", b""),
    ]
    for received in local_site.received:
        names = {name.lower() for name, _ in received.headers}
        assert names <= {
            "host",
            "user-agent",
            "accept",
            "accept-language",
            "accept-encoding",
            "content-type",
            "content-length",
        }
        assert dict(received.headers)["User-Agent"] == "Mozilla/5.0 (probe test)"


def test_the_file_holds_each_endpoints_answer(run_dir, local_site) -> None:
    result = _probe("--yes", "--delay", "0")
    assert result.exit_code == 0, result.output
    assert "[4/4] GET /api/items" in result.output
    path = run_dir / "logged-out.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text(encoding="utf-8")
    assert _COOKIE not in text and "recorded-token-1" not in text
    # In the recording's own order: entry_index is the HAR position.
    got = {
        entry["entry_index"]: entry["class"] or entry["not_probed"]
        for entry in json.loads(text)["entries"]
    }
    assert got == {
        0: "rejected",
        1: "empty_data",
        2: "not_a_query",
        3: "login_page",
        4: "same_as_logged_in",
        5: "logout_url",
        6: "method",
        7: "secret_value",
    }
