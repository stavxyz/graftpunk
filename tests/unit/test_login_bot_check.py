"""A login that failed because the site showed a check for bots says so."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from graftpunk.exceptions import PluginError
from graftpunk.login_run import interruption_reason
from graftpunk.plugins import login_bot_check
from graftpunk.plugins.cli_plugin import LoginConfig, LoginStep, SitePlugin
from graftpunk.plugins.login_bot_check import (
    _SHOWN_JS,
    bot_check_named_nodriver,
    bot_check_named_selenium,
)
from graftpunk.plugins.login_engine import generate_login_method

TEXT = "One more check is required"
EVENT = "login_blocked_by_bot_check"


def _plugin(bot_check: str = TEXT, backend: str = "nodriver") -> SitePlugin:
    class Shop(SitePlugin):
        site_name = "myshop"
        session_name = "myshop"
        help_text = "Test"
        base_url = "https://myshop.example"
        login_config = LoginConfig(
            steps=[LoginStep(fields={"username": "#user"}, submit="#go")], bot_check=bot_check
        )

    Shop.backend = backend
    return Shop()


def _shown(text: str, url: str = "https://me:hush@myshop.example/login?token=abc#part") -> str:
    return json.dumps({"url": url, "text": text})


class _Page:
    """A page that gives *answer*, or raises it, to either backend's read."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[Any] = []
        self.switch_to = SimpleNamespace(default_content=lambda: self.calls.append("top"))

    def execute_script(self, script: str) -> Any:
        self.calls.append(script)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def evaluate(self, script: str, *, return_by_value: bool) -> Any:
        assert return_by_value
        return self.execute_script(script)


def _login(backend: str, plugin: SitePlugin, page: _Page, error: BaseException) -> None:
    """Raise *error* in the block that *backend*'s logins run in."""
    if backend == "selenium":
        with bot_check_named_selenium(plugin, page):
            raise error
        return  # an error that was swallowed must not come from the other backend

    async def run() -> None:
        async with bot_check_named_nodriver(plugin, page):
            raise error

    # On a loop of its own, and not asyncio.run, which handles an interrupt itself.
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(run())
    finally:
        loop.close()


both = pytest.mark.parametrize("backend", ["nodriver", "selenium"])


def _events(logs: list[Any]) -> list[Any]:
    return [entry for entry in logs if entry["event"] == EVENT]


def _timed_out() -> PluginError:
    wait = PluginError("Timed out waiting for '#user'")
    wait._timed_out = True
    return wait


@both
def test_the_error_and_the_event_name_the_check(backend: str) -> None:
    wait = _timed_out()
    page = _Page(_shown("Hello.\n ONE more\n  check is required. Hold."))
    with capture_logs() as logs, pytest.raises(PluginError, match="check for bots") as caught:
        _login(backend, _plugin(), page, wait)
    assert caught.value.__cause__ is wait
    assert interruption_reason(caught.value) == "bot_check"
    assert _events(logs) == [
        {
            "event": EVENT,
            "log_level": "warning",
            "plugin": "myshop",
            "url": "https://myshop.example/login",
        }
    ]
    assert "token" not in str(caught.value)
    assert "hush" not in str(caught.value)


@both
def test_a_page_without_the_text_leaves_the_error_as_it_is(backend: str) -> None:
    wait = _timed_out()
    with capture_logs() as logs, pytest.raises(PluginError) as caught:
        _login(backend, _plugin(), _Page(_shown("Sign in")), wait)
    assert caught.value is wait
    assert interruption_reason(wait) == "timeout"
    assert _events(logs) == []


@both
def test_a_plugin_that_declares_no_text_is_not_looked_at(backend: str) -> None:
    page = _Page(_shown(TEXT))
    error = ValueError("mine")
    with pytest.raises(ValueError, match="mine") as caught:
        _login(backend, _plugin(bot_check=""), page, error)
    assert caught.value is error
    assert page.calls == []


@both
@pytest.mark.parametrize(
    "answer",
    [None, "text", "[]", object(), ConnectionError("closed")],
    ids=lambda value: type(value).__name__,
)
def test_a_read_that_fails_leaves_the_error(backend: str, answer: Any) -> None:
    error = ValueError("mine")
    page = _Page(answer)
    with pytest.raises(ValueError, match="mine") as caught:
        _login(backend, _plugin(), page, error)
    assert caught.value is error
    assert page.calls


