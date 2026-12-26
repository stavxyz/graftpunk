"""gp observe probe as a user runs it: the real command and its own session, over
real sockets, against a local site at an IP with a port and at a named host.

The other probe tests replace the session and record https://myshop.example, so
nothing in them shows what the command does with the address it is given. Every
address here is the local server's, so nothing leaves the machine. The guide's
examples name myshop.example, which the server answers for as an HTTP proxy.
"""

from __future__ import annotations

import contextlib
import json
import stat
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import typer
from typer.testing import CliRunner

from graftpunk.cli.main import app as gp_app
from graftpunk.cli.observe_commands import observe_app
from tests.unit.guide_harness import GUIDE_TEXT, fences, section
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


_Answer = tuple[int, str, str, str]
_LOGIN_FORM = '<form><input type="password" name="p"></form>'
_ANSWERS: dict[str, _Answer] = {
    "/api/me": (401, _JSON, '{"error": "login"}', ""),
    "/graphql": (200, _JSON, '{"data": {"viewer": null}}', ""),
    "/account": (302, _HTML, "", "/login"),
    "/login": (200, _HTML, _LOGIN_FORM, ""),
    "/api/items": (200, _JSON, '{"items": [{"sku": "b"}]}', ""),
    # What the guide's example runs ask for besides.
    "/stock": (200, _JSON, '{"items": [{"sku": "b"}]}', ""),
    "/orders": (200, _JSON, '{"data": {"viewer": null, "orders": []}}', ""),
    "/partner": (302, _JSON, "{}", "http://elsewhere.example/x"),
    "/reports": (200, _HTML, "<p>x</p>" * 40_000, ""),
}


def _handler(received: list[Received]) -> type[BaseHTTPRequestHandler]:
    class _LoggedOut(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def _answer(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            received.append(Received(self.command, self.path, list(self.headers.items()), body))
            path = urlsplit(self.path).path
            if path == "/hangup":
                self.close_connection = True
                return
            if b"orders" in body:
                path = "/orders"
            status, content_type, text, location = _ANSWERS.get(path, (404, _JSON, "{}", ""))
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(text)))
            self.send_header("Set-Cookie", "sid=fresh; Path=/")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            with contextlib.suppress(OSError):  # the probe stops reading at its cap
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
    method: str,
    url: str,
    answer: str,
    *,
    media_type: str = _JSON,
    body: str | None = None,
    body_type: str = _JSON,
    custom_header: bool = False,
) -> dict:
    headers = {
        "User-Agent": "Mozilla/5.0 (probe test)",
        "Accept": "*/*",
        "Accept-Language": "en-US",
        "Cookie": f"sid={_COOKIE}",
        "Authorization": "Bearer recorded-token-1",
        **({_CUSTOM_HEADER: "web-7"} if custom_header else {}),
    }
    request: dict = {
        "method": method,
        "url": url,
        "headers": [{"name": name, "value": value} for name, value in headers.items()],
        "cookies": [],
        "queryString": [],
    }
    if body is not None:
        request["postData"] = {"mimeType": body_type, "text": body}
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
        _entry("GET", f"{base}/api/me", '{"id": 7}', custom_header=True),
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


_SHOP = "http://myshop.example"
_FORM_POST = "application/x-www-form-urlencoded"


def _guide_blocks() -> list[str]:
    """The example output in the guide's section on the probe: every fenced block but
    the commands to type."""
    text = section(GUIDE_TEXT, "### What a dead session answers")
    return ["\n".join(fence.lines) for fence in fences(text) if fence.language != "bash"]


