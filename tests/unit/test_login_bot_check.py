"""A login that failed because the site showed a check for bots says so."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from graftpunk.exceptions import PluginError
from graftpunk.login_run import interruption_reason
from graftpunk.plugins import login_bot_check
from graftpunk.plugins.cli_plugin import LoginConfig, LoginStep, SitePlugin
from graftpunk.plugins.login_bot_check import bot_check_named_nodriver, bot_check_named_selenium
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


def _shown(text: str, url: str = "https://myshop.example/login?token=abc#part") -> str:
    return json.dumps({"url": url, "text": text})


async def _nodriver(plugin: SitePlugin, evaluate: Any, error: BaseException) -> None:
    async with bot_check_named_nodriver(plugin, SimpleNamespace(evaluate=evaluate)):
        raise error


def _events(logs: list[Any]) -> list[Any]:
    return [entry for entry in logs if entry["event"] == EVENT]


@pytest.mark.asyncio
async def test_the_error_and_the_event_name_the_check() -> None:
    wait = PluginError("Timed out waiting for '#user'")
    wait._timed_out = True
    page = AsyncMock(return_value=_shown("Hello.\n ONE more\n  check is required. Hold."))
    with capture_logs() as logs, pytest.raises(PluginError, match="check for bots") as caught:
        await _nodriver(_plugin(), page, wait)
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


@pytest.mark.asyncio
async def test_a_page_without_the_text_leaves_the_error_as_it_is() -> None:
    wait = PluginError("Timed out waiting for '#user'")
    wait._timed_out = True
    with capture_logs() as logs, pytest.raises(PluginError) as caught:
        await _nodriver(_plugin(), AsyncMock(return_value=_shown("Sign in")), wait)
    assert caught.value is wait
    assert interruption_reason(wait) == "timeout"
    assert _events(logs) == []


@pytest.mark.asyncio
async def test_a_plugin_that_declares_no_text_is_not_looked_at() -> None:
    page = AsyncMock(return_value=_shown(TEXT))
    error = ValueError("mine")
    with pytest.raises(ValueError, match="mine") as caught:
        await _nodriver(_plugin(bot_check=""), page, error)
    assert caught.value is error
    page.assert_not_awaited()


@pytest.mark.parametrize("answer", [None, "text", "[]", object()])
@pytest.mark.asyncio
async def test_an_answer_of_another_shape_leaves_the_error(answer: Any) -> None:
    error = ValueError("mine")
    with pytest.raises(ValueError, match="mine"):
        await _nodriver(_plugin(), AsyncMock(return_value=answer), error)


@pytest.mark.asyncio
async def test_a_browser_that_is_gone_leaves_the_error() -> None:
    error = ValueError("mine")
    with pytest.raises(ValueError, match="mine") as caught:
        await _nodriver(_plugin(), AsyncMock(side_effect=ConnectionError("closed")), error)
    assert caught.value is error


@pytest.mark.asyncio
async def test_a_browser_that_does_not_answer_leaves_the_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(login_bot_check, "_READ_WAIT_S", 0.01)

    async def never(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    with pytest.raises(ValueError, match="mine"):
        await asyncio.wait_for(_nodriver(_plugin(), never, ValueError("mine")), 5)


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(3), asyncio.CancelledError()])
def test_an_interrupt_is_not_held_up(error: BaseException) -> None:
    driver = MagicMock()
    driver.execute_script.return_value = _shown(TEXT)
    with pytest.raises(type(error)) as caught, bot_check_named_selenium(_plugin(), driver):
        raise error
    assert caught.value is error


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
