"""A failed login leaves the saved session as it was.

``browser_session()`` saves as its own block ends, before the ``login()`` around it
has returned, so a login that then returned ``False`` had already replaced a good
session with the one of a failed sign-in.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from graftpunk.cache import _get_session_storage_backend, list_sessions, load_session_for_api
from graftpunk.cli.login_commands import make_login_body
from graftpunk.graftpunk_session import GraftpunkSession
from graftpunk.plugins import SitePlugin, cache_login_session

SLOT = "acme@alice"


def _session(sid: str) -> Any:
    session = GraftpunkSession()
    session.cookies.set("sid", sid, domain="acme.example")
    return session


def _browser(sid: str) -> Any:
    """What ``browser_session()`` and its sync twin use of a BrowserSession, over a
    session that is really stored."""
    session = _session(sid)
    session.driver = MagicMock(current_url="https://acme.example/home")
    session.driver.get = AsyncMock(return_value=MagicMock(send=AsyncMock()))
    session.start_async = AsyncMock()
    session._quit_async = AsyncMock()
    session.quit = MagicMock()
    session.transfer_nodriver_cookies_to_session = AsyncMock()
    session.transfer_driver_cookies_to_session = MagicMock()
    return session


class Acme(SitePlugin):
    """Signs in as *sid* and ends as *outcome* says, after its browser has closed."""

    site_name = "acme"
    session_name = "acme"
    base_url = "https://acme.example"

    def __init__(self, sid: str, outcome: Any, *, sync: bool = False, checks: bool = False) -> None:
        super().__init__()
        self.sid, self.outcome, self.sync, self.checks = sid, outcome, sync, checks

    def login(self, credentials: dict[str, str]) -> Any:
        return self._login_sync() if self.sync else self._login()

    def _login_sync(self) -> Any:
        with self.browser_session_sync():
            pass
        return self._end()

    async def _login(self) -> Any:
        async with self.browser_session():
            pass
        return self._end()

    def _end(self) -> Any:
        if self.checks:
            assert _sid() == self.sid
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _sid() -> str | None:
    return load_session_for_api(SLOT).cookies.get("sid")


def _login(plugin: Acme, monkeypatch: pytest.MonkeyPatch, login: Any = None) -> int:
    monkeypatch.setenv("ACME_USERNAME", "alice")
    root = SimpleNamespace(obj={"observe_mode": "off"})
    ctx: Any = SimpleNamespace(find_root=lambda: root, command_path="gp acme login")
    page = AsyncMock(return_value=SimpleNamespace(live=False, url=""))
    with (
        patch("graftpunk.BrowserSession", return_value=_browser(plugin.sid)),
        patch("graftpunk.plugins.login_settle.page_url_nodriver", page),
    ):
        try:
            make_login_body(plugin, login or plugin.login, {"username": "#user"})(ctx)
        except SystemExit as exc:
            return int(exc.code or 0)
    return 0


@pytest.fixture(autouse=True)
def _good_session(isolated_config: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _login(Acme("good", True), monkeypatch) == 0
    assert _sid() == "good"


@pytest.mark.parametrize("sync", [False, True], ids=["nodriver", "selenium"])
class TestTheLoginDecides:
    @pytest.mark.parametrize("outcome", [True, None])
    def test_a_login_that_worked_saves(
        self, sync: bool, outcome: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert _login(Acme("new", outcome, sync=sync), monkeypatch) == 0
        assert _sid() == "new"

    @pytest.mark.parametrize("outcome", [False, RuntimeError("no")], ids=["false", "raises"])
    def test_a_failed_login_never_touches_the_store(
        self, sync: bool, outcome: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backend = _get_session_storage_backend()
        before = backend.load_session(SLOT)
        with (
            patch.object(backend, "save_session") as save,
            patch.object(backend, "delete_session") as delete,
        ):
            assert _login(Acme("bad", outcome, sync=sync), monkeypatch) == 1
        save.assert_not_called()
        delete.assert_not_called()
        assert backend.load_session(SLOT) == before


def test_a_failed_first_login_saves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _get_session_storage_backend().delete_session(SLOT)
    assert _login(Acme("bad", False), monkeypatch) == 1
    assert list_sessions() == []


def test_an_interrupted_login_saves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(KeyboardInterrupt):
        _login(Acme("bad", KeyboardInterrupt()), monkeypatch)
    assert _sid() == "good"


def test_a_login_can_load_the_session_it_just_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    """To check it against the site, as it could before the save was held."""
    assert _login(Acme("new", True, checks=True), monkeypatch) == 0
    assert _sid() == "new"


def test_a_save_that_fails_fails_the_login(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    backend = _get_session_storage_backend()
    with patch.object(backend, "save_session", side_effect=OSError("disk full")):
        assert _login(Acme("new", True), monkeypatch) == 1
    assert "Login failed: disk full" in capsys.readouterr().err
    assert _sid() == "good"


def test_a_session_a_login_caches_by_its_own_call_is_written_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = Acme("unused", False)

    def login(credentials: dict[str, str]) -> bool:
        cache_login_session(plugin, _session("by hand"))
        return False

    assert _login(plugin, monkeypatch, login) == 1
    assert _sid() == "by hand"


@pytest.mark.asyncio
async def test_a_login_called_without_gp_saves_as_its_block_ends() -> None:
    plugin = Acme("direct", False)
    page = AsyncMock(return_value=SimpleNamespace(live=False, url=""))
    with (
        patch("graftpunk.BrowserSession", return_value=_browser("direct")),
        patch("graftpunk.plugins.login_settle.page_url_nodriver", page),
    ):
        assert await plugin.login({}) is False
    assert load_session_for_api("acme").cookies.get("sid") == "direct"
