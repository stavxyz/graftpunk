"""A plugin whose sign-in ends as a test says, over sessions that are really stored."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from graftpunk.cache import load_session_for_api
from graftpunk.graftpunk_session import GraftpunkSession
from graftpunk.plugins import SitePlugin

SLOT = "acme@alice"


def session(sid: str) -> Any:
    """A session whose ``sid`` cookie tells it from another."""
    made = GraftpunkSession()
    made.cookies.set("sid", sid, domain="acme.example")
    return made


def browser(sid: str) -> Any:
    """What ``browser_session()`` and its sync twin use of a BrowserSession, over a
    session that is really stored."""
    made = session(sid)
    made.driver = MagicMock(current_url="https://acme.example/home")
    made.driver.get = AsyncMock(return_value=MagicMock(send=AsyncMock()))
    made.start_async = AsyncMock()
    made._quit_async = AsyncMock()
    made.quit = MagicMock()
    made.transfer_nodriver_cookies_to_session = AsyncMock()
    made.transfer_driver_cookies_to_session = MagicMock()
    return made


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
            assert sid() == self.sid
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def sid() -> str | None:
    """The ``sid`` cookie of the session saved in SLOT."""
    return load_session_for_api(SLOT).cookies.get("sid")
