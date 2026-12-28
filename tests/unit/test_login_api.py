"""``graftpunk.login_account`` signs a program in to a named account."""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import dataclasses
import json
import os
import pickle
import re
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote_plus

import pytest
import typer
from selenium.common.exceptions import NoSuchElementException, WebDriverException
from structlog.testing import capture_logs
from typer.testing import CliRunner

import graftpunk
from graftpunk import (
    AccountError,
    GraftpunkClient,
    LoginError,
    LoginInterruptedError,
    LoginNotSavedError,
    LoginRefusedError,
    login_account,
    login_api,
    login_run,
    paths,
)
from graftpunk.cache import (
    cache_session,
    copy_session,
    get_session_metadata,
    list_sessions,
    load_session_for_api,
    update_session_cookies,
)
from graftpunk.cli.plugin_commands import register_plugin_commands
from graftpunk.config import get_settings
from graftpunk.exceptions import PluginError, StorageError
from graftpunk.plugins import (
    CommandContext,
    LoginConfig,
    LoginStep,
    SitePlugin,
    command,
    login_engine,
)
from graftpunk.plugins.cli_plugin import cache_login_session
from graftpunk.plugins.login_settle import note_login_failure, note_login_url
from tests.unit.cli_harness import cacheable_browser_session
from tests.unit.login_doubles import Acme, browser, session
from tests.unit.test_login_fields import _imported_names

SENTINEL = "s3nt!nel/pass word"
FRAGMENT = "s3nt"
SLOT = "acme@store2"
ACCOUNTS = f"""
[acme.store1]
username = "alice"
password = "one-pass"

[acme.store2]
username = "bob"
password = "{SENTINEL}"
"""


class Site(Acme):
    """An ``Acme`` with an alias, a command, and a record of what each login was handed."""

    # Written again: a plugin class without its own names has no aliases.
    site_name = "acme"
    session_name = "acme"
    aliases = ("shop",)

    def __init__(self, outcome: Any = True, *, sid: str = "new", act: Any = None) -> None:
        super().__init__(sid, outcome)
        self.act = act
        self.handed: list[dict[str, str]] = []

    def login(self, credentials: dict[str, str]) -> Any:
        self.handed.append(dict(credentials))
        return self.act(credentials) if self.act else super().login(credentials)

    @command(help="Which session it is")
    def which(self, ctx: CommandContext) -> Any:
        return ctx.session.cookies.get("sid")


class OwnSlot(Site):
    """A plugin whose session is not named for its site."""

    site_name = "acme"
    session_name = "acme-shared"


class Generated(SitePlugin):
    """Its login is generated, so it needs the browser packages."""

    site_name = "acme"
    session_name = "acme"
    base_url = "https://acme.example"
    backend = "selenium"
    login_config = LoginConfig(
        steps=[LoginStep(fields={"username": "#u", "password": "#p"}, submit="#go")],
        url="/login",
        success="#account",
        timeout=0.05,
        settle=0.0,
    )


