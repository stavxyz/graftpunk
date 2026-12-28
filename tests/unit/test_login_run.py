"""A login run without the command layer: what it returns, and that it prints nothing."""

from __future__ import annotations

import asyncio
import base64
import threading
import traceback
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote, quote_plus

import pytest
import requests
from structlog.testing import capture_logs

from graftpunk import login_run
from graftpunk.cache import cache_session, list_sessions
from graftpunk.exceptions import PluginError, StorageError
from graftpunk.logging import get_logger
from graftpunk.login_run import (
    Advisory,
    LoginOutcome,
    absent_browser_module,
    accepts_headless,
    login_secrets,
    prepare_login,
    sign_in,
)
from graftpunk.plugins import LoginConfig, LoginStep, SitePlugin
from graftpunk.plugins.login_settle import (
    LoginVerdict,
    note_login_advisory,
    note_login_failure,
    note_login_url,
    recording_login_verdict,
)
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


def test_a_check_for_bots_is_named_with_the_type_the_login_raised() -> None:
    named = PluginError("a check for bots")
    named._bot_check = True
    named.__cause__ = TimeoutError("no form")
    outcome = run(named)
    assert (outcome.error_reason, outcome.error_type) == ("bot_check", "TimeoutError")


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
        login_run, "read_session_metadata", side_effect=[None, StorageError("the store went away")]
    ):
        outcome = run(True)
    assert (outcome.status, outcome.landed) == ("ok", None)
    assert outcome.advisories[-1] == Advisory(
        "warn",
        f"Could not confirm that this login saved '{SLOT}': the session store could not be read.",
    )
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


SENTINEL = "s3nt!nel/pass word"
FRAGMENT = "s3nt"
CREDENTIALS = {"username": "alice", "password": SENTINEL, "pin": "pin4417q"}


def sign_in_with(
    login: Callable[..., Any], credentials: Mapping[str, str] = CREDENTIALS
) -> LoginOutcome:
    """Sign in to ``Acme`` with *login*, called as a plugin's own ``login`` is."""
    return sign_in(prepare_login(Acme("new", True), dict(credentials)), login)


def test_the_secrets_are_every_field_that_is_not_an_identifier() -> None:
    assert login_secrets({**CREDENTIALS, "otp": ""}) == (SENTINEL, "pin4417q")


@pytest.mark.parametrize("field", ["password", "pin"])
def test_a_raised_error_shows_no_secret(field: str, capfd: pytest.CaptureFixture[str]) -> None:
    def login(credentials: dict[str, str]) -> bool:
        value = credentials[field]
        try:
            raise ValueError(quote_plus(value))
        except ValueError as exc:
            raise RuntimeError(f"typed {value}") from exc

    outcome = sign_in_with(login, {"username": "alice", "password": "other", field: SENTINEL})

    shown = capfd.readouterr().err
    assert "RuntimeError" in shown
    assert "ValueError" in shown
    assert FRAGMENT not in shown
    assert outcome.error_text == "typed ***REDACTED***"
    assert FRAGMENT not in repr(outcome)


def test_every_link_of_the_logged_traceback_is_scrubbed() -> None:
    async def login(credentials: dict[str, str]) -> bool:
        value = credentials["password"]
        try:
            try:
                raise KeyError(value)
            except KeyError:
                raise ValueError(base64.b64encode(value.encode()).decode())  # noqa: B904
        except ValueError as exc:
            error = RuntimeError(f"typed {value}")
            error.add_note(f"at https://acme.example/?p={quote(value)}")
            raise error from exc

    with capture_logs() as logs:
        sign_in_with(login)

    (line,) = [entry for entry in logs if entry["event"] == "plugin_login_failed"]
    assert line["error"] == "typed ***REDACTED***"
    for name in ("KeyError: ", "ValueError: ", "RuntimeError: typed "):
        assert name in line["exception"]
    assert line["exception"].count("***REDACTED***") == 4
    assert FRAGMENT not in repr(logs)


@pytest.mark.parametrize("encode", [quote_plus, quote, lambda value: quote(value, safe="")])
def test_a_secret_in_the_page_address_is_removed(encode: Callable[[str], str]) -> None:
    def login(credentials: dict[str, str]) -> bool:
        address = f"https://acme.example/in?user=alice&password={encode(credentials['password'])}"
        note_login_url(lambda: address)
        return False

    outcome = sign_in_with(login)

    assert outcome.status == "refused"
    assert outcome.verdict.url == ("https://acme.example/in?user=alice&password=***REDACTED***")


