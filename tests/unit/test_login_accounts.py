"""``gp <site> login --as <name>`` signs in with that account of the accounts file."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import typer
from structlog.testing import capture_logs
from typer.testing import CliRunner

from graftpunk import paths
from graftpunk.cache import get_session_metadata, list_sessions, load_session_for_api
from graftpunk.cli.plugin_commands import register_plugin_commands
from graftpunk.plugins import LoginConfig, LoginStep, SitePlugin
from tests.unit.login_doubles import Acme, browser

SENTINEL = "s3nt!nel-pass"
FROM_VARIABLES = {"username": "alice", "password": "from-variable"}
VARIABLES = {"ACME_USERNAME": "alice", "ACME_PASSWORD": "from-variable"}
ACCOUNTS = """
[acme.store1]
username = "alice"
password = "one"

[acme.store2]
username = "bob"
password = "$(printf two)"
"""
OTHER_SITE = '[othersite.store2]\nusername = "bob"\npassword = "two"\n'
NOTICE = (
    "The accounts file has no accounts for acme (it has {}), so this login uses the "
    "variables, and --as only names the session."
)

UNKNOWN_NAME = f'[acme.store1]\nusername = "bob"\npassword = "{SENTINEL}"\n'
MISSING_FIELD = '[acme.store2]\nusername = "bob"\n'
MISSING_IDENTIFIER = f'[acme.store2]\npassword = "{SENTINEL}"\n'
FAILED_COMMAND = f'[acme.store2]\nusername = "bob"\npassword = "$(printf \'{SENTINEL}\'; exit 3)"\n'
NOT_TEXT = '[acme.store2]\nusername = "bob"\npassword = 90210\n'
BROKEN_TOML = f'[acme.store2\npassword = "{SENTINEL}"\n'
ALIAS_BLOCK = f'[shop.store2]\nusername = "bob"\npassword = "{SENTINEL}"\n'
NO_ACCOUNT_NAME = f'[acme]\nusername = "bob"\npassword = "{SENTINEL}"\n'


class Recording(Acme):
    """An ``Acme`` that keeps what each login was handed."""

    # Written again: a plugin class without its own names has no aliases.
    site_name = "acme"
    session_name = "acme"
    aliases = ("shop",)

    def __init__(self, sid: str = "new", outcome: Any = True) -> None:
        super().__init__(sid, outcome)
        self.handed: list[dict[str, str]] = []

    def login(self, credentials: dict[str, str]) -> Any:
        self.handed.append(dict(credentials))
        return super().login(credentials)


class Generated(SitePlugin):
    """Its login is generated from ``login_config``, so it needs the browser packages."""

    site_name = "acme"
    session_name = "acme"
    base_url = "https://acme.example"
    login_config = LoginConfig(
        steps=[LoginStep(fields={"username": "#u", "password": "#p"}, submit="#go")], url="/login"
    )
    sid = "new"


@pytest.fixture
def write(isolated_config: Path) -> Callable[[str], Path]:
    """Write the default accounts file, private to its owner."""

    def _write(text: str) -> Path:
        path = isolated_config / "accounts.toml"
        path.write_text(text)
        path.chmod(0o600)
        return path

    return _write


@dataclass(frozen=True)
class Ran:
    """What one ``gp`` run printed, its log lines apart, and how it ended."""

    exit_code: int
    output: str
    logs: list[Any]


def login(plugin: Recording | Generated, *options: str, env: dict[str, str] | None = None) -> Ran:
    """Run ``gp acme login`` with *options*. A prompt ends it with status 1."""
    app = typer.Typer()
    page = AsyncMock(return_value=SimpleNamespace(live=False, url=""))
    with (
        patch("graftpunk.cli.plugin_commands.discover_all_plugins", return_value=(plugin,)),
        patch("graftpunk.plugins.discover_all_plugins", return_value=(plugin,)),
        patch("graftpunk.BrowserSession", return_value=browser(plugin.sid)),
        patch("graftpunk.plugins.login_settle.page_url_nodriver", page),
        patch("typer.prompt", side_effect=AssertionError("gp asked for a value")),
        capture_logs() as logs,
    ):
        register_plugin_commands(app, notify_errors=False)
        result = CliRunner().invoke(
            app, ["acme", "login", *options], env=VARIABLES if env is None else env
        )
    return Ran(result.exit_code, result.output, logs)


def stored(name: str) -> tuple[str | None, Any]:
    """The cookie that tells one saved session from another, and when it was written."""
    metadata = get_session_metadata(name)
    assert metadata is not None
    return load_session_for_api(name).cookies.get("sid"), metadata["modified_at"]


def said(result: Ran) -> str:
    """The output on one line, since the console wraps."""
    return " ".join(result.output.split())


@pytest.mark.parametrize("env", [{}, VARIABLES], ids=["no-variables", "both-set"])
def test_the_account_signs_in_and_names_the_session(
    env: dict[str, str], write: Callable[[str], Path]
) -> None:
    write(ACCOUNTS)
    plugin = Recording()
    result = login(plugin, "--as", "store2", env=env)
    assert result.exit_code == 0, result.output
    assert plugin.handed == [{"username": "bob", "password": "two"}]
    assert list_sessions() == ["acme@store2"]
    metadata = get_session_metadata("acme@store2")
    assert metadata is not None
    assert metadata["account_identifier"] == "bob"
    assert "accounts file" not in said(result)


@pytest.mark.parametrize(
    ("contents", "field"),
    [(MISSING_FIELD, "password"), (MISSING_IDENTIFIER, "username")],
    ids=["password", "username"],
)
def test_the_variables_never_fill_in_for_an_account(
    contents: str, field: str, write: Callable[[str], Path]
) -> None:
    path = write(contents)
    plugin = Recording()
    result = login(plugin, "--as", "store2")
    assert (result.exit_code, plugin.handed) == (2, [])
    assert f"The {field} of [acme.store2] in the accounts file {path} is missing." in said(result)


@pytest.mark.parametrize(
    "contents",
    [BROKEN_TOML, NO_ACCOUNT_NAME, ALIAS_BLOCK, ACCOUNTS],
    ids=["broken", "no-account-name", "alias", "good"],
)
def test_no_as_never_opens_the_file(contents: str, write: Callable[[str], Path]) -> None:
    path = write(contents)
    # Opening it for a login would warn about this.
    path.chmod(0o644)
    plugin = Recording()
    result = login(plugin)
    assert result.exit_code == 0, result.output
    assert plugin.handed == [FROM_VARIABLES]
    assert "accounts_file_permissive_mode" not in [entry["event"] for entry in result.logs]
    assert result.output == (
        "  \u2713 Logged in to acme (session cached)\n  Session name: acme@alice\n"
    )


def test_as_with_no_file_is_as_today() -> None:
    plugin = Recording()
    result = login(plugin, "--as", "store2")
    assert result.exit_code == 0, result.output
    assert plugin.handed == [FROM_VARIABLES]
    assert result.output == (
        "  \u2713 Logged in to acme (session cached)\n  Session name: acme@store2\n"
    )


@pytest.mark.parametrize(
    ("contents", "sites"),
    [
        (OTHER_SITE, "othersite"),
        (OTHER_SITE + ACCOUNTS.replace("acme", "mysite"), "othersite, mysite"),
        (ACCOUNTS.replace("acme", "Acme"), "Acme"),
    ],
    ids=["one", "two", "another-case"],
)
def test_as_with_only_other_sites_says_so_and_goes_on(
    contents: str, sites: str, write: Callable[[str], Path]
) -> None:
    write(contents)
    plugin = Recording()
    result = login(plugin, "--as", "store2")
    assert result.exit_code == 0, result.output
    assert plugin.handed == [FROM_VARIABLES]
    assert list_sessions() == ["acme@store2"]
    assert said(result).startswith(NOTICE.format(sites))


def test_the_notice_comes_before_the_prompts(write: Callable[[str], Path]) -> None:
    write(OTHER_SITE)
    shown = said(login(Recording(), "--as", "store2", env={}))
    assert 0 <= shown.index(NOTICE.format("othersite")) < shown.index("ACME_USERNAME has no value")


@pytest.mark.parametrize(
    "contents",
    [
        UNKNOWN_NAME,
        MISSING_FIELD,
        FAILED_COMMAND,
        NOT_TEXT,
        BROKEN_TOML,
        ALIAS_BLOCK,
        NO_ACCOUNT_NAME,
    ],
    ids=[
        "unknown-name",
        "missing-field",
        "failed-command",
        "not-text",
        "broken-toml",
        "alias",
        "no-account-name",
    ],
)
def test_a_stop_exits_2_before_anything_starts(contents: str, write: Callable[[str], Path]) -> None:
    assert login(Recording("good"), "--as", "store2").exit_code == 0
    before = stored("acme@store2")
    path = write(contents)
    plugin = Recording("bad")
    result = login(plugin, "--as", "store2")
    assert result.exit_code == 2, result.output
    assert plugin.handed == []
    assert stored("acme@store2") == before
    assert before[0] == "good"
    assert result.output.startswith("  \u2717 ")
    assert str(path) in said(result)
    for secret in (SENTINEL, "90210", "from-variable"):
        assert secret not in result.output + repr(result.logs)


def test_a_named_file_that_does_not_exist_is_a_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(paths.ACCOUNTS_FILE_ENV, str(tmp_path / "gone.toml"))
    plugin = Recording()
    result = login(plugin, "--as", "store2")
    assert (result.exit_code, plugin.handed) == (2, [])
    assert login(plugin).exit_code == 0


def test_a_bad_name_is_reported_before_the_file(write: Callable[[str], Path]) -> None:
    write(BROKEN_TOML)
    result = login(Recording(), "--as", "Store2")
    assert result.exit_code == 2
    assert "Store2" in result.output
    assert "accounts file" not in said(result)


@pytest.mark.parametrize(
    "contents",
    [ACCOUNTS, ACCOUNTS + '[acme.""]\nusername = "bob"\n'],
    ids=["named", "one-without-a-name"],
)
def test_an_empty_name_is_not_an_account(contents: str, write: Callable[[str], Path]) -> None:
    """``--as "$STORE"`` with STORE unset must not sign in as whoever the variables name."""
    write(contents)
    plugin = Recording()
    result = login(plugin, "--as", "")
    assert (result.exit_code, plugin.handed) == (2, [])
    assert "has no account '' for acme. It has: store1, store2." in said(result)


def test_an_empty_name_stops_for_a_file_that_cannot_be_read(
    write: Callable[[str], Path],
) -> None:
    write(BROKEN_TOML)
    plugin = Recording()
    result = login(plugin, "--as", "")
    assert (result.exit_code, plugin.handed) == (2, [])
    assert "is not valid TOML" in said(result)


@pytest.mark.parametrize("contents", [None, OTHER_SITE], ids=["no-file", "other-sites"])
def test_an_empty_name_is_as_today_without_accounts(
    contents: str | None, write: Callable[[str], Path]
) -> None:
    if contents is not None:
        write(contents)
    plugin = Recording()
    result = login(plugin, "--as", "")
    assert result.exit_code == 0, result.output
    assert plugin.handed == [FROM_VARIABLES]
    assert result.output == (
        "  \u2713 Logged in to acme (session cached)\n  Session name: acme@alice\n"
    )


def test_a_missing_browser_package_is_reported_before_a_command_runs(
    write: Callable[[str], Path], tmp_path: Path
) -> None:
    ran = tmp_path / "ran"
    path = write(f'[acme.store2]\nusername = "bob"\npassword = "$(echo x >> \'{ran}\')"\n')
    # Reading the file would warn about this.
    path.chmod(0o644)
    with patch("graftpunk._distribution.absent_browser_module", return_value="nodriver"):
        result = login(Generated(), "--as", "store2")
    assert result.exit_code == 1
    assert "no module named 'nodriver'" in said(result)
    assert not ran.exists()
    assert "accounts_file_permissive_mode" not in [entry["event"] for entry in result.logs]


def test_each_login_runs_the_commands_once(write: Callable[[str], Path], tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    write(f'[acme.store2]\nusername = "bob"\npassword = "$(echo x >> \'{ran}\'; printf two)"\n')
    for times in (1, 2):
        assert login(Recording(), "--as", "store2").exit_code == 0
        assert ran.read_text().count("x") == times


def test_a_descriptor_is_enough_for_a_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """It can be read only once."""
    reader, writer = os.pipe()
    try:
        os.write(writer, ACCOUNTS.encode())
        os.close(writer)
        monkeypatch.setenv(paths.ACCOUNTS_FILE_ENV, f"/dev/fd/{reader}")
        plugin = Recording()
        result = login(plugin, "--as", "store2")
    finally:
        os.close(reader)
    assert result.exit_code == 0, result.output
    assert plugin.handed == [{"username": "bob", "password": "two"}]


def test_a_refused_account_exits_1(write: Callable[[str], Path]) -> None:
    write(ACCOUNTS)
    plugin = Recording(outcome=False)
    result = login(plugin, "--as", "store2")
    assert result.exit_code == 1
    assert plugin.handed == [{"username": "bob", "password": "two"}]
    assert "Login did not complete for acme" in said(result)
    assert list_sessions() == []


def test_help_names_the_accounts_file() -> None:
    result = login(Recording(), "--help", env={"COLUMNS": "400"})
    assert result.exit_code == 0
    assert (
        "Account to sign in as: its details come from the accounts file (gp config accounts "
        "path) when the site has any there. Also names the saved session (default: derived "
        "from the login identifier)." in said(result)
    )
