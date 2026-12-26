"""A failed login leaves the saved session as it was.

``browser_session()`` saves as its own block ends, before the ``login()`` around it
has returned, so a login that then returned ``False`` had already replaced a good
session with the one of a failed sign-in.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from graftpunk.cache import _get_session_storage_backend, list_sessions, load_session_for_api
from graftpunk.cli.login_commands import make_login_body
from graftpunk.graftpunk_session import GraftpunkSession
from graftpunk.plugins import SitePlugin, cache_login_session

pytestmark = pytest.mark.usefixtures("isolated_config")

SLOT = "acme@alice"


class Acme(SitePlugin):
    site_name = "acme"
    session_name = "acme"
    base_url = "https://acme.example"


def _saved(value: str) -> GraftpunkSession:
    session = GraftpunkSession()
    session.cookies.set("sid", value, domain="acme.example")
    return session


def _login(monkeypatch: pytest.MonkeyPatch, login: Any) -> int:
    monkeypatch.setenv("ACME_USERNAME", "alice")
    root = SimpleNamespace(obj={"observe_mode": "off"})
    ctx: Any = SimpleNamespace(find_root=lambda: root, command_path="gp acme login")
    try:
        make_login_body(Acme(), login, {"username": "#user"})(ctx)
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def _saving(value: str, outcome: Any) -> Any:
    """A login that saves a session as ``browser_session()`` does, then ends."""

    async def login(credentials: dict[str, str]) -> Any:
        cache_login_session(Acme(), _saved(value))
        # A login may load what it just saved, to check it against the site.
        assert load_session_for_api(SLOT).cookies.get("sid") == value
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return login


def _sid() -> str | None:
    return load_session_for_api(SLOT).cookies.get("sid")


@pytest.mark.parametrize("outcome", [True, None])
def test_a_login_that_worked_keeps_what_it_saved(
    monkeypatch: pytest.MonkeyPatch, outcome: Any
) -> None:
    assert _login(monkeypatch, _saving("new", outcome)) == 0
    assert _sid() == "new"


@pytest.mark.parametrize("outcome", [False, RuntimeError("no")], ids=["false", "raises"])
def test_a_failed_login_puts_the_good_session_back(
    monkeypatch: pytest.MonkeyPatch, outcome: Any
) -> None:
    assert _login(monkeypatch, _saving("good", True)) == 0
    before = _get_session_storage_backend().load_session(SLOT)

    assert _login(monkeypatch, _saving("bad", outcome)) == 1

    assert _sid() == "good"
    assert _get_session_storage_backend().load_session(SLOT) == before


def test_a_failed_first_login_saves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _login(monkeypatch, _saving("bad", False)) == 1
    assert list_sessions() == []


def test_an_interrupted_login_puts_the_good_session_back(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _login(monkeypatch, _saving("good", True)) == 0

    def login(credentials: dict[str, str]) -> bool:
        cache_login_session(Acme(), _saved("bad"))
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _login(monkeypatch, login)
    assert _sid() == "good"


def test_two_saves_go_back_to_what_was_there_before_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _login(monkeypatch, _saving("good", True)) == 0

    def login(credentials: dict[str, str]) -> bool:
        cache_login_session(Acme(), _saved("bad"))
        cache_login_session(Acme(), _saved("worse"))
        return False

    assert _login(monkeypatch, login) == 1
    assert _sid() == "good"


def test_a_slot_that_could_not_be_read_is_not_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable store does not say whether there was a session to lose."""
    backend = _get_session_storage_backend()

    def login(credentials: dict[str, str]) -> bool:
        with patch.object(backend, "load_session", side_effect=OSError("unreachable")):
            cache_login_session(Acme(), _saved("bad"))
        return False

    with patch("graftpunk.cache.LOG") as log:
        assert _login(monkeypatch, login) == 1

    assert _sid() == "bad"
    (warned,) = [
        c for c in log.warning.call_args_list if c.args[0] == "failed_login_session_not_undone"
    ]
    assert warned.kwargs["session"] == SLOT


def test_a_save_outside_a_login_is_left_alone() -> None:
    cache_login_session(Acme(), _saved("kept"))
    assert load_session_for_api("acme").cookies.get("sid") == "kept"