def test_the_reason_and_the_engines_warnings_are_scrubbed() -> None:
    def login(credentials: dict[str, str]) -> bool:
        note_login_failure(f"the page says {credentials['password']} is wrong")
        note_login_advisory(f"the code {credentials['pin']} was used")
        return False

    verdict = sign_in_with(login).verdict

    assert verdict.reason == "the page says ***REDACTED*** is wrong"
    assert verdict.advisories == ["the code ***REDACTED*** was used"]


def test_messages_after_the_login_are_scrubbed() -> None:
    # The slot records, as its account, what is now this login's PIN.
    cache_session(cacheable_browser_session("pin4417q"), SLOT)

    outcome = sign_in_with(lambda credentials: True)

    texts = [a.text for a in outcome.advisories]
    assert any("was recorded for ***REDACTED***;" in text for text in texts)
    assert "pin4417q" not in repr(outcome)


def test_messages_before_the_login_are_scrubbed(capfd: pytest.CaptureFixture[str]) -> None:
    def migrate(*args: Any, **kwargs: Any) -> Any:
        return login_run.LegacySlotMigration(
            "pin", SLOT, action="kept", problem=f"Could not remove {SENTINEL}."
        )

    with (
        patch.object(login_run, "migrate_legacy_account_slot", migrate),
        patch.object(login_run, "read_session_metadata", side_effect=StorageError(SENTINEL)),
    ):
        prepared = prepare_login(Acme("new", True), dict(CREDENTIALS))

    assert prepared.advisories == (Advisory("warn", "Could not remove ***REDACTED***."),)
    shown = capfd.readouterr().err
    assert "session_metadata_lookup_failed" in shown
    assert FRAGMENT not in shown
    assert prepared.credentials == CREDENTIALS


def test_an_unexpected_return_value_is_scrubbed() -> None:
    with capture_logs() as logs:
        outcome = sign_in_with(lambda credentials: {"password": credentials["password"]})

    assert outcome.status == "ok"
    (line,) = [entry for entry in logs if entry["event"] == "login_unexpected_return"]
    assert line["result"] == "{'password': '***REDACTED***'}"


def test_the_username_is_still_shown(capfd: pytest.CaptureFixture[str]) -> None:
    def login(credentials: dict[str, str]) -> bool:
        raise RuntimeError(f"no account {credentials['username']}")

    assert sign_in_with(login).error_text == "no account alice"
    assert "no account alice" in capfd.readouterr().err


@pytest.mark.parametrize("exc", [None, RuntimeError("boom"), KeyboardInterrupt(), SystemExit(3)])
def test_the_scrub_ends_with_the_login(exc: BaseException | None) -> None:
    def login(credentials: dict[str, str]) -> bool:
        if exc is not None:
            raise exc
        return True

    with capture_logs() as logs:
        if exc is None or isinstance(exc, Exception):
            sign_in_with(login)
        else:
            with pytest.raises(type(exc)) as caught:
                sign_in_with(login)
            assert caught.value.args == exc.args
        get_logger("test").warning("afterwards", value=SENTINEL)

    assert logs[-1]["value"] == SENTINEL


def test_a_line_from_another_thread_is_scrubbed() -> None:
    def login(credentials: dict[str, str]) -> bool:
        log = get_logger("test")
        thread = threading.Thread(
            target=lambda: log.warning("typing", value=credentials["password"])
        )
        thread.start()
        thread.join()
        return False

    with capture_logs() as logs:
        sign_in_with(login)

    assert [entry["value"] for entry in logs if entry["event"] == "typing"] == ["***REDACTED***"]


def test_a_login_that_empties_its_credentials_is_still_scrubbed() -> None:
    def login(credentials: dict[str, str]) -> bool:
        raise RuntimeError(f"typed {credentials.pop('password')}")

    with capture_logs() as logs:
        assert sign_in_with(login).error_text == "typed ***REDACTED***"
    assert FRAGMENT not in repr(logs)


def test_the_longer_of_two_secrets_is_removed_whole() -> None:
    def login(credentials: dict[str, str]) -> bool:
        raise RuntimeError(f"typed {credentials['password']}")

    outcome = sign_in_with(login, {"username": "alice", "pin": "4417", "password": "4417-tail"})

    assert outcome.error_text == "typed ***REDACTED***"


