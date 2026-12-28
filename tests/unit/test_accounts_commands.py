"""``gp config accounts``: what the accounts file holds, where it is, and editing it."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from typer.testing import CliRunner

from graftpunk.accounts import ensure_accounts_file
from graftpunk.cli.main import app
from graftpunk.plugins import SitePlugin, discover_all_plugins

SENTINEL = "s3nt!nel-pass"
NO_PLUGIN = "(no installed plugin has this name)"


class MySite(SitePlugin):
    site_name = "mysite"
    session_name = "mysite"
    base_url = "https://mysite.example"
    aliases = ("shop",)


class AcmeReports(SitePlugin):
    """Saves its session, and so finds its accounts, under ``acme``."""

    site_name = "acme-reports"
    session_name = "acme"
    base_url = "https://acme.example"


class BrokenSession(SitePlugin):
    site_name = "broken"
    base_url = "https://acme.example"

    @property
    def session_name(self) -> str:  # type: ignore[override]
        raise RuntimeError("no session name today")


@pytest.fixture(autouse=True)
def installed(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Make exactly the given plugins the installed ones; ``MySite`` to begin with."""

    def install(*plugins: Any) -> None:
        monkeypatch.setattr("graftpunk.plugins.discover_all_plugins", lambda: plugins)

    install(MySite())
    return install


@pytest.fixture
def write(isolated_config: Path) -> Callable[[str], Path]:
    def _write(text: str) -> Path:
        path = isolated_config / "accounts.toml"
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
        return path

    return _write


def run(command: str) -> Result:
    result = CliRunner().invoke(app, ["config", "accounts", command])
    assert result.exception is None or isinstance(result.exception, SystemExit)
    return result


def listed(text: str, write: Callable[[str], Path]) -> list[str]:
    """The lines ``list`` prints for a file holding *text*."""
    write(text)
    result = run("list")
    assert (result.exit_code, result.stderr) == (0, "")
    assert SENTINEL not in result.output
    return result.stdout.splitlines()


def test_list_shows_each_account_and_no_value(write: Callable[[str], Path], tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    write(
        f'[mysite.store1]\nusername = "alice"\npassword = "$(touch {ran}; echo {SENTINEL})"\n'
        f'[other.a]\nusername = "{SENTINEL}"\npin = 123456\n'
    )
    result = run("list")
    assert result.exit_code == 0
    assert result.stdout == (
        "mysite\n"
        "  store1  username [set]  password [command]\n"
        "other  (no installed plugin has this name)\n"
        "  a       username [set]  pin [not text]\n"
    )
    for value in (SENTINEL, "alice", "123456", "touch"):
        assert value not in result.output
    assert not ran.exists()


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("\"'$(printf x)'\"", "[set]"),
        ('"$(printf x) y"', "[set]"),
        ('""', "[empty]"),
        ("true", "[not text]"),
        ("{ a = 's3nt!nel-pass' }", "[not text]"),
    ],
)
def test_the_kind_of_a_value_is_the_one_a_login_sees(
    value: str, shown: str, write: Callable[[str], Path]
) -> None:
    assert listed(f"[mysite.store1]\npassword = {value}\n", write) == [
        "mysite",
        f"  store1  password {shown}",
    ]


def test_an_alias_block_names_the_right_one(write: Callable[[str], Path]) -> None:
    assert listed('[shop.store1]\nusername = "alice"\n', write) == [
        "shop  (an alias: use mysite)",
        "  store1  username [set]",
    ]


def test_a_block_used_through_a_session_name_is_not_marked(
    write: Callable[[str], Path], installed: Callable[..., None]
) -> None:
    installed(AcmeReports())
    assert listed('[acme.store1]\nusername = "alice"\n', write)[0] == "acme"


def test_a_block_that_differs_only_in_case_is_no_plugins(write: Callable[[str], Path]) -> None:
    assert listed('[MySite.store2]\nusername = "bob"\n', write)[0] == f"MySite  {NO_PLUGIN}"


