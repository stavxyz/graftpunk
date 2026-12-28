"""A login run without the command layer: what it returns, and that it prints nothing."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from structlog.testing import capture_logs

from graftpunk import login_run
from graftpunk.cache import cache_session, list_sessions
from graftpunk.exceptions import StorageError
from graftpunk.login_run import (
    LoginOutcome,
    absent_browser_module,
    accepts_headless,
    prepare_login,
    sign_in,
)
from graftpunk.plugins import LoginConfig, LoginStep, SitePlugin
from graftpunk.plugins.login_settle import LoginVerdict, recording_login_verdict
from graftpunk.tokens import Token, TokenConfig
from tests.unit.cli_harness import cacheable_browser_session
from tests.unit.login_doubles import SLOT, Acme, browser, sid
from tests.unit.test_login_fields import _imported_names


@pytest.fixture(autouse=True)
def _scratch(fresh_backend: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("GRAFTPUNK_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)


def run(
    outcome: Any, *, saves: str = "new", login: Callable[..., Any] | None = None
) -> LoginOutcome:
    """Prepare and sign in an ``Acme`` whose login ends as *outcome*."""
    plugin = Acme(saves, outcome)
    page = AsyncMock(return_value=SimpleNamespace(live=False, url=""))
    with (
        patch("graftpunk.BrowserSession", return_value=browser(saves)),
        patch("graftpunk.plugins.login_settle.page_url_nodriver", page),
    ):
        return sign_in(prepare_login(plugin, {"username": "alice"}), login or plugin.login)


def wrapped_timeout() -> RuntimeError:
    exc = RuntimeError("the page did not load")
    exc.__cause__ = TimeoutError()
    return exc


@pytest.mark.parametrize("outcome", [True, False, RuntimeError("boom")])
def test_nothing_is_printed(outcome: Any, capsys: pytest.CaptureFixture[str]) -> None:
    # Log lines are graftpunk's log, not messages, and reach stderr by default.
    with capture_logs():
        run(outcome)
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_ok_names_the_slot_and_landed() -> None:
    prepared = prepare_login(Acme("new", True), {"username": "alice"})
    assert (prepared.target_name, prepared.identifier) == (SLOT, "alice")

    outcome = run(True)

    assert (outcome.status, outcome.landed) == ("ok", True)
    assert [(a.level, a.text) for a in outcome.advisories] == [("info", f"Session name: {SLOT}")]
    assert sid() == "new"


def test_a_label_names_the_slot_and_leaves_the_account() -> None:
    prepared = prepare_login(Acme("new", True), {"username": "alice"}, label="store2")
    assert (prepared.target_name, prepared.identifier) == ("acme@store2", "alice")


def test_false_is_refused_and_keeps_the_saved_session() -> None:
    run(True, saves="good")

    outcome = run(False, saves="bad")

    assert (outcome.status, outcome.landed, outcome.advisories) == ("refused", None, ())
    assert sid() == "good"


def test_a_raise_is_reported_as_text() -> None:
    run(True, saves="good")

    outcome = run(RuntimeError("boom"), saves="bad")

    assert (outcome.status, outcome.error_text, outcome.error_type, outcome.error_reason) == (
        "raised",
        "boom",
        "RuntimeError",
        "other",
    )
    assert sid() == "good"


@pytest.mark.parametrize(
    "exc", [TimeoutError(), requests.ConnectTimeout(), wrapped_timeout()], ids=repr
)
def test_a_timeout_is_named(exc: Exception) -> None:
    assert run(exc).error_reason == "timeout"


def test_a_missing_browser_package_is_named() -> None:
    exc = ModuleNotFoundError("No module named 'nodriver'", name="nodriver")
    with patch("graftpunk._distribution._importable", return_value=False):
        outcome = run(exc)
    assert (outcome.status, outcome.error_reason, outcome.missing_module) == (
        "raised",
        "missing_browser",
        "nodriver",
    )


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_and_an_exit_pass_through(exc: type[BaseException]) -> None:
    run(True, saves="good")
    with pytest.raises(exc):
        run(exc(), saves="bad")
    assert sid() == "good"


def test_success_that_saves_nothing_did_not_land() -> None:
    outcome = run(True, login=lambda credentials: True)

    assert (outcome.status, outcome.landed) == ("ok", False)
    assert [a.level for a in outcome.advisories] == ["info", "warn"]
    assert f"Nothing was written to '{SLOT}'" in outcome.advisories[1].text
    assert list_sessions() == []


def test_an_unreadable_store_leaves_landed_unknown() -> None:
    with patch.object(
        login_run, "get_session_metadata", side_effect=[None, StorageError("the store went away")]
    ) as read:
        outcome = run(True)
    assert read.call_count == 2
    assert (outcome.status, outcome.landed) == ("ok", None)
    assert sid() == "new"


def test_the_credentials_are_in_no_repr() -> None:
    prepared = prepare_login(Acme("new", True), {"username": "alice", "password": "hunter2xyz"})
    assert "hunter2xyz" not in repr(prepared)


def test_a_pin_an_earlier_release_stored_is_in_no_repr() -> None:
    # As graftpunk 1.24.0 left them: one slot named after the PIN, and the slot
    # this login writes recording it as the account.
    for name in ("acme@pin4417q", "acme"):
        cache_session(cacheable_browser_session("pin4417q"), name, account_rule=None)

    prepared = prepare_login(Acme("new", True), {"userPin": "pin4417q"})

    assert prepared.migration is not None
    assert prepared.migration.stale_name == "acme@pin4417q"
    assert prepared.stored_before is not None
    assert prepared.stored_before["account_identifier"] == "pin4417q"
    assert "pin4417q" not in repr(prepared)


def test_the_engine_records_missing_tokens_and_prints_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from graftpunk.plugins import login_engine

    plugin = MagicMock(site_name="acme")
    plugin.token_config = TokenConfig(tokens=(Token.from_cookie("xsrf", "X-XSRF"),))
    session = MagicMock()
    session.cookies = requests.cookies.RequestsCookieJar()
    verdict = LoginVerdict()

    with recording_login_verdict(verdict), capture_logs():
        login_engine._extract_and_cache_tokens_selenium(plugin, session, "https://acme.example")

    (text,) = verdict.advisories
    assert text.startswith("The login succeeded but did not read token(s) X-XSRF (cookie xsrf")
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_only_a_generated_login_needs_the_browser_packages() -> None:
    class Generated(SitePlugin):
        site_name = "acme"
        base_url = "https://acme.example"
        backend = "selenium"
        login_config = LoginConfig(steps=[LoginStep(fields={"username": "#u"}, submit="#go")])

    with patch("graftpunk._distribution._importable", return_value=False):
        assert absent_browser_module(Generated()) == "selenium"
        assert absent_browser_module(Acme("new", True)) is None
    assert absent_browser_module(Generated()) is None


def test_a_login_that_takes_headless_is_told_from_one_that_does_not() -> None:
    def takes(credentials: dict[str, str], *, headless: bool | None = None) -> bool:
        return True

    assert accepts_headless(takes)
    assert not accepts_headless(Acme("new", True).login)


def test_it_imports_neither_the_command_layer_nor_the_console() -> None:
    names = _imported_names(Path(login_run.__file__), "graftpunk")
    assert not {n for n in names if n.startswith(("graftpunk.cli", "graftpunk.console"))}
