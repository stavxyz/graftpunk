"""The accounts file: reading it, finding a plugin's block, and one account's details."""

from __future__ import annotations

import os
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from graftpunk import accounts, paths, workstation_env
from graftpunk.accounts import (
    AccountsFile,
    AccountValue,
    account_credentials,
    block_for,
    has_account,
    parse_value,
    read_accounts_file,
)
from graftpunk.exceptions import AccountError, GraftpunkError, LoginError
from graftpunk.plugins import LoginConfig, LoginStep, SitePlugin
from tests.unit.test_login_fields import _imported_names

SENTINEL = "s3nt!nel-pass"


class MySite(SitePlugin):
    site_name = "mysite"
    session_name = "mysite"
    base_url = "https://mysite.example"
    aliases = ("shop",)


class MySiteReports(SitePlugin):
    """Shares the saved session of ``MySite``."""

    site_name = "mysite-reports"
    session_name = "mysite"
    base_url = "https://mysite.example"


class PasswordAndPin(SitePlugin):
    site_name = "mysite"
    session_name = "mysite"
    base_url = "https://mysite.example"
    login_config = LoginConfig(
        steps=[LoginStep(fields={"password": "#w", "pin": "#p"}, submit="#go")], url="/login"
    )


class PinSite(SitePlugin):
    site_name = "mysite"
    session_name = "mysite"
    base_url = "https://mysite.example"
    login_config = LoginConfig(
        steps=[LoginStep(fields={"username": "#u", "pin": "#p"}, submit="#go")], url="/login"
    )