def test_an_unusable_account_name_is_marked(write: Callable[[str], Path]) -> None:
    lines = listed('[mysite.Store2]\nusername = "bob"\n[mysite.a]\npin = "1"\n', write)
    assert lines[1:] == [
        "  Store2  (not a usable name)  username [set]",
        "  a       pin [set]",
    ]


@pytest.mark.parametrize(
    ("text", "lines"),
    [
        (
            f'[mysite]\npassword = "{SENTINEL}"\n',
            ["mysite  (details without an account name)"],
        ),
        (
            f'[mysite]\npassword = "{SENTINEL}"\n[mysite.store1]\npin = "1"\n',
            ["mysite  (details without an account name)", "  store1  pin [set]"],
        ),
        (
            f'[shop]\npassword = "{SENTINEL}"\n',
            ["shop  (an alias: use mysite)  (details without an account name)"],
        ),
        (f'password = "{SENTINEL}"\n', ["password  (not a block of accounts)"]),
        (
            f'[[mysite]]\npassword = "{SENTINEL}"\n',
            ["mysite  (not a block of accounts)"],
        ),
        ("[mysite]\n", ["mysite  (no accounts)"]),
        ("[mysite.store1]\n", ["mysite", "  store1  (no details)"]),
    ],
)
def test_a_misplaced_detail_is_marked_and_never_shown(
    text: str, lines: list[str], write: Callable[[str], Path]
) -> None:
    assert listed(text, write) == lines


def test_names_are_printed_as_they_are_and_controls_as_escapes(
    write: Callable[[str], Path],
) -> None:
    lines = listed(
        '["[red]x[/nope]"."a\\u001b[2J\\nb"]\n"[bold]:smile:\\u202e" = "v"\n'
        '[mysite.""]\npin = "1"\n',
        write,
    )
    assert lines == [
        f"[red]x[/nope]  {NO_PLUGIN}",
        r"  a\x1b[2J\nb  (not a usable name)  [bold]:smile:\u202e [set]",
        "mysite",
        '  ""           (not a usable name)  pin [set]',
    ]


