"""``graftpunk.login_account`` signs a program in to a named account."""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import dataclasses
import pickle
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
from selenium.common.exceptions import NoSuchElementException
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
from graftpunk.cache import get_session_metadata, list_sessions, load_session_for_api
from graftpunk.cli.plugin_commands import register_plugin_commands
from graftpunk.exceptions import PluginError, StorageError
from graftpunk.plugins import CommandContext, LoginConfig, LoginStep, SitePlugin, command
from graftpunk.plugins.login_settle import note_login_failure, note_login_url
from tests.unit.login_doubles import Acme, browser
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
    with pytest.raises(LoginError) as caught:
        sign_in(plugin, account)
    return caught.value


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
    odd = RuntimeError(f"it held {SENTINEL}")
    with patch.object(login_api, "read_accounts_file", side_effect=odd):
        error = failed(Site())
    assert type(error) is AccountError
    assert "RuntimeError" in str(error)
    assert_no_secret(error)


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


@pytest.mark.parametrize("fails_at", [0, 1], ids=["before", "after"])
def test_an_unreadable_store_says_it_could_not_confirm(fails_at: int) -> None:
    """A store read only after the login cannot tell its session from an earlier one."""
    sign_in(Site(sid="good"))
    metadata = get_session_metadata(SLOT)
    reads: list[Any] = [metadata, metadata]
    reads[fails_at] = StorageError("the store went away")
    with patch.object(login_run, "get_session_metadata", side_effect=reads):
        error = failed(Site(act=saves_nothing))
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
    [(3, "SystemExit: 3"), (None, "SystemExit"), (f"bad {SENTINEL}", "SystemExit: bad")],
    ids=["number", "none", "text"],
)
def test_sys_exit_in_a_login_does_not_end_the_program(code: Any, text: str) -> None:
    error = failed(Site(SystemExit(code)))
    assert isinstance(error, LoginInterruptedError)
    assert (error.reason, error.original_type) == ("other", "SystemExit")
    assert text in str(error)
    assert "None" not in str(error)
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
def test_a_plugin_that_cannot_be_read_is_a_plugin_error(attribute: str, tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    write(f'[acme.store2]\nusername = "bob"\npassword = "$(echo x >> \'{ran}\'; echo two)"\n')
    plugin = Site()

    def broken(self: Any) -> Any:
        raise KeyError("not configured")

    # On a class of its own, after it was built: only reading it later raises.
    plugin.__class__ = type("Broken", (Site,), {"aliases": ()})
    setattr(type(plugin), attribute, property(broken))
    with installed(plugin), pytest.raises(PluginError, match="not configured"):
        login_account("acme", "store2")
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