@pytest.fixture(autouse=True)
def installed(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Make exactly the given plugins the installed ones; none to begin with."""

    def install(*plugins: Any) -> None:
        monkeypatch.setattr("graftpunk.plugins.discover_all_plugins", lambda: plugins)

    install()
    return install


@pytest.fixture
def write(isolated_config: Path) -> Callable[..., Path]:
    """Write the default accounts file, private to its owner."""

    def _write(text: str | bytes) -> Path:
        path = isolated_config / "accounts.toml"
        path.write_bytes(text.encode() if isinstance(text, str) else text)
        path.chmod(0o600)
        return path

    return _write


def credentials(label: str = "store2", plugin: Any = None) -> dict[str, str]:
    return account_credentials(plugin or MySite(), label, read_accounts_file())


def stop(call: Callable[[], Any], *, path: Path | None = None) -> AccountError:
    """The ``AccountError`` *call* raises. It names the file, and neither it nor
    anything it leads to holds the sentinel."""
    with pytest.raises(AccountError) as caught:
        call()
    error = caught.value
    assert str(path or paths.accounts_path()) in str(error)
    assert (error.__cause__, error.__context__) == (None, None)
    shown = "".join(traceback.format_exception(error)) + repr(error) + repr(vars(error))
    assert SENTINEL not in shown
    return error


def test_two_accounts_each_give_their_own(write: Callable[..., Path]) -> None:
    path = write(
        '[mysite.store1]\nusername = "alice"\npassword = "one"\n'
        '[mysite.store2]\nusername = "bob"\npassword = "$(printf two)"\n'
        '[other.main]\nusername = "x"\n[empty]\n'
    )
    found = read_accounts_file()
    assert (found.path, found.sites()) == (path, ["mysite", "other"])
    assert credentials("store1") == {"username": "alice", "password": "one"}
    assert credentials("store2") == {"username": "bob", "password": "two"}


def test_the_default_file_missing_is_no_accounts() -> None:
    found = read_accounts_file()
    assert (found.blocks, found.sites(), block_for(MySite(), found)) == ({}, [], None)


def test_a_default_file_that_is_a_broken_link_is_an_error(isolated_config: Path) -> None:
    (isolated_config / "accounts.toml").symlink_to(isolated_config / "gone.toml")
    stop(read_accounts_file)


def test_a_config_directory_that_is_a_broken_link_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    link = tmp_path / "config"
    link.symlink_to(tmp_path / "unmounted")
    monkeypatch.setenv(paths.CONFIG_DIR_ENV, str(link))
    stop(read_accounts_file)

    (tmp_path / "unmounted").mkdir()
    assert read_accounts_file().blocks == {}


@pytest.mark.skipif(os.geteuid() == 0, reason="root can search any directory")
@pytest.mark.parametrize("setup", ["config directory", "link", "named"])
def test_a_directory_that_cannot_be_searched_is_an_error(
    setup: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_config: Path
) -> None:
    closed = tmp_path / "closed"
    closed.mkdir()
    if setup == "config directory":
        monkeypatch.setenv(paths.CONFIG_DIR_ENV, str(closed))
    elif setup == "link":
        (isolated_config / "accounts.toml").symlink_to(closed / "accounts.toml")
    else:
        monkeypatch.setenv(paths.ACCOUNTS_FILE_ENV, str(closed / "accounts.toml"))
    closed.chmod(0)
    try:
        assert "Permission denied" in str(stop(read_accounts_file))
    finally:
        closed.chmod(0o700)


def test_a_named_file_missing_is_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(paths.ACCOUNTS_FILE_ENV, str(tmp_path / "gone.toml"))
    error = stop(read_accounts_file, path=tmp_path / "gone.toml")
    assert "No such file" in str(error)


@pytest.mark.parametrize(
    ("text", "where"),
    [
        (f'[mysite.store1]\npassword = "{SENTINEL}" x\n', "line 2, column 28"),
        (f'[mysite.store1]\npassword = "{SENTINEL}', "the end of the file"),
        (f"[mysite.store1]\n{SENTINEL} = 1\n", "line 2, column 5"),
        (f'[mysite.store1]\na = "{SENTINEL}"\npin = {"9" * 5000}\n', ""),
        (f'[mysite.store1]\na = "{SENTINEL}"\npin = {"[" * 100_000}\n', ""),
    ],
    ids=["after a value", "unfinished", "in a key", "a huge number", "deeply nested"],
)
def test_invalid_toml_names_the_line_and_no_value(
    text: str, where: str, write: Callable[..., Path]
) -> None:
    write(text)
    error = stop(read_accounts_file)
    assert "not valid TOML" in str(error)
    assert where in str(error)


def test_a_byte_order_mark_is_accepted(write: Callable[..., Path]) -> None:
    write(b'\xef\xbb\xbf[mysite.store1]\nusername = "alice"\n')
    assert read_accounts_file().sites() == ["mysite"]


def test_not_utf8_and_not_readable_are_errors(
    write: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    write(f'[mysite.store1]\npassword = "{SENTINEL}'.encode() + b'\xff"\n')
    assert "UTF-8" in str(stop(read_accounts_file))

    monkeypatch.setenv(paths.ACCOUNTS_FILE_ENV, str(tmp_path))
    assert "directory" in str(stop(read_accounts_file, path=tmp_path))


def test_a_descriptor_is_read_to_its_end_without_a_mode_warning(
    monkeypatch: pytest.MonkeyPatch, captured_logs: list[dict[str, Any]]
) -> None:
    reader, writer = os.pipe()
    try:
        os.write(writer, b'[mysite.store1]\nusername = "alice"\npassword = "a"\n')
        os.write(writer, b'[mysite.store2]\nusername = "bob"\npassword = "b"\n')
        os.close(writer)
        monkeypatch.setenv(paths.ACCOUNTS_FILE_ENV, f"/dev/fd/{reader}")
        assert credentials("store2") == {"username": "bob", "password": "b"}
    finally:
        os.close(reader)
    assert not [e for e in captured_logs if e["event"] == "accounts_file_permissive_mode"]


def test_a_pipe_that_gives_nothing_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    reader, writer = os.pipe()
    try:
        os.write(writer, b'[mysite.store1]\nusername = "alice"\n')
        os.close(writer)
        path = Path(f"/dev/fd/{reader}")
        monkeypatch.setenv(paths.ACCOUNTS_FILE_ENV, str(path))
        assert read_accounts_file().sites() == ["mysite"]
        # Used up, as is a pipe from a command that failed before it printed.
        assert "nothing could be read" in str(stop(read_accounts_file, path=path))
    finally:
        os.close(reader)


@pytest.mark.parametrize("start", ["end", "middle"])
def test_a_descriptor_already_read_is_not_an_empty_file(
    start: str, write: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = '[mysite.store2]\nusername = "bob"\n'
    target = write(first + '[other.main]\nusername = "x"\n')
    descriptor = os.open(target, os.O_RDONLY)
    try:
        path = Path(f"/dev/fd/{descriptor}")
        monkeypatch.setenv(paths.ACCOUNTS_FILE_ENV, str(path))
        os.lseek(descriptor, target.stat().st_size if start == "end" else len(first), os.SEEK_SET)
        if sys.platform == "linux":
            # Opening the path there opens the file again, from its start.
            assert read_accounts_file().sites() == ["mysite", "other"]
        else:
            stop(read_accounts_file, path=path)
    finally:
        os.close(descriptor)


@pytest.mark.parametrize("name", ["empty.toml", "/dev/null"])
def test_a_named_file_that_is_empty_is_no_accounts(
    name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "empty.toml").touch(mode=0o600)
    monkeypatch.setenv(paths.ACCOUNTS_FILE_ENV, str(tmp_path / name))
    assert read_accounts_file().blocks == {}


@pytest.mark.parametrize(("mode", "warned"), [(0o644, ["0o644"]), (0o600, [])])
def test_a_regular_file_open_to_others_warns(
    mode: int, warned: list[str], write: Callable[..., Path], captured_logs: list[dict[str, Any]]
) -> None:
    path = write("")
    path.chmod(mode)
    read_accounts_file()
    found = [e for e in captured_logs if e["event"] == "accounts_file_permissive_mode"]
    assert [e["mode"] for e in found] == warned
    assert all(e["path"] == str(path) and e["log_level"] == "warning" for e in found)


def test_an_unknown_name_lists_the_known_ones(write: Callable[..., Path]) -> None:
    write(f'[mysite.store1]\npassword = "{SENTINEL}"\n[mysite.main]\n')
    error = stop(credentials)
    assert "'store2'" in str(error)
    assert "store1, main" in str(error)
    assert (error.site, error.account, error.field) == ("mysite", "store2", None)


def test_a_name_that_is_not_legal_is_called_that(write: Callable[..., Path]) -> None:
    write(f'[mysite.Store2]\npassword = "{SENTINEL}"\n')
    error = stop(credentials)
    assert "'Store2' is not a usable account name" in str(error)
    # Nor is it an account to a caller that did not check the label.
    stop(lambda: credentials("Store2"))


def test_details_written_without_an_account_name(write: Callable[..., Path]) -> None:
    write(f'[mysite]\nusername = "a"\npassword = "{SENTINEL}"\n')
    error = stop(credentials)
    assert "[mysite.store2]" in str(error)
    # The answer "no block" would sign in with the variables.
    stop(lambda: block_for(MySite(), read_accounts_file()))
    assert read_accounts_file().sites() == []


def test_a_site_without_a_block_is_an_error(write: Callable[..., Path]) -> None:
    write('[other.main]\nusername = "a"\n')
    assert block_for(MySite(), read_accounts_file()) is None
    assert "mysite" in str(stop(credentials))


@pytest.mark.parametrize(
    "line", ["", 'password = ""', 'password = "$(exit 9)"', 'password = "$(true)"']
)
def test_a_field_without_a_value_stops_and_names_it(
    line: str, write: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYSITE_PASSWORD", "from-the-variables")
    write(f'[mysite.store2]\nusername = "bob"\n{line}\n')
    error = stop(credentials)
    assert (error.site, error.account, error.field) == ("mysite", "store2", "password")
    assert "password" in str(error)
    assert "store2" in str(error)
    assert "from-the-variables" not in str(error)


@pytest.mark.parametrize(
    ("written", "text", "lines"),
    [
        ('"$(printf secret) "', "$(printf secret) ", 1),
        ('"""\n$(printf secret)\n"""', "$(printf secret)\n", 1),
        ("\"'$(printf secret)'\"", "$(printf secret)", 0),
        ('"$(printf secret)"', "secret", 0),
        ('"plain"', "plain", 0),
    ],
    ids=["space", "newline", "quoted", "command", "plain"],
)
def test_a_text_that_holds_a_command_is_used_as_text_with_a_warning(
    written: str, text: str, lines: int, write: Callable[..., Path]
) -> None:
    write(f'[mysite.store2]\nusername = "bob"\npassword = {written}\n')
    with capture_logs() as logs:
        assert credentials()["password"] == text
    found = [e for e in logs if e["event"] == "account_partial_substitution_unsupported"]
    assert [(e["site"], e["account"], e["field"]) for e in found] == [
        ("mysite", "store2", "password")
    ] * lines
    assert "secret" not in repr(found)


@pytest.mark.parametrize("variable", [None, ""])
def test_a_path_given_as_a_command_is_an_error(
    variable: str | None,
    write: Callable[..., Path],
    isolated_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = write('[mysite.store2]\nusername = "bob"\npassword = "x"\n')
    env = isolated_config / "env"
    env.write_text(f"GRAFTPUNK_ACCOUNTS_FILE=$(echo {path})\n")
    env.chmod(0o600)
    if variable is not None:
        monkeypatch.setenv("GRAFTPUNK_ACCOUNTS_FILE", variable)
    workstation_env._invalidate_cache()
    with pytest.raises(AccountError, match="GRAFTPUNK_ACCOUNTS_FILE .* command"):
        read_accounts_file()

    monkeypatch.setenv("GRAFTPUNK_ACCOUNTS_FILE", str(path))
    assert read_accounts_file().sites() == ["mysite"]


@pytest.mark.parametrize(
    ("label", "text", "found"),
    [
        ("store2", '[mysite.store2]\npassword = "$(touch ran)"\n', True),
        ("store3", '[mysite.store2]\nusername = "bob"\n', False),
        ("store2", '[other.store2]\nusername = "bob"\n', False),
        ("store2", '[shop.store2]\nusername = "bob"\n', False),
        ("store2", "[broken", False),
        ("Store2", '[mysite.Store2]\nusername = "bob"\n', False),
    ],
)
def test_has_account(
    label: str,
    text: str,
    found: bool,
    write: Callable[..., Path],
    installed: Callable[..., None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    plugin = MySite()
    installed(plugin)
    write(text).chmod(0o644)
    with capture_logs() as logs:
        assert has_account(plugin, label) is found
    # The mode is for a login to report: the command that asks here did not use the file.
    assert logs == []
    assert not (tmp_path / "ran").exists()


def test_has_account_leaves_a_pipe_for_the_login(monkeypatch: pytest.MonkeyPatch) -> None:
    read_end, write_end = os.pipe()
    try:
        os.write(write_end, b'[mysite.store2]\nusername = "bob"\n')
        os.close(write_end)
        monkeypatch.setenv("GRAFTPUNK_ACCOUNTS_FILE", f"/dev/fd/{read_end}")
        assert has_account(MySite(), "store2") is False
        assert read_accounts_file().sites() == ["mysite"]
    finally:
        os.close(read_end)


def test_a_failed_command_gives_its_status_and_logs_its_output(
    write: Callable[..., Path], captured_logs: list[dict[str, Any]]
) -> None:
    write(
        '[mysite.store2]\nusername = "bob"\n'
        f'password = "$(echo {SENTINEL}; echo not signed in >&2; exit 9)"\n'
    )
    error = stop(credentials)
    assert "status 9" in str(error)
    assert "not signed in" not in str(error)
    [failure] = [e for e in captured_logs if e["event"] == "account_command_failed"]
    assert (failure["returncode"], failure["stderr"]) == (9, "not signed in")
    assert SENTINEL not in repr(captured_logs)


def test_a_failed_commands_output_is_logged_without_the_other_secrets(
    write: Callable[..., Path], capfd: pytest.CaptureFixture[str]
) -> None:
    write(
        f'[mysite.store2]\nusername = "$(echo cannot use {SENTINEL} >&2; exit 1)"\n'
        f'password = "{SENTINEL}"\n'
    )
    stop(credentials)
    shown = capfd.readouterr().err
    assert "cannot use" in shown
    assert SENTINEL not in shown


def test_what_one_command_printed_is_out_of_the_nexts_error_output(
    write: Callable[..., Path], capfd: pytest.CaptureFixture[str]
) -> None:
    write(
        f'[mysite.store2]\npassword = "$(echo {SENTINEL})"\n'
        f'pin = "$(echo cannot use {SENTINEL} >&2; exit 1)"\n'
    )
    assert stop(lambda: credentials(plugin=PasswordAndPin())).field == "pin"
    shown = capfd.readouterr().err
    assert "cannot use" in shown
    assert SENTINEL not in shown


@pytest.mark.parametrize(
    "command",
    [f"printf '{SENTINEL}\\\\377'", f"echo {SENTINEL}\\u0000"],
    ids=["output that is not text", "a null byte in the command"],
)
def test_a_command_that_gives_no_text_is_a_failed_one(
    command: str, write: Callable[..., Path], captured_logs: list[dict[str, Any]]
) -> None:
    write(f'[mysite.store2]\nusername = "bob"\npassword = "$({command})"\n')
    error = stop(credentials)
    assert error.field == "password"
    [failure] = [e for e in captured_logs if e["event"] == "account_command_failed"]
    assert failure["log_level"] == "error"
    assert SENTINEL not in repr(captured_logs)


@pytest.mark.parametrize("second", ["", "password = 7"])
def test_no_command_runs_when_another_field_is_wrong(
    second: str, tmp_path: Path, write: Callable[..., Path]
) -> None:
    ran = tmp_path / "ran"
    write(f"[mysite.store2]\nusername = \"$(touch '{ran}'; echo bob)\"\n{second}\n")
    assert stop(credentials).field == "password"
    assert not ran.exists()


def test_a_command_runs_at_each_login(tmp_path: Path, write: Callable[..., Path]) -> None:
    source = tmp_path / "password"
    write(f'[mysite.store2]\nusername = "bob"\npassword = "$(cat \'{source}\')"\n')
    for current in ("old", "new"):
        source.write_text(f"{current}\n")
        assert credentials() == {"username": "bob", "password": current}


def test_a_value_that_is_not_text_says_to_quote_it(write: Callable[..., Path]) -> None:
    write('[mysite.store2]\nusername = "bob"\npin = 987654\n')
    error = stop(lambda: credentials(plugin=PinSite()))
    assert error.field == "pin"
    assert "quotes" in str(error)
    assert "987654" not in str(error)


def test_a_key_that_is_not_a_field_is_logged_by_name_alone(
    write: Callable[..., Path], captured_logs: list[dict[str, Any]]
) -> None:
    write(f'[mysite.store2]\nusername = "bob"\npassword = "b"\npasword = "{SENTINEL}"\n')
    assert credentials() == {"username": "bob", "password": "b"}
    [warning] = [e for e in captured_logs if e["event"] == "account_unknown_field"]
    assert (warning["log_level"], warning["field"]) == ("warning", "pasword")
    assert SENTINEL not in repr(captured_logs)


def test_details_beside_the_accounts_are_logged_by_name_alone(
    write: Callable[..., Path], captured_logs: list[dict[str, Any]]
) -> None:
    write(
        f'[mysite]\npassword = "{SENTINEL}"\nregion = "x"\n'
        '[mysite.store1]\n[mysite.store2]\nusername = "bob"\n'
    )
    assert stop(credentials).field == "password"
    warnings = [e for e in captured_logs if e["event"] == "account_unknown_field"]
    assert [(w["account"], w["field"]) for w in warnings] == [("", "password"), ("", "region")]
    assert SENTINEL not in repr(captured_logs)


def test_a_shared_session_uses_the_other_plugins_block(write: Callable[..., Path]) -> None:
    shared = '[mysite.store2]\nusername = "bob"\npassword = "b"\n'
    write(shared + "[mysite-reports]\n")
    reports = MySiteReports()
    assert block_for(reports, read_accounts_file()) == "mysite"
    assert credentials(plugin=reports) == {"username": "bob", "password": "b"}

    write(shared + '[mysite-reports.store2]\nusername = "alice"\npassword = "a"\n')
    assert block_for(reports, read_accounts_file()) == "mysite-reports"
    assert credentials(plugin=reports) == {"username": "alice", "password": "a"}


def test_an_alias_as_a_block_name_gives_the_right_one(
    installed: Callable[..., None], write: Callable[..., Path]
) -> None:
    plugin = MySite()
    installed(plugin)
    # Beside a block of the right name too: its accounts would never be found.
    write(f'[shop.store2]\npassword = "{SENTINEL}"\n[mysite.store1]\nusername = "a"\n')
    error = stop(lambda: block_for(plugin, read_accounts_file()))
    assert "[shop]" in str(error)
    assert "[mysite.<account>]" in str(error)


def test_an_alias_that_is_the_session_name_is_a_block_name(
    installed: Callable[..., None], write: Callable[..., Path]
) -> None:
    class Portal(SitePlugin):
        site_name = "mysite-portal"
        session_name = "portal"
        base_url = "https://mysite.example"
        aliases = ("portal",)

    plugin = Portal()
    installed(plugin)
    write('[portal.store2]\nusername = "bob"\n')
    assert block_for(plugin, read_accounts_file()) == "portal"


def test_an_alias_that_is_another_plugins_site_is_ignored(
    installed: Callable[..., None], write: Callable[..., Path]
) -> None:
    class Shop(SitePlugin):
        site_name = "shop"
        session_name = "shop"
        base_url = "https://shop.example"

    plugin = MySite()
    installed(plugin, Shop())
    write('[shop.store2]\nusername = "x"\n[mysite.store2]\nusername = "bob"\n')
    assert block_for(plugin, read_accounts_file()) == "mysite"


@pytest.mark.parametrize(
    ("text", "value", "command"),
    [
        ("$(x)", "$(x)", "x"),
        ("'$(x)'", "$(x)", None),
        ("'abc'", "'abc'", None),
        (' "p" ', ' "p" ', None),
        ("a$(x)", "a$(x)", None),
        (" $(x)", " $(x)", None),
        ("'", "'", None),
    ],
)
def test_parse_value(text: str, value: str, command: str | None) -> None:
    parsed = parse_value(text)
    assert (parsed.text, parsed.command) == (value, command)


def test_no_repr_holds_a_value() -> None:
    held = {"mysite": {"store1": {"password": SENTINEL}}}
    assert SENTINEL not in repr(AccountsFile(Path("accounts.toml"), held))
    assert SENTINEL not in repr(AccountValue(SENTINEL, SENTINEL))


def test_the_errors_carry_what_they_are_about() -> None:
    assert issubclass(LoginError, GraftpunkError)
    error = AccountError("why", site="mysite", account="store2", field="pin")
    assert str(error) == "why"
    assert (error.site, error.account, error.field) == ("mysite", "store2", "pin")
    bare = AccountError("why")
    assert (bare.site, bare.account, bare.field) == ("", "", None)


def test_it_imports_neither_the_command_layer_nor_the_console() -> None:
    names = _imported_names(Path(accounts.__file__), "graftpunk")
    assert not {n for n in names if n.startswith(("graftpunk.cli", "graftpunk.console"))}
