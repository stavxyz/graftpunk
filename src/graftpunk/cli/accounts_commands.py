"""gp config accounts: list the named accounts in the accounts file, and edit it.

The names come from the user's file, so they are printed with ``typer.echo``, which
reads no markup and wraps nothing, and through :func:`_shown`. No value is ever
printed and no command is run.
"""

from pathlib import Path
from typing import Any

import typer

from graftpunk import console as gp_console
from graftpunk.accounts import (
    AccountsFile,
    BlockUse,
    accounts_file_path,
    accounts_in,
    block_uses,
    ensure_accounts_file,
    is_usable,
    parse_value,
    read_accounts_file,
)
from graftpunk.cli.config_commands import open_in_editor
from graftpunk.exceptions import AccountError
from graftpunk.logging import get_logger

LOG = get_logger(__name__)

accounts_app = typer.Typer(
    name="accounts",
    help="Show and edit the named accounts that --as signs in with.",
    no_args_is_help=True,
)


@accounts_app.command("list")
def list_cmd() -> None:
    """List each site, its accounts, and their fields (never a value)."""
    try:
        accounts = read_accounts_file()
    except AccountError as exc:
        gp_console.error(_shown(str(exc)))
        raise typer.Exit(1) from None
    if not accounts.blocks:
        typer.echo(f"No accounts in {_shown(str(accounts.path))}")
        return
    for line in _lines(accounts):
        typer.echo(line)


@accounts_app.command("path")
def path_cmd() -> None:
    """Print the accounts file's path."""
    typer.echo(str(_path_or_exit()))


@accounts_app.command("edit")
def edit_cmd() -> None:
    """Open the accounts file in $VISUAL, else $EDITOR, else vi."""
    path = _path_or_exit()
    try:
        ensure_accounts_file(path)
        exit_code = open_in_editor(path)
    except (OSError, ValueError) as exc:
        gp_console.error(str(exc))
        raise typer.Exit(1) from exc
    raise typer.Exit(exit_code)


def _path_or_exit() -> Path:
    try:
        return accounts_file_path()
    except AccountError as exc:
        gp_console.error(_shown(str(exc)))
        raise typer.Exit(1) from None


def _lines(accounts: AccountsFile) -> list[str]:
    try:
        uses = block_uses(accounts)
    except Exception as exc:  # noqa: BLE001 - plugin boundary: a property may raise anything
        # Without the plugins no block can be called wrong.
        LOG.warning("accounts_plugins_unavailable", error=str(exc), exc_type=type(exc).__name__)
        uses = {name: BlockUse() for name in accounts.blocks}
    found = {site: accounts_in(block) for site, block in accounts.blocks.items()}
    width = max((len(_shown(name)) for tables in found.values() for name in tables), default=0)
    lines: list[str] = []
    for site, tables in found.items():
        lines.append("  ".join([_shown(site), *_marks(accounts.blocks[site], uses[site])]))
        for name, account in tables.items():
            details = _details(account, uses[site].fields)
            if not is_usable(name):
                details.insert(0, "(not a usable name)")
            details = details or ["(no details)"]
            lines.append("  ".join([f"  {_shown(name):<{width}}", *details]))
    return lines


def _details(account: dict[str, Any], fields: tuple[str, ...]) -> list[str]:
    """Each key of *account*, and what a login that needs *fields* makes of it. With no
    *fields*, nothing is known of that login."""
    details = []
    for key, value in account.items():
        mark = " (not a login field)" if fields and key not in fields else ""
        details.append(f"{_shown(key)} {_kind(value)}{mark}")
    return details + [f"{_shown(name)} [missing]" for name in fields if name not in account]


def _marks(block: Any, use: BlockUse) -> list[str]:
    """What is wrong with *block*, whose name the plugins make *use* of."""
    marks: list[str] = []
    if use.alias_of is not None:
        marks.append(f"(an alias: use {_shown(use.alias_of)})")
    if not isinstance(block, dict):
        return [*marks, "(not a block of accounts)"]
    if not use.known:
        marks.append("(no installed plugin has this name)")
    if use.passed_over_by:
        sites = " and ".join(_shown(site) for site in use.passed_over_by)
        own = "has its own block" if len(use.passed_over_by) == 1 else "have their own blocks"
        marks.append(f"(not used: {sites} {own})")
    found = accounts_in(block)
    if not block:
        marks.append("(no accounts)")
    elif not found:
        marks.append("(details without an account name)")
    elif len(found) < len(block):
        marks.append("(details without an account name are ignored)")
    return marks


def _kind(value: Any) -> str:
    """What a login would make of *value*, without the value."""
    if not isinstance(value, str):
        return "[not text]"
    if not value:
        return "[empty]"
    return "[set]" if parse_value(value).command is None else "[command]"


def _shown(text: str) -> str:
    """*text* with each character that is not printable as its escape, so that it can
    neither drive the terminal nor pass for another line."""
    return (
        "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text) or '""'
    )
