"""A failed login leaves the saved session as it was.

``browser_session()`` saves as its own block ends, before the ``login()`` around it
has returned, so a login that then returned ``False`` had already replaced a good
session with the one of a failed sign-in.
"""

from __future__ import annotations

import contextvars
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from graftpunk.cache import (
    _get_session_storage_backend,
    cache_session,
    clear_session_cache,
    get_session_metadata,
    hold_for_login,
    list_incomplete_sessions,
    list_sessions,
    list_sessions_with_metadata,
    load_session_for_api,
    login_saves,
    remove_session_objects,
    set_session_account,
    update_session_cookies,
    update_session_status,
)
from graftpunk.cli.login_commands import make_login_body
from graftpunk.config import get_settings, reset_settings
from graftpunk.exceptions import SessionExpiredError, SessionNotFoundError
from graftpunk.graftpunk_session import GraftpunkSession
from graftpunk.plugins import SitePlugin, cache_login_session
from graftpunk.session_identity import ACCOUNT_RULE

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
    @pytest.mark.parametrize("checks", [False, True], ids=["", "loads-it-first"])
    def test_a_failed_login_leaves_the_stored_session(
        self, sync: bool, outcome: Any, checks: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = _get_session_storage_backend().load_session(SLOT)
        assert _login(Acme("bad", outcome, sync=sync, checks=checks), monkeypatch) == 1
        assert _get_session_storage_backend().load_session(SLOT) == before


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
    with (
        patch.object(backend, "save_session", side_effect=OSError("disk full")),
        capture_logs() as logs,
    ):
        assert _login(Acme("new", True), monkeypatch) == 1
    assert "failed_to_cache_session" in [e["event"] for e in logs]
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


def test_cookies_rotated_while_checking_share_the_logins_fate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An API call made to check the new session writes its cookies back."""

    def rotating(outcome: bool) -> Acme:
        class Rotating(Acme):
            def _end(self) -> Any:
                api = load_session_for_api(SLOT)
                api.cookies.set("sid", "rotated", domain="acme.example")
                update_session_cookies(api, SLOT)
                assert _sid() == "rotated"
                return self.outcome

        return Rotating("new", outcome)

    with capture_logs() as logs:
        assert _login(rotating(False), monkeypatch) == 1
    assert _sid() == "good"
    assert "wrote_session_to_backend" not in [e["event"] for e in logs]
    assert _login(rotating(True), monkeypatch) == 0
    assert _sid() == "rotated"


def test_two_blocks_of_a_failed_login_save_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    class Twice(Acme):
        async def _login(self) -> Any:
            async with self.browser_session():
                pass
            return await super()._login()

    assert _login(Twice("bad", False), monkeypatch) == 1
    assert _sid() == "good"


def test_the_last_of_two_saves_to_a_slot_is_the_one_stored() -> None:
    with login_saves() as write:
        with hold_for_login():
            cache_session(_session("first"), SLOT)
            cache_session(_session("second"), SLOT)
        write()
    assert _sid() == "second"


def test_the_write_is_logged_when_it_happens(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture_logs() as logs:
        _login(Acme("bad", False), monkeypatch)
        _login(Acme("new", True), monkeypatch)
    ends = {"held_session_not_saved", "wrote_session_to_backend"}
    assert [e["event"] for e in logs if e["event"] in ends] == [
        "held_session_not_saved",
        "wrote_session_to_backend",
    ]


def test_a_held_slot_reads_as_a_stored_one() -> None:
    """Every read and write of the store sees the held session, and the stored one
    changes only when it is written."""
    stored = get_session_metadata(SLOT)
    with login_saves() as write:
        with hold_for_login():
            cache_session(_session("held"), "other")
            cache_session(_session("held"), SLOT, account_rule=None)
        assert list_sessions() == [SLOT, "other"]
        assert {m["name"] for m in list_sessions_with_metadata()} == {SLOT, "other"}
        assert _sid() == "held"
        update_session_status(SLOT, "logged_out")
        first = get_session_metadata(SLOT)
        set_session_account(SLOT, "bob")
        with pytest.raises(ValueError, match="Invalid status"):
            _get_session_storage_backend().update_session_metadata(SLOT, "nonsense")
        held = get_session_metadata(SLOT)
        assert held is not None
        assert (held["status"], held["account_identifier"]) == ("logged_out", "bob")
        assert held["storage_backend"] == "local"
        assert held["account_rule"] == ACCOUNT_RULE
        assert first is not None
        assert held["modified_at"] > first["modified_at"]
        assert clear_session_cache("other") == ["other"]
        assert list_sessions() == [SLOT]
        assert _outside(lambda: get_session_metadata(SLOT)) == stored
        write()
        assert _outside(lambda: get_session_metadata(SLOT)) == held
    assert get_session_metadata(SLOT) == held


@pytest.mark.parametrize("clear", [clear_session_cache, remove_session_objects])
def test_clearing_the_refused_session_leaves_the_stored_one(
    clear: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def clearing(outcome: bool) -> Acme:
        class Clearing(Acme):
            def _end(self) -> Any:
                assert clear(SLOT) == [SLOT]
                assert clear(SLOT) == []
                assert list_sessions() == []
                assert get_session_metadata(SLOT) is None
                assert not set_session_account(SLOT, "bob")
                with pytest.raises(SessionNotFoundError):
                    load_session_for_api(SLOT)
                return self.outcome

        return Clearing("bad", outcome)

    assert _login(clearing(False), monkeypatch) == 1
    assert _sid() == "good"
    assert _login(clearing(True), monkeypatch) == 0
    assert list_sessions() == []


def test_another_slot_a_login_saves_by_hand_is_written_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Extra(Acme):
        def _end(self) -> Any:
            cache_login_session(self, _session("extra"), name="other")
            return self.outcome

    assert _login(Extra("bad", False), monkeypatch) == 1
    assert _sid() == "good"
    assert load_session_for_api("other").cookies.get("sid") == "extra"


def test_a_slot_that_cannot_be_written_does_not_stop_the_others() -> None:
    backend = _get_session_storage_backend()
    save = backend.save_session

    def failing(name: str, *rest: Any) -> str:
        if name == "first":
            raise OSError("no room")
        return save(name, *rest)

    with (
        patch.object(backend, "save_session", failing),
        pytest.raises(OSError, match="no room"),
        login_saves() as write,
    ):
        with hold_for_login():
            cache_session(_session("a"), "first")
            cache_session(_session("b"), "second")
        write()
    assert list_sessions() == [SLOT, "second"]


def test_a_held_clear_that_fails_says_so_and_keeps_the_stored_session() -> None:
    backend = _get_session_storage_backend()
    with (
        patch.object(backend, "delete_session", side_effect=OSError("read-only")),
        capture_logs() as logs,
        pytest.raises(OSError, match="read-only"),
        login_saves() as write,
    ):
        with hold_for_login():
            cache_session(_session("bad"), SLOT)
        clear_session_cache(SLOT)
        write()
    assert "failed_to_delete_session" in [e["event"] for e in logs]
    assert _sid() == "good"


def test_a_held_save_over_an_incomplete_slot_is_not_incomplete(isolated_config: Any) -> None:
    (get_settings().sessions_dir / SLOT / "metadata.json").unlink()
    assert list_incomplete_sessions() == [SLOT]
    with login_saves():
        with hold_for_login():
            cache_session(_session("held"), SLOT)
        assert list_incomplete_sessions() == []
    assert list_incomplete_sessions() == [SLOT]


def test_a_block_that_ends_does_not_release_another_threads() -> None:
    """Two overlapping blocks in ``asyncio.to_thread`` workers share a login's saves."""
    with login_saves():
        worker = contextvars.copy_context()
        block = hold_for_login()
        worker.run(block.__enter__)
        with hold_for_login():
            pass
        worker.run(cache_session, _session("bad"), SLOT)
        worker.run(block.__exit__, None, None, None)
    assert _sid() == "good"


def test_a_held_session_expires_as_a_stored_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAFTPUNK_SESSION_TTL_HOURS", "0")
    reset_settings()
    with login_saves(), hold_for_login():
        cache_session(_session("held"), SLOT)
        with pytest.raises(SessionExpiredError):
            load_session_for_api(SLOT)


def _outside(read: Any) -> Any:
    """*read* as another process would do it, without the login's held saves."""
    return contextvars.Context().run(read)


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