@pytest.fixture(autouse=True)
def _scratch(fresh_backend: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("GRAFTPUNK_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    write(ACCOUNTS)


def write(text: str) -> Path:
    path = paths.accounts_path()
    path.write_text(text)
    path.chmod(0o600)
    return path


@contextlib.contextmanager
def installed(*found: Any, sid: str = "new") -> Iterator[list[Any]]:
    """The plugins *found*, over a browser that signs in as *sid*. Yields the log."""
    page = AsyncMock(return_value=SimpleNamespace(live=False, url=""))
    with (
        patch("graftpunk.plugins.discover_all_plugins", return_value=found),
        patch("graftpunk.cli.plugin_commands.discover_all_plugins", return_value=found),
        patch("graftpunk.BrowserSession", return_value=browser(sid)),
        patch("graftpunk.plugins.login_settle.page_url_nodriver", page),
        capture_logs() as logs,
    ):
        yield logs


def sign_in(plugin: Any, account: str = "store2", **options: Any) -> str:
    with installed(plugin, sid=getattr(plugin, "sid", "new")):
        return login_account("acme", account, **options)


def failed(plugin: Any, account: str = "store2") -> LoginError:
    try:
        sign_in(plugin, account)
    except LoginError as exc:
        error = exc
    except (KeyboardInterrupt, SystemExit) as exc:
        # Let through, either would end the test run and not only this test.
        pytest.fail(f"{type(exc).__name__} came out of login_account")
    else:
        pytest.fail("the login did not fail")
    return error


def events(logs: list[Any], name: str) -> list[Any]:
    return [entry for entry in logs if entry["event"] == name]


def sid(name: str = SLOT) -> Any:
    return load_session_for_api(name).cookies.get("sid")


def assert_no_secret(error: BaseException, *, fragment: str = FRAGMENT) -> None:
    """What a program that logs *error*, its chain, and its frames would write."""
    assert error.__cause__ is None
    assert error.__context__ is None
    shown = "".join(traceback.format_exception(error)) + repr(error) + repr(vars(error))
    frames = [
        frame.f_locals
        for frame, _ in traceback.walk_tb(error.__traceback__)
        if "graftpunk" in Path(frame.f_code.co_filename).parent.name
    ]
    assert frames
    for text in (shown, repr(frames)):
        assert fragment not in text
        assert quote_plus(SENTINEL) not in text


# What it returns and stores


@pytest.mark.parametrize(
    ("plugin", "site", "name"),
    [(Site, "acme", SLOT), (Site, "shop", SLOT), (OwnSlot, "acme", "acme-shared@store2")],
    ids=["site-name", "alias", "own-slot"],
)
def test_it_returns_the_session_a_client_can_use(plugin: type[Site], site: str, name: str) -> None:
    found = plugin()
    with installed(found):
        returned = login_account(site, "store2")
        assert returned == name
        with GraftpunkClient(site, session=returned) as client:
            assert client.which().data == "new"
    assert found.handed == [{"username": "bob", "password": SENTINEL}]


def kept() -> tuple[Any, ...]:
    """What is saved in SLOT, but for when."""
    metadata = get_session_metadata(SLOT)
    assert metadata is not None
    cookies = [(c.name, c.value, c.domain) for c in load_session_for_api(SLOT).cookies]
    return cookies, metadata["account_identifier"], metadata["account_rule"]


def test_it_stores_what_the_command_stores() -> None:
    app = typer.Typer()
    with installed(Site()):
        register_plugin_commands(app, notify_errors=False)
        result = CliRunner().invoke(app, ["acme", "login", "--as", "store2"])
    assert result.exit_code == 0, result.output
    by_command = kept()
    graftpunk.clear_session_cache(SLOT)

    assert sign_in(Site()) == SLOT
    assert kept() == by_command
    assert by_command[1] == "bob"


@pytest.mark.usefixtures("_fast_login_timings")
def test_a_generated_login_stores_what_the_command_stores() -> None:
    def ended(way: Callable[[], Any], *, sid: str, signed_in: bool) -> Any:
        """What *way* gives over a page that shows the account only when *signed_in*."""

        def find(by: str, selector: str) -> Any:
            if selector == "#account" and not signed_in:
                raise NoSuchElementException(selector)
            return MagicMock()

        made = browser(sid)
        made.driver = MagicMock(current_url="https://acme.example/home")
        made.driver.find_element = find
        opened = MagicMock()
        opened.return_value.__enter__.return_value = made
        opened.return_value.__exit__.return_value = False
        with installed(Generated()), patch("graftpunk.BrowserSession", opened):
            return way()

    def command() -> int:
        app = typer.Typer()
        register_plugin_commands(app, notify_errors=False)
        return CliRunner().invoke(app, ["acme", "login", "--as", "store2"]).exit_code

    def call() -> str:
        return login_account("acme", "store2")

    assert ended(command, sid="new", signed_in=True) == 0
    by_command = kept()
    graftpunk.clear_session_cache(SLOT)
    assert ended(call, sid="new", signed_in=True) == SLOT
    assert kept() == by_command

    with pytest.raises(LoginRefusedError) as caught:
        ended(call, sid="bad", signed_in=False)
    assert caught.value.reason
    assert_no_secret(caught.value)
    assert kept() == by_command


def test_two_logins_from_one_path_use_their_own_file() -> None:
    plugin = Site()
    sign_in(plugin)
    write('[acme.store2]\nusername = "bob"\npassword = "changed"\n')
    sign_in(plugin)
    assert [handed["password"] for handed in plugin.handed] == [SENTINEL, "changed"]


# How it fails


def saves_nothing(credentials: dict[str, str]) -> bool:
    return True


def refuses(credentials: dict[str, str]) -> bool:
    note_login_failure("the site said no")
    note_login_url(lambda: "https://acme.example/login")
    return False


def test_an_error_names_the_site_and_not_the_alias() -> None:
    write("[broken")
    with installed(Site()), pytest.raises(AccountError) as caught:
        login_account("shop", "store2")
    assert caught.value.site == "acme"


def test_an_incomplete_account_is_an_account_error() -> None:
    path = write('[acme.store2]\nusername = "bob"\n')
    plugin = Site()
    error = failed(plugin)
    assert type(error) is AccountError
    assert (error.site, error.account, error.field) == ("acme", "store2", "password")
    assert str(path) in str(error)
    assert plugin.handed == []


@pytest.mark.parametrize(
    "contents", ["", "[acme.store2\n", '[othersite.store2]\nusername = "bob"\n'], ids=repr
)
def test_a_file_without_the_account_is_an_account_error(contents: str) -> None:
    write(contents)
    plugin = Site()
    error = failed(plugin)
    assert type(error) is AccountError
    assert (error.site, error.account, error.field) == ("acme", "store2", None)
    assert plugin.handed == []


def test_an_accounts_file_that_fails_oddly_is_an_account_error() -> None:
    def odd() -> Any:
        raise RuntimeError(f"it held {SENTINEL}")

    with (
        installed(Site()) as logs,
        patch.object(login_api, "read_accounts_file", odd),
        pytest.raises(LoginError) as caught,
    ):
        login_account("acme", "store2")
    error = caught.value
    assert type(error) is AccountError
    assert "RuntimeError" in str(error)
    assert_no_secret(error)
    (line,) = events(logs, "login_account_unread")
    assert (line["site"], line["account"]) == ("acme", "store2")
    assert line["exc_type"] == "RuntimeError"
    assert re.fullmatch(r".*test_login_api\.py:\d+ in odd", line["raised_at"])
    assert FRAGMENT not in repr(logs)


def test_a_refused_login_has_the_reason_and_the_page() -> None:
    error = failed(Site(act=refuses))
    assert isinstance(error, LoginRefusedError)
    assert (error.site, error.account) == ("acme", "store2")
    assert (error.reason, error.url) == ("the site said no", "https://acme.example/login")
    assert "the site said no" in str(error)


def test_a_login_that_returns_false_alone_has_no_reason() -> None:
    error = failed(Site(False))
    assert isinstance(error, LoginRefusedError)
    assert (error.reason, error.url) == ("", "")


@pytest.mark.parametrize(
    ("raised", "reason"), [(TimeoutError("too slow"), "timeout"), (ValueError("odd"), "other")]
)
def test_a_login_that_raises_is_interrupted(raised: Exception, reason: str) -> None:
    error = failed(Site(raised))
    assert isinstance(error, LoginInterruptedError)
    assert (error.site, error.account) == ("acme", "store2")
    assert (error.reason, error.original_type) == (reason, type(raised).__name__)
    assert str(raised) in str(error)


def test_a_login_stopped_by_a_check_for_bots_says_so() -> None:
    named = PluginError("a check for bots")
    named._bot_check = True
    named.__cause__ = ValueError("no form")
    error = failed(Site(named))
    assert isinstance(error, LoginInterruptedError)
    assert (error.reason, error.original_type) == ("bot_check", "ValueError")


def no_node() -> Exception:
    from nodriver.core.connection import ProtocolException

    return ProtocolException("no node")


@pytest.mark.parametrize(
    ("wait", "look"),
    [
        ("wait_for", lambda: None),
        ("wait_for", no_node),
        ("wait_for_element", lambda: None),
        ("wait_for_element", no_node),
        ("wait_for_element", lambda: ConnectionError("closed")),
    ],
    ids=["step-nothing", "step-no-node", "nothing", "no-node", "connection"],
)
def test_an_element_that_does_not_appear_in_time_is_a_timeout(
    wait: str, look: Callable[[], Exception | None]
) -> None:
    found = look()
    looks = {"side_effect": found} if found else {"return_value": None}
    tab = MagicMock(select=AsyncMock(**looks), query_selector=AsyncMock(**looks))

    async def waits() -> None:
        if wait == "wait_for":
            with patch.object(login_engine, "_ELEMENT_WAIT_TIMEOUT", 0.05):
                await login_engine._wait_for_element(tab, "#x", "Step 1")
        else:
            await login_engine.wait_for_element(tab, "#x", timeout=0.05)

    error = failed(Site(act=lambda credentials: waits()))
    assert isinstance(error, LoginInterruptedError)
    assert (error.reason, error.original_type) == ("timeout", "PluginError")
    assert "'#x'" in str(error)


def test_a_missing_browser_package_is_found_before_the_file_is_read() -> None:
    write("[broken")
    with patch("graftpunk._distribution.absent_browser_module", return_value="nodriver"):
        error = failed(Generated())
    assert isinstance(error, LoginInterruptedError)
    assert (error.reason, error.original_type) == ("missing_browser", "")
    assert "'nodriver'" in str(error)
    assert "[browser]" in str(error)


def test_a_missing_browser_package_the_login_needs_is_named() -> None:
    raised = ModuleNotFoundError("No module named 'nodriver'", name="nodriver")
    with patch("graftpunk._distribution._importable", return_value=False):
        error = failed(Site(raised))
    assert isinstance(error, LoginInterruptedError)
    assert (error.reason, error.original_type) == ("missing_browser", "ModuleNotFoundError")
    assert "[browser]" in str(error)


def test_a_session_that_cannot_be_stored_is_interrupted() -> None:
    from graftpunk.cache import _get_session_storage_backend

    backend = _get_session_storage_backend()
    with patch.object(backend, "save_session", side_effect=OSError("disk full")):
        error = failed(Site())
    assert isinstance(error, LoginInterruptedError)
    assert "disk full" in str(error)


@pytest.mark.parametrize("saved_before", [False, True])
def test_success_that_saved_nothing_is_not_saved_error(saved_before: bool) -> None:
    if saved_before:
        sign_in(Site(sid="good"))
    error = failed(Site(act=saves_nothing))
    assert type(error) is LoginNotSavedError
    assert (error.site, error.account) == ("acme", "store2")
    assert SLOT in str(error)
    assert "could not confirm" not in str(error)


def metadata_path() -> Path:
    return get_settings().sessions_dir / SLOT / "metadata.json"


def forget_login_id() -> None:
    """Leave the saved session as a release before 1.48.2 stores it."""
    path = metadata_path()
    record = json.loads(path.read_text())
    del record["login_id"]
    path.write_text(json.dumps(record))


@pytest.mark.parametrize("earlier_release", [False, True])
def test_a_write_back_during_the_login_is_not_its_save(earlier_release: bool) -> None:
    sign_in(Site(sid="good"))
    if earlier_release:
        forget_login_id()
    other_program = load_session_for_api(SLOT)
    before = get_session_metadata(SLOT)

    def act(credentials: dict[str, str]) -> bool:
        other_program.cookies.set("rotated", "1", domain="acme.example")
        update_session_cookies(other_program, SLOT)
        cache_session(session("new"), "acme")
        return True

    error = failed(Site(act=act))

    after = get_session_metadata(SLOT)
    assert before is not None
    assert after is not None
    assert after["modified_at"] != before["modified_at"]
    assert sid() == "good"
    assert type(error) is LoginNotSavedError
    assert "saved nothing" in str(error)


def test_an_earlier_releases_write_back_is_not_its_save() -> None:
    """Such a release drops the ``login_id`` it does not know."""
    sign_in(Site(sid="good"))

    def act(credentials: dict[str, str]) -> bool:
        forget_login_id()
        path = metadata_path()
        record = json.loads(path.read_text())
        path.write_text(json.dumps({**record, "modified_at": record["expires_at"]}))
        return True

    assert type(failed(Site(act=act))) is LoginNotSavedError


def by_copy(plugin: Any) -> None:
    cache_session(session("new"), "acme")
    copy_session("acme", SLOT, account_identifier="bob")


@pytest.mark.parametrize("earlier_release", [False, True])
@pytest.mark.parametrize(
    "save",
    [
        lambda plugin: cache_login_session(plugin, session("new")),
        lambda plugin: cache_session(session("new"), SLOT),
        by_copy,
        None,
    ],
    ids=["cache_login_session", "cache_session", "copy_session", "browser_session_sync"],
)
def test_each_way_to_save_over_a_session_is_a_save(save: Any, earlier_release: bool) -> None:
    sign_in(Site(sid="good"))
    if earlier_release:
        forget_login_id()

    def act(credentials: dict[str, str]) -> bool:
        if save is None:
            with plugin.browser_session_sync():
                pass
        else:
            save(plugin)
        return True

    plugin = Site(act=act)
    assert sign_in(plugin) == SLOT
    assert sid() == "new"


def test_a_nested_login_leaves_the_plugins_recording_as_it_was() -> None:
    plugin = Site()
    plugin.observe_mode = "full"
    seen: list[str] = []

    def act(credentials: dict[str, str]) -> bool:
        seen.append(plugin.observe_mode)
        plugin.act = None
        return True

    plugin.act = act
    failed(plugin)
    assert seen == ["off"]
    assert plugin.observe_mode == "full"


def test_a_failed_login_leaves_the_plugins_recording_as_it_was() -> None:
    plugin = Site(RuntimeError("no"))
    plugin.observe_mode = "full"
    failed(plugin)
    assert plugin.observe_mode == "full"


@pytest.mark.parametrize("pipe", [False, True])
def test_an_accounts_commands_run_once_and_the_file_is_read_once(
    pipe: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = tmp_path / "ran"
    text = f'[acme.store2]\nusername = "bob"\npassword = "$(echo x >> {ran}; echo pass)"\n'
    write(text)
    if pipe:
        read_end, write_end = os.pipe()
        os.write(write_end, text.encode())
        os.close(write_end)
        monkeypatch.setenv("GRAFTPUNK_ACCOUNTS_FILE", f"/dev/fd/{read_end}")
    plugin = Site()
    try:
        assert sign_in(plugin) == SLOT
    finally:
        if pipe:
            os.close(read_end)
    assert plugin.handed == [{"username": "bob", "password": "pass"}]
    assert ran.read_text() == "x\n"


class Pin(Site):
    """graftpunk 1.24.0 named its sessions after the PIN."""

    site_name = "acme"
    session_name = "acme"
    login_config = LoginConfig(steps=[LoginStep(fields={"userPin": "#pin"}, submit="#go")])


def test_a_session_named_after_a_secret_is_gone_after_the_call() -> None:
    write('[acme.store2]\nuserPin = "pin4417q"\n')
    cache_session(cacheable_browser_session("pin4417q"), "acme@pin4417q", account_rule=None)
    assert sign_in(Pin()) == SLOT
    assert list_sessions() == [SLOT]


def unreadable(path: Path) -> None:
    path.rename(path.with_name("kept"))
    path.mkdir()


def readable_again(path: Path) -> None:
    path.rmdir()
    path.with_name("kept").rename(path)


def broken(text: str) -> Callable[[Path], None]:
    def write_over(path: Path) -> None:
        path.with_name("kept").write_bytes(path.read_bytes())
        path.write_text(text)

    return write_over


def whole_again(path: Path) -> None:
    path.write_bytes(path.with_name("kept").read_bytes())


@pytest.mark.parametrize("when", ["before", "after", "both"])
@pytest.mark.parametrize(
    ("spoil", "restore"),
    [
        (unreadable, readable_again),
        (broken("{"), whole_again),
        (broken("[]"), whole_again),
        (broken("{}"), whole_again),
    ],
    ids=["unreadable", "cut-off", "no-object", "empty-object"],
)
def test_an_unreadable_store_says_it_could_not_confirm(
    spoil: Callable[[Path], None], restore: Callable[[Path], None], when: str
) -> None:
    """The local store answers None to its other callers in most of these cases."""
    sign_in(Site(sid="good"))
    path = get_settings().sessions_dir / SLOT / "metadata.json"
    assert path.is_file()

    def act(credentials: dict[str, str]) -> bool:
        if when == "before":
            restore(path)
        elif when == "after":
            spoil(path)
        return True

    if when != "after":
        spoil(path)
    error = failed(Site(act=act))
    assert type(error) is LoginNotSavedError
    assert "could not confirm" in str(error)


@pytest.mark.parametrize("ending", [False, RuntimeError("no"), SystemExit(3)], ids=repr)
def test_a_failure_keeps_the_saved_session(ending: Any) -> None:
    sign_in(Site(sid="good"))
    before = get_session_metadata(SLOT)
    failed(Site(ending, sid="bad"))
    write("[broken")
    failed(Site(sid="bad"))
    assert sid() == "good"
    assert get_session_metadata(SLOT) == before


@pytest.mark.parametrize(
    ("code", "text"),
    [
        (3, "finish: SystemExit: 3"),
        (None, "finish: SystemExit"),
        ("", "finish: SystemExit"),
        (f"bad {SENTINEL}", "finish: SystemExit: bad ***REDACTED***"),
    ],
    ids=["number", "none", "empty", "text"],
)
def test_sys_exit_in_a_login_does_not_end_the_program(code: Any, text: str) -> None:
    error = failed(Site(SystemExit(code)))
    assert isinstance(error, LoginInterruptedError)
    assert (error.reason, error.original_type) == ("other", "SystemExit")
    assert str(error).endswith(text)
    assert_no_secret(error)


def test_a_keyboard_interrupt_passes_through_and_frees_the_next_login() -> None:
    with pytest.raises(KeyboardInterrupt):
        sign_in(Site(KeyboardInterrupt()))
    done: list[str] = []
    thread = threading.Thread(target=lambda: done.append(sign_in(Site())))
    thread.start()
    thread.join(30)
    assert done == [SLOT]


# Mistakes in the call


class NoLogin(SitePlugin):
    site_name = "acme"
    session_name = "acme"
    base_url = "https://acme.example"


def test_a_running_loop_a_bad_name_and_an_unknown_site_are_not_login_errors() -> None:
    write("[broken")

    async def inside() -> None:
        login_account("acme", "store2")

    with installed(Site()):
        with pytest.raises(RuntimeError, match="thread"):
            asyncio.run(inside())
        for name in ("", "Store2"):
            with pytest.raises(ValueError, match="Account label"):
                login_account("acme", name)
        with pytest.raises(PluginError, match="'nosite' is unknown"):
            login_account("nosite", "store2")
    with installed(NoLogin()), pytest.raises(PluginError, match="acme.*no login"):
        login_account("acme", "store2")


@pytest.mark.parametrize("attribute", ["site_name", "session_name", "login_config", "login"])
@pytest.mark.parametrize("raised", [KeyError, SystemExit])
def test_a_plugin_that_cannot_be_read_is_a_plugin_error(
    raised: type[BaseException], attribute: str, tmp_path: Path
) -> None:
    ran = tmp_path / "ran"
    write(f'[acme.store2]\nusername = "bob"\npassword = "$(echo x >> \'{ran}\'; echo two)"\n')
    plugin = Site()

    def broken(self: Any) -> Any:
        raise raised("not configured")

    # On a class of its own, after it was built: only reading it later raises.
    plugin.__class__ = type("Broken", (Site,), {"aliases": ()})
    setattr(type(plugin), attribute, property(broken))
    try:
        with installed(plugin), pytest.raises(PluginError, match="not configured"):
            login_account("acme", "store2")
    except SystemExit:
        pytest.fail("SystemExit came out of login_account")
    assert not ran.exists()


# Secrets


def raises_secret(credentials: dict[str, str]) -> bool:
    try:
        raise ValueError(f"posted {quote_plus(credentials['password'])}")
    except ValueError as exc:
        raise RuntimeError(f"no luck with {credentials['password']}") from exc


def refuses_secret(credentials: dict[str, str]) -> bool:
    note_login_failure(f"the page shows {credentials['password']}")
    url = f"https://acme.example/?p={quote_plus(credentials['password'])}"
    note_login_url(lambda: url)
    return False


FAILED_COMMAND = (
    f'[acme.store2]\nusername = "bob"\npin = "x"\npassword = "$(echo \'{SENTINEL}\'; exit 3)"\n'
)


@pytest.mark.parametrize("failure", ["refused", "raised", "account", "not_saved"])
def test_a_logged_error_holds_no_secret(failure: str, capfd: pytest.CaptureFixture[str]) -> None:
    kind, act = {
        "refused": (LoginRefusedError, refuses_secret),
        "raised": (LoginInterruptedError, raises_secret),
        "account": (AccountError, None),
        "not_saved": (LoginNotSavedError, saves_nothing),
    }[failure]
    if failure == "account":
        write(FAILED_COMMAND)
    plugin = Site(act=act)
    with installed(plugin) as logs, pytest.raises(LoginError) as caught:
        login_account("acme", "store2")
    assert type(caught.value) is kind
    assert_no_secret(caught.value)
    assert FRAGMENT not in repr(logs)
    captured = capfd.readouterr()
    assert (captured.out, captured.err) == ("", "")


class ShowsItself(Site):
    """Its ``repr`` holds the credentials a login gave it."""

    site_name = "acme"
    session_name = "acme"

    def __repr__(self) -> str:
        return f"<ShowsItself {self.handed}>"


def test_no_frame_of_the_error_holds_the_plugin() -> None:
    assert_no_secret(failed(ShowsItself(False)))


@pytest.mark.parametrize("step", ["prepare_login", "sign_in"])
@pytest.mark.parametrize(
    ("raised", "reason"),
    [
        (StorageError(f"the store shows {SENTINEL}"), "other"),
        (TimeoutError(f"the store shows {SENTINEL}"), "timeout"),
        (BaseException(f"the store shows {SENTINEL}"), "other"),
    ],
    ids=["store", "timeout", "base"],
)
def test_whatever_fails_around_the_login_is_interrupted(
    step: str, raised: BaseException, reason: str
) -> None:
    with (
        installed(Site()) as logs,
        patch.object(login_api, step, side_effect=raised),
        pytest.raises(LoginInterruptedError) as caught,
    ):
        login_account("acme", "store2")
    error = caught.value
    assert (error.site, error.account) == ("acme", "store2")
    assert (error.reason, error.original_type) == (reason, type(raised).__name__)
    assert "the store shows" in str(error)
    assert_no_secret(error)
    (line,) = events(logs, "login_account_failed")
    assert "the store shows" in line["exception"]
    assert FRAGMENT not in repr(logs)


class Unspeakable(BaseException):
    """Making its text raises what it is given."""

    def __init__(self, raised: BaseException) -> None:
        super().__init__(SENTINEL)
        self.raised = raised

    def __str__(self) -> str:
        raise self.raised

    __repr__ = __str__


class UnspeakableError(Unspeakable, Exception):
    """The same, as an error the login code itself handles."""


@pytest.mark.parametrize("kind", [Unspeakable, UnspeakableError])
@pytest.mark.parametrize("raised", [BaseException, KeyboardInterrupt, SystemExit, ValueError])
def test_an_error_whose_text_raises_is_named_by_its_type(
    kind: type[Unspeakable], raised: type[BaseException]
) -> None:
    error = failed(Site(kind(raised(SENTINEL))))
    assert isinstance(error, LoginInterruptedError)
    assert (error.reason, error.original_type) == ("other", kind.__name__)
    assert kind.__name__ in str(error)
    assert_no_secret(error)


def test_an_exit_whose_code_has_no_text_is_interrupted() -> None:
    error = failed(Site(SystemExit(Unspeakable(KeyboardInterrupt(SENTINEL)))))
    assert isinstance(error, LoginInterruptedError)
    assert str(error).endswith("SystemExit: Unspeakable")
    assert_no_secret(error)


def test_a_log_that_raises_neither_leaks_nor_fails_a_login() -> None:
    class Broken:
        def warning(self, *args: Any, **kwargs: Any) -> None:
            raise OSError("the log is gone")

        exception = warning

    boom = StorageError(f"the store shows {SENTINEL}")
    with patch.object(login_api, "LOG", Broken()):
        assert sign_in(Site(), headless=True) == SLOT
        with patch.object(login_api, "prepare_login", side_effect=boom):
            error = failed(Site())
    assert isinstance(error, LoginInterruptedError)
    assert_no_secret(error)


@pytest.mark.parametrize(
    "error",
    [
        LoginError("m", site="acme", account="store2"),
        AccountError("m", site="acme", account="store2", field="password"),
        LoginRefusedError("m", site="acme", account="store2", reason="r", url="u"),
        LoginInterruptedError(
            "m", site="acme", account="store2", reason="timeout", original_type="T"
        ),
        LoginNotSavedError("m", site="acme", account="store2"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_an_error_survives_a_process_boundary(error: LoginError) -> None:
    copy = pickle.loads(pickle.dumps(error))  # noqa: S301
    assert (type(copy), str(copy), vars(copy)) == (type(error), "m", vars(error))


# What it says, and to whom


def test_nothing_is_printed_and_nothing_is_asked(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def asked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("it asked for a value")

    monkeypatch.setattr(typer, "prompt", asked)
    monkeypatch.setattr(builtins, "input", asked)
    sign_in(Site())
    for act in (refuses, raises_secret, saves_nothing):
        failed(Site(act=act))
    write('[acme.store2]\nusername = "bob"\n')
    failed(Site())
    captured = capfd.readouterr()
    assert (captured.out, captured.err) == ("", "")


@pytest.mark.usefixtures("_fast_login_timings")
@pytest.mark.parametrize("generated", [False, True])
def test_a_browser_log_that_cannot_be_read_prints_nothing(
    generated: bool, capfd: pytest.CaptureFixture[str]
) -> None:
    made = browser("new")
    made.driver.get = MagicMock()
    made.driver.get_log = MagicMock(side_effect=WebDriverException("no such log"))
    made.driver.current_url = "https://acme.example/home"
    opened = MagicMock(return_value=made)
    if generated:
        opened.return_value = MagicMock()
        opened.return_value.__enter__.return_value = made
        opened.return_value.__exit__.return_value = False
    plugin = Generated() if generated else Site(act=lambda credentials: plugin._login_sync())

    with installed(plugin) as logs, patch("graftpunk.BrowserSession", opened):
        assert login_account("acme", "store2") == SLOT

    assert events(logs, "performance_log_collection_failed")
    captured = capfd.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_warnings_from_before_and_after_the_login_are_logged() -> None:
    real = login_run.prepare_login

    def prepare(*args: Any, **kwargs: Any) -> Any:
        said = (login_run.Advisory("info", "a detail"), login_run.Advisory("warn", "a warning"))
        return dataclasses.replace(real(*args, **kwargs), advisories=said)

    with (
        installed(Site(act=saves_nothing)) as logs,
        patch.object(login_api, "prepare_login", prepare),
        pytest.raises(LoginNotSavedError),
    ):
        login_account("acme", "store2")
    lines = events(logs, "login_advisory")
    assert {(line["log_level"], line["site"], line["account"]) for line in lines} == {
        ("warning", "acme", "store2")
    }
    texts = [line["text"] for line in lines]
    assert texts[0] == "a warning"
    assert len(texts) == 2
    assert f"Nothing was written to '{SLOT}'" in texts[1]


class Headless(Site):
    site_name = "acme"
    session_name = "acme"
    seen: Any = "unset"

    def login(self, credentials: dict[str, str], *, headless: bool | None = None) -> Any:
        self.seen = headless
        return super().login(credentials)


@pytest.mark.parametrize("headless", [True, False, None])
def test_headless_reaches_a_login_that_takes_it(headless: bool | None) -> None:
    plugin = Headless()
    with installed(plugin) as logs:
        login_account("acme", "store2", headless=headless)
    assert plugin.seen is headless
    assert events(logs, "login_headless_ignored") == []


@pytest.mark.parametrize(("headless", "lines"), [(True, 1), (False, 1), (None, 0)])
def test_headless_for_a_login_that_does_not_take_it_is_logged(
    headless: bool | None, lines: int
) -> None:
    with installed(Site()) as logs:
        login_account("acme", "store2", headless=headless)
    assert len(events(logs, "login_headless_ignored")) == lines


def test_calls_from_threads_run_one_at_a_time() -> None:
    running, most = 0, 0

    async def slow() -> bool:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.05)
        running -= 1
        return False

    ended: list[str] = []

    def call(account: str) -> None:
        try:
            login_account("acme", account)
        except LoginRefusedError as exc:
            ended.append(exc.account)

    with installed(Site(act=lambda credentials: slow())):
        threads = [threading.Thread(target=call, args=(f"store{n % 2 + 1}",)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
    assert sorted(ended) == ["store1", "store1", "store2", "store2"]
    assert most == 1


# The package


def test_importing_graftpunk_loads_no_login_code() -> None:
    code = (
        "import sys, graftpunk; from graftpunk import login_account, LoginError\n"
        "print(sorted({'graftpunk.login_run', 'graftpunk.login_api', 'graftpunk.accounts', "
        "'nodriver', 'selenium'} & set(sys.modules)))"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"


def run_script(scenario: str) -> str:
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "tests.unit.nested_login_script", scenario],
        cwd=Path(__file__).parents[2],
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


@pytest.mark.parametrize(
    ("scenario", "saved"),
    [
        ("sync", "acme@store1 mysite@store1"),
        ("to_thread", "acme@store1 mysite@store1"),
        ("two_at_once", "acme@store1 mysite@store1 mysite@store2"),
    ],
)
def test_a_login_can_sign_in_to_another_site(scenario: str, saved: str) -> None:
    assert run_script(scenario) == f"{saved} together:"


@pytest.mark.parametrize(
    ("scenario", "saved"),
    [
        ("outlived", "acme@store1 mysite@store1 mysite@store2"),
        ("outlived_inside", "acme@store1 mysite@store1 mysite@store2 othersite@store1"),
        ("outlived_waiting", "acme@store1 mysite@store1 mysite@store2 mysite@store3"),
    ],
)
def test_a_call_that_outlives_its_login_waits_for_others(scenario: str, saved: str) -> None:
    assert run_script(scenario) == f"{saved} together:"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_does_not_wait_for_a_login_of_its_parent() -> None:
    assert run_script("fork") == "mysite@store1 together:"


def test_it_imports_neither_the_command_layer_nor_the_console() -> None:
    names = _imported_names(Path(login_api.__file__), "graftpunk")
    assert not {n for n in names if n.startswith(("graftpunk.cli", "graftpunk.console"))}


@pytest.mark.parametrize(
    "name",
    [
        "login_account",
        "LoginError",
        "AccountError",
        "LoginRefusedError",
        "LoginInterruptedError",
        "LoginNotSavedError",
    ],
)
def test_it_is_exported(name: str) -> None:
    assert name in graftpunk.__all__


def test_a_failed_first_login_saves_nothing() -> None:
    failed(Site(False))
    assert list_sessions() == []