def _shop_recording() -> list[dict]:
    """The run whose plan, summary, and stub note the guide prints."""
    viewer = json.dumps({"query": "query Viewer { viewer { id } orders { n } }"})
    add = json.dumps({"query": "mutation AddToCart { add }"})
    login_page = f'<form method="post" action="/login"><input name="email">{_LOGIN_FORM[6:]}'
    return [
        _entry("GET", f"{_SHOP}/login", login_page, media_type=_HTML),
        _entry(
            "POST",
            f"{_SHOP}/login",
            "",
            media_type=_HTML,
            body="email=ada%40myshop.example&p=hunter2hunter2",
            body_type=_FORM_POST,
        ),
        _entry("GET", f"{_SHOP}/account", "<h1>Hello</h1>", media_type=_HTML),
        _entry("GET", f"{_SHOP}/api/me", '{"id": 7}'),
        _entry(
            "POST",
            f"{_SHOP}/graphql",
            '{"data": {"viewer": {"id": 7}, "orders": [{"n": 1}]}}',
            body=viewer,
        ),
        _entry("POST", f"{_SHOP}/graphql", '{"data": {"add": true}}', body=add),
        _entry("GET", "http://api.myshop.example/stock", '{"items": [{"sku": "a"}]}'),
        _entry("GET", f"{_SHOP}/reset-guide", "<h1>Reset</h1>", media_type=_HTML),
        _entry("GET", f"{_SHOP}/export?key=1", "{}"),
        _entry("GET", f"{_SHOP}/logout", "bye", media_type=_HTML),
    ]


def _other_answers(base: str) -> list[dict]:
    """A run whose answers give the digest lines the first one has no example of. *base*
    is the local site's own address: a connection it drops is a ``ConnectionError``
    there, as it is for most users, and a ``ProxyError`` through a proxy."""
    return [
        _entry("GET", f"{base}/partner", "<h1>Partner</h1>", media_type=_HTML),
        _entry("GET", f"{base}/reports", "<h1>Reports</h1>", media_type=_HTML),
        _entry("GET", f"{base}/hangup", "{}"),
        _entry("DELETE", f"{base}/api/items/1", "{}"),
    ]


def _gp_output(tmp_path: Path, name: str, entries: list[dict]) -> str:
    """All that the probe, the digest, and the scaffold print or write for a run of
    *entries*, whose session is *name*."""
    run = tmp_path / "observe" / name / "run-1"
    run.mkdir(parents=True)
    har = {"log": {"version": "1.2", "entries": entries}}
    (run / "network.har").write_text(json.dumps(har), encoding="utf-8")
    target = tmp_path / f"{name}-plugin"
    printed = []
    for args, answer in (
        (["observe", "probe", name, "--delay", "0"], "y\n"),
        (["observe", "digest", name], None),
        (["plugin", "new", "myshop", "--from-run", name, "--dir", str(target)], None),
    ):
        result = CliRunner().invoke(gp_app, args, input=answer)
        assert result.exit_code == 0, result.output
        printed.append(result.output)
    (plugin,) = target.rglob("plugin.py")
    return "\n".join([*printed, plugin.read_text(encoding="utf-8")])


def test_the_guides_example_output_is_what_the_commands_print(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_site: _Site
) -> None:
    for name in (*PROXY_VARIABLES, "NETRC", "GRAFTPUNK_SESSION"):
        monkeypatch.delenv(name, raising=False)
    local = f"http://127.0.0.1:{local_site.port}"
    monkeypatch.setenv("http_proxy", local)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.setattr("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path / "observe")
    monkeypatch.setattr("graftpunk.cli.observe_commands.OBSERVE_BASE_DIR", tmp_path / "observe")
    printed = [
        _gp_output(tmp_path, "myshop", _shop_recording()),
        _gp_output(tmp_path, "answers", _other_answers(local)),
        _gp_output(tmp_path, "items", [_entry("GET", f"{_SHOP}/api/items", '{"items": [1]}')]),
    ]
    lines = {line for output in printed for line in output.splitlines()}
    blocks = _guide_blocks()
    assert len(blocks) == 5
    assert [line for block in blocks for line in block.splitlines() if line not in lines] == []
    # But for the list of digest lines, each block is one run's output, whole and in order.
    whole = [block for block in blocks if "- logged out:" not in block]
    assert [b for b in whole if not any(b in output for output in printed)] == []