def test_a_plugin_file_that_fails_to_load_does_not_stop_the_list(
    write: Callable[[str], Path], isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (isolated_config / "plugins").mkdir(exist_ok=True)
    (isolated_config / "plugins" / "bad.py").write_text("raise RuntimeError('broken plugin')\n")
    monkeypatch.setattr("graftpunk.plugins.discover_all_plugins", discover_all_plugins)
    discover_all_plugins.cache_clear()
    write('[bad.store1]\npin = "1"\n')
    try:
        result = run("list")
    finally:
        discover_all_plugins.cache_clear()
    assert result.exit_code == 0
    assert result.stdout == f"bad  {NO_PLUGIN}\n  store1  pin [set]\n"


def test_a_plugin_that_cannot_give_its_session_name_does_not_stop_the_list(
    write: Callable[[str], Path], installed: Callable[..., None]
) -> None:
    installed(BrokenSession(), MySite())
    assert listed('[broken.store1]\npin = "1"\n[mysite.store1]\npin = "1"\n', write) == [
        "broken",
        "  store1  pin [set]",
        "mysite",
        "  store1  pin [set]",
    ]


def test_without_a_plugin_table_the_list_claims_nothing_about_plugins(
    write: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail() -> None:
        raise RuntimeError("no plugins today")

    monkeypatch.setattr("graftpunk.plugins.discover_all_plugins", fail)
    write('[other.store1]\npin = "1"\n')
    result = run("list")
    assert result.exit_code == 0
    assert "other\n  store1  pin [set]\n" in result.stdout
    assert NO_PLUGIN not in result.output


@pytest.mark.parametrize("empty", [False, True])
def test_no_file_and_an_empty_one_hold_no_accounts(
    empty: bool, write: Callable[[str], Path], isolated_config: Path
) -> None:
    if empty:
        write("")
    result = run("list")
    assert (result.exit_code, result.stdout) == (
        0,
        f"No accounts in {isolated_config / 'accounts.toml'}\n",
    )


def test_a_file_that_is_not_toml_exits_1_with_the_line(write: Callable[[str], Path]) -> None:
    write(f"[mysite.store1]\npassword = {SENTINEL}\n")
    result = run("list")
    assert (result.exit_code, result.stdout) == (1, "")
    assert "not valid TOML: the problem is at line 2" in " ".join(result.stderr.split())
    assert SENTINEL not in result.output


def test_a_named_file_that_does_not_exist_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GRAFTPUNK_ACCOUNTS_FILE", str(tmp_path / "gone.toml"))
    result = run("list")
    assert (result.exit_code, result.stdout) == (1, "")
    assert "gone.toml" in result.stderr


def test_path_is_the_one_in_use(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_config: Path
) -> None:
    assert run("path").stdout == f"{isolated_config / 'accounts.toml'}\n"
    monkeypatch.setenv("GRAFTPUNK_ACCOUNTS_FILE", str(tmp_path / "mine.toml"))
    assert run("path").stdout == f"{tmp_path / 'mine.toml'}\n"


@pytest.fixture
def editor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[str], None]:
    """Make the editor a program running *code*, with the file's path as ``path``."""

    def _editor(code: str) -> None:
        script = tmp_path / "editor.py"
        script.write_text(f"import os, sys\npath = sys.argv[1]\n{code}\n")
        monkeypatch.setenv("VISUAL", f"'{sys.executable}' '{script}'")

    return _editor


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_edit_creates_a_private_file_and_returns_the_editors_status(
    editor: Callable[[str], None], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "new" / "dir" / "accounts.toml"
    monkeypatch.setenv("GRAFTPUNK_ACCOUNTS_FILE", str(path))
    editor("sys.exit(7 if os.stat(path).st_mode & 0o777 == 0o600 else 1)")
    assert run("edit").exit_code == 7
    assert (path.read_bytes(), mode(path)) == (b"", 0o600)


def test_edit_makes_a_replaced_file_private_again(
    editor: Callable[[str], None], write: Callable[[str], Path]
) -> None:
    path = write("[mysite.store1]\n")
    editor(
        "open(path + '~', 'w').write(open(path).read() + 'pin = \"1\"')\n"
        "os.chmod(path + '~', 0o644)\nos.replace(path + '~', path)"
    )
    assert run("edit").exit_code == 0
    assert (path.read_text(), mode(path)) == ('[mysite.store1]\npin = "1"', 0o600)


def test_edit_without_the_editor_exits_1_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VISUAL", "definitely-not-a-real-editor-binary")
    result = run("edit")
    assert result.exit_code == 1
    assert "definitely-not-a-real-editor-binary" in result.stderr


def test_edit_where_no_file_can_be_made_exits_1_with_the_reason(
    editor: Callable[[str], None], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("GRAFTPUNK_ACCOUNTS_FILE", str(tmp_path / "file" / "accounts.toml"))
    ran = tmp_path / "ran"
    editor(f"open({str(ran)!r}, 'w')")
    result = run("edit")
    assert result.exit_code == 1
    assert str(tmp_path / "file") in result.stderr.replace("\n", "")
    assert not ran.exists()


def test_ensure_accounts_file_leaves_a_present_one_alone(tmp_path: Path) -> None:
    path = tmp_path / "accounts.toml"
    path.write_text("[mysite.store1]\n")
    path.chmod(0o640)
    ensure_accounts_file(path)
    assert (path.read_text(), mode(path)) == ("[mysite.store1]\n", 0o640)


def test_ensure_accounts_file_makes_the_file_a_link_names(tmp_path: Path) -> None:
    """A link to nowhere is an unreadable accounts file, so leaving it would let the
    editor make the file with the mode of any other."""
    link = tmp_path / "accounts.toml"
    link.symlink_to(tmp_path / "kept-elsewhere.toml")
    ensure_accounts_file(link)
    assert link.is_symlink()
    assert mode(tmp_path / "kept-elsewhere.toml") == 0o600


def test_ensure_accounts_file_is_private_whatever_the_umask(tmp_path: Path) -> None:
    before = os.umask(0)
    try:
        ensure_accounts_file(tmp_path / "accounts.toml")
    finally:
        os.umask(before)
    assert mode(tmp_path / "accounts.toml") == 0o600