@pytest.mark.parametrize("value", ["", "a", "ed"])
def test_an_empty_or_very_short_secret_leaves_the_text_alone(value: str) -> None:
    def login(credentials: dict[str, str]) -> bool:
        raise RuntimeError("the page timed out as it loaded")

    outcome = sign_in_with(login, {"username": "alice", "password": value})

    assert outcome.error_text == "the page timed out as it loaded"


@pytest.mark.parametrize("exc", [TimeoutError, asyncio.CancelledError])
def test_an_error_without_text_is_named_by_its_type(exc: type[BaseException]) -> None:
    def login(credentials: dict[str, str]) -> bool:
        raise exc

    with capture_logs() as logs:
        outcome = sign_in_with(login)

    assert (outcome.error_text, outcome.error_type) == (exc.__name__, exc.__name__)
    [failure] = [e for e in logs if e["event"] == "plugin_login_failed"]
    assert failure["error"] == exc.__name__


def test_a_missing_browser_package_keeps_its_message() -> None:
    def login(credentials: dict[str, str]) -> bool:
        raise ModuleNotFoundError("No module named 'nodriver'", name="nodriver")

    with patch("graftpunk._distribution._importable", return_value=False):
        outcome = sign_in_with(login)

    assert (outcome.error_text, outcome.missing_module) == (
        "No module named 'nodriver'",
        "nodriver",
    )


@pytest.mark.parametrize("ending", ["ok", "refused", "raised"])
def test_a_password_that_is_not_utf8_neither_stops_nor_shows(
    ending: str, capfd: pytest.CaptureFixture[str]
) -> None:
    # As Python reads the byte 0xFF from an environment variable.
    value = "s3nt\udcffx"

    def login(credentials: dict[str, str]) -> bool:
        if ending == "raised":
            raise ValueError(f"typed {credentials['password']}")
        return ending == "ok"

    outcome = sign_in_with(login, {"username": "alice", "password": value})

    assert outcome.status == ending
    assert outcome.error_text == ("typed ***REDACTED***" if ending == "raised" else "")
    assert FRAGMENT not in capfd.readouterr().err


def test_an_error_whose_text_cannot_be_read_is_a_raised_login(
    capfd: pytest.CaptureFixture[str],
) -> None:
    class UnreadableError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no text")

    def login(credentials: dict[str, str]) -> bool:
        raise UnreadableError(credentials["password"]) from ValueError(credentials["password"])

    outcome = sign_in_with(login)

    assert (outcome.status, outcome.error_type) == ("raised", "UnreadableError")
    shown = capfd.readouterr().err
    assert "ValueError: ***REDACTED***" in shown
    assert FRAGMENT not in shown + repr(outcome)


def test_a_cancelled_login_is_a_raised_login(capfd: pytest.CaptureFixture[str]) -> None:
    run(True, saves="good")

    async def login(credentials: dict[str, str]) -> bool:
        raise asyncio.CancelledError(f"typed {credentials['password']}")

    outcome = sign_in_with(login)

    assert (outcome.status, outcome.error_type) == ("raised", "CancelledError")
    assert outcome.error_text == "typed ***REDACTED***"
    assert FRAGMENT not in capfd.readouterr().err
    assert sid() == "good"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (f"login failed: {SENTINEL}", "login failed: ***REDACTED***"),
        (ValueError(SENTINEL), "***REDACTED***"),
        (3, 3),
        (None, None),
    ],
    ids=["text", "exception", "number", "none"],
)
def test_an_exit_carries_no_secret(code: Any, expected: Any) -> None:
    def login(credentials: dict[str, str]) -> bool:
        try:
            raise ValueError(credentials["password"])
        except ValueError as exc:
            raise SystemExit(code) from exc

    with pytest.raises(SystemExit) as caught:
        sign_in_with(login)

    assert caught.value.code == expected
    assert (caught.value.__cause__, caught.value.__context__) == (None, None)
    assert FRAGMENT not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("field", ["password", "otp"])