@both
@pytest.mark.parametrize(
    "error",
    [KeyboardInterrupt(), SystemExit(3), asyncio.CancelledError()],
    ids=lambda value: type(value).__name__,
)
def test_an_interrupt_is_not_held_up(backend: str, error: BaseException) -> None:
    page = _Page(_shown(TEXT))
    with pytest.raises(type(error)) as caught:
        _login(backend, _plugin(), page, error)
    assert caught.value is error
    assert page.calls == []


def test_selenium_reads_the_whole_page_and_not_the_frame_it_was_left_in() -> None:
    page = _Page(_shown(TEXT))
    with pytest.raises(PluginError):
        _login("selenium", _plugin(), page, ValueError("mine"))
    # Without the return, a script answers nothing.
    assert page.calls == ["top", f"return {_SHOWN_JS}"]


@pytest.mark.asyncio
async def test_a_browser_that_does_not_answer_leaves_the_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(login_bot_check, "_READ_WAIT_S", 0.01)

    async def never(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    async def login() -> None:
        async with bot_check_named_nodriver(_plugin(), SimpleNamespace(evaluate=never)):
            raise ValueError("mine")

    with pytest.raises(ValueError, match="mine"):
        await asyncio.wait_for(login(), 5)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_and_its_shown_frames_are_read() -> None:
    program = """
const page = (text, frames = []) => ({
  body: text === null ? null : {innerText: text},
  querySelectorAll: () => frames,
});
const frame = (contentDocument, rects = 1) =>
  ({contentDocument, getClientRects: () => ({length: rects})});
globalThis.location = {href: "https://myshop.example/login"};
globalThis.document = page("top", [
  frame(page("inner", [frame(page("innermost"))])),
  frame(page("not shown"), 0),
  frame(null),
  frame(page(null)),
  frame(page("last")),
]);
process.stdout.write(SCRIPT);
""".replace("SCRIPT", _SHOWN_JS)
    done = subprocess.run(  # noqa: S603 (our own program)
        [str(shutil.which("node")), "-e", program],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert json.loads(done.stdout) == {
        "url": "https://myshop.example/login",
        "text": "top\ninner\ninnermost\nlast",
    }


@pytest.mark.asyncio
async def test_a_generated_nodriver_login_says_so() -> None:
    tab = MagicMock()
    tab.send = AsyncMock()
    tab.evaluate = AsyncMock(return_value=_shown(TEXT))
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.driver.get = AsyncMock(return_value=tab)
    steps = AsyncMock(side_effect=PluginError("no field"))
    with (
        patch("graftpunk.BrowserSession", return_value=session),
        patch("graftpunk.plugins.login_engine._run_nodriver_steps", steps),
        pytest.raises(PluginError, match="check for bots"),
    ):
        await generate_login_method(_plugin())({"username": "u"})


def test_a_generated_selenium_login_says_so() -> None:
    session = MagicMock()
    session.__enter__.return_value = session
    session.__exit__.return_value = False
    session.driver.execute_script.return_value = _shown(TEXT)
    with (
        patch("graftpunk.BrowserSession", return_value=session),
        patch(
            "graftpunk.plugins.login_engine._run_selenium_steps",
            side_effect=PluginError("no field"),
        ),
        pytest.raises(PluginError, match="check for bots"),
    ):
        generate_login_method(_plugin(backend="selenium"))({"username": "u"})


@pytest.mark.asyncio
async def test_a_hand_written_login_in_browser_session_says_so() -> None:
    tab = MagicMock()
    tab.send = AsyncMock()
    tab.evaluate = AsyncMock(return_value=_shown(TEXT))
    session = MagicMock()
    session.start_async = AsyncMock()
    session._quit_async = AsyncMock()
    session.driver.get = AsyncMock(return_value=tab)
    with (
        patch("graftpunk.BrowserSession", return_value=session),
        pytest.raises(PluginError, match="check for bots"),
    ):
        async with _plugin().browser_session():
            raise RuntimeError("the plugin's own")
    session._quit_async.assert_awaited_once()


def test_a_hand_written_login_in_browser_session_sync_says_so() -> None:
    session = MagicMock()
    session.driver.execute_script.return_value = _shown(TEXT)
    with (
        patch("graftpunk.BrowserSession", return_value=session),
        pytest.raises(PluginError, match="check for bots"),
        _plugin(backend="selenium").browser_session_sync(),
    ):
        raise RuntimeError("the plugin's own")


def test_text_of_spaces_alone_is_refused() -> None:
    with pytest.raises(ValueError, match="bot_check must not be whitespace"):
        _plugin(bot_check="  ")