def test_a_secret_the_login_adds_is_scrubbed(field: str, capfd: pytest.CaptureFixture[str]) -> None:
    def login(credentials: dict[str, Any]) -> bool:
        credentials[field] = "added-4417"
        credentials[7] = object()
        note_login_failure(f"the page refused {credentials[field]}")
        raise RuntimeError(f"typed {credentials[field]}, was {SENTINEL}")

    outcome = sign_in_with(login)

    assert outcome.error_text == "typed ***REDACTED***, was ***REDACTED***"
    assert outcome.verdict.reason == "the page refused ***REDACTED***"
    shown = capfd.readouterr().err
    assert "RuntimeError" in shown
    assert "added-4417" not in shown
    assert FRAGMENT not in shown


def test_an_exit_shows_no_secret_the_login_added() -> None:
    def login(credentials: dict[str, str]) -> bool:
        credentials["otp"] = "added-4417"
        raise SystemExit(f"typed {credentials['otp']}")

    with pytest.raises(SystemExit) as caught:
        sign_in_with(login)
    assert caught.value.code == "typed ***REDACTED***"


class OddError(BaseException):
    """Neither an ``Exception`` nor an interrupt."""


@pytest.mark.parametrize("grouped", [False, True])
def test_any_other_base_exception_is_a_raised_login(
    grouped: bool, capfd: pytest.CaptureFixture[str]
) -> None:
    run(True, saves="good")

    def login(credentials: dict[str, str]) -> bool:
        error = OddError(f"typed {credentials['password']}")
        raise BaseExceptionGroup("several", [error]) if grouped else error

    outcome = sign_in_with(login)

    assert outcome.status == "raised"
    assert outcome.error_type == ("BaseExceptionGroup" if grouped else "OddError")
    shown = capfd.readouterr().err
    assert "OddError: typed ***REDACTED***" in shown
    assert FRAGMENT not in shown + repr(outcome)
    assert sid() == "good"


STORE = {"username": "shop12345", "customer_number": "12345"}


def test_a_message_names_the_session_whole_when_a_secret_is_part_of_it() -> None:
    cache_session(cacheable_browser_session("old12345"), "acme@shop12345")

    outcome = sign_in_with(lambda credentials: True, STORE)

    texts = [a.text for a in outcome.advisories]
    assert texts[0] == (
        "Session 'acme@shop12345' was recorded for old***REDACTED***; this login "
        "replaces it as shop***REDACTED***."
    )
    assert texts[1] == "Session name: acme@shop12345"
    assert texts[2].startswith("Nothing was written to 'acme@shop12345' by this login.")


@pytest.mark.parametrize("name", ["acme@pin4417q-main", "acme"])
def test_a_message_about_an_earlier_session_names_only_the_new_one_whole(name: str) -> None:
    label = name.partition("@")[2]
    # The site's name begins the secret, so a scrub around "acme" would leave its end.
    credentials = {"username": "", "pin": "acme-4417q", "code": "pin4417q"}

    def migrate(*args: Any, target_name: str, **kwargs: Any) -> Any:
        return login_run.LegacySlotMigration(
            "pin",
            target_name,
            stale_name="acme@acme-4417q",
            action="kept",
            problem=f"Kept acme@acme-4417q: this login wrote nothing to '{target_name}'.",
        )

    with patch.object(login_run, "migrate_legacy_account_slot", migrate):
        prepared = prepare_login(Acme("new", True), credentials, label=label)

    assert prepared.advisories == (
        Advisory("warn", f"Kept acme@***REDACTED***: this login wrote nothing to '{name}'."),
    )


def test_the_name_of_the_error_is_scrubbed() -> None:
    def login(credentials: dict[str, str]) -> bool:
        raise type(f"Bad_{credentials['pin']}", (Exception,), {})

    assert sign_in_with(login).error_type == "Bad_***REDACTED***"


def test_a_capture_that_cannot_open_is_returned_and_not_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from graftpunk.plugins.login_capture import start_login_capture

    blocker = tmp_path / "pin4417q"
    blocker.write_text("")

    def login(credentials: dict[str, str]) -> bool:
        with patch("graftpunk.observe.OBSERVE_BASE_DIR", blocker / "observe"):
            start_login_capture(
                Acme("new", True), "selenium", MagicMock(), "full", session_name=SLOT
            )
        return False

    with capture_logs():
        verdict = sign_in_with(login).verdict

    (text,) = verdict.advisories
    assert text.startswith("Observability capture unavailable for this login: ")
    assert "pin4417q" not in text
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")
