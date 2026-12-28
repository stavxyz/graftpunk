"""The accounts file: the sign-in details of each named account of a site.

::

    [mysite.store1]
    username = "alice@example.com"
    password = "$(your-secret-tool read mysite/store1)"

The file is read, and an account's commands are run, once for each login: nothing
here is remembered between two calls. No error, log line, or ``repr`` made here
holds a value from the file, and an error holds no output of a command. The log
does hold a failed command's error output, without the account's known secrets.

An :class:`~graftpunk.exceptions.AccountError` is raised after the handler that
found the problem has ended, never inside it: the original error can hold the
document or a command's output, and would stay on the new one as its context.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from graftpunk import paths, plugins, workstation_env
from graftpunk.command_values import command_in, run_command
from graftpunk.exceptions import AccountError
from graftpunk.logging import get_logger, log_secrets
from graftpunk.observe.run import Redaction
from graftpunk.plugins.cli_plugin import CLIPluginProtocol, has_declarative_login
from graftpunk.plugins.login_fields import has_login_method, resolve_login_fields
from graftpunk.plugins.names import PluginNames, declared_aliases, plugin_names, session_base
from graftpunk.session_identity import validate_account_label

LOG = get_logger(__name__)

# The end of tomllib's message. What comes before it can quote the document.
_TOML_POSITION_RE = re.compile(r"\(at (line \d+, column \d+|end of document)\)\Z")


@dataclass(frozen=True)
class AccountValue:
    """One value of an account: the text to use, or the command that prints it."""

    text: str = field(repr=False)
    command: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AccountsFile:
    """What the accounts file held when it was read.

    Attributes:
        path: Where it was read from, or would have been.
        blocks: The document: a table for each site, holding a table for each account.
    """

    path: Path
    blocks: dict[str, Any] = field(repr=False)

    def sites(self) -> list[str]:
        """The names of the blocks that hold at least one account."""
        return [name for name, block in self.blocks.items() if accounts_in(block)]


def accounts_in(block: Any) -> dict[str, dict[str, Any]]:
    """The tables in *block*, whether or not their names are usable ones."""
    if not isinstance(block, dict):
        return {}
    return {name: table for name, table in block.items() if isinstance(table, dict)}


def is_usable(name: str) -> bool:
    """Whether *name* can be the name of an account."""
    try:
        validate_account_label(name)
    except ValueError:
        return False
    return True


def parse_value(text: str) -> AccountValue:
    """Tell a command from a text value.

    A value that is wholly ``$(...)`` is a command. Single quotes are taken off
    only when what they hold is wholly ``$(...)``, which is how such a text is
    written. Any other value is kept exactly as it is.
    """
    command = command_in(text)
    if command is not None:
        return AccountValue(text, command)
    if len(text) > 1 and text[0] == text[-1] == "'" and command_in(text[1:-1]) is not None:
        return AccountValue(text[1:-1])
    return AccountValue(text)


def accounts_file_path() -> Path:
    """The path of the accounts file (:func:`graftpunk.paths.accounts_path`).

    Raises:
        AccountError: The path is a ``$(...)`` command in the workstation env file.
            None is run for this setting, and to go on with the default file would
            sign in with other details than the ones in the file that was meant.
    """
    name = paths.ACCOUNTS_FILE_ENV
    try:
        commands = workstation_env.load().command_entry_names()
    except OSError:
        # A directory that cannot be searched: reading the file in it says so.
        commands = set()
    if name in commands and not os.environ.get(name):
        raise AccountError(
            f"{name} is a $(...) command in {paths.workstation_env_path()}, and none is run "
            "for this setting. Set it to the path itself."
        )
    return paths.accounts_path()


def read_accounts_file(*, warn_mode: bool = True) -> AccountsFile:
    """Read the accounts file (:func:`accounts_file_path`).

    The path is opened once and read to its end, so it can name a descriptor. A
    regular file that others can open logs ``accounts_file_permissive_mode``, unless
    *warn_mode* is False. The default file not existing is no accounts, and so is an
    empty file.

    Raises:
        AccountError: The file cannot be read, is not UTF-8, or is not valid TOML;
            ``GRAFTPUNK_ACCOUNTS_FILE`` names one that does not exist; or a
            descriptor gives nothing or less than its whole file.
            :func:`accounts_file_path` raises it too.
    """
    path = accounts_file_path()
    data, problem = _read(path, warn_mode=warn_mode)
    if problem:
        raise AccountError(f"Cannot read the accounts file {path}: {problem}.")
    if data is None:
        return AccountsFile(path, {})
    blocks, problem = _parse(data)
    if problem:
        raise AccountError(f"The accounts file {path} is {problem}.")
    return AccountsFile(path, blocks)


def _read(path: Path, *, warn_mode: bool) -> tuple[bytes | None, str]:
    """The bytes of *path*, or None and why not. No reason when it may be absent."""
    try:
        with path.open("rb") as handle:
            status = os.fstat(handle.fileno())
            data = handle.read()
    except OSError as exc:
        named = bool(os.environ.get(paths.ACCOUNTS_FILE_ENV))
        if isinstance(exc, FileNotFoundError) and not named and not _is_lost(path):
            return None, ""
        return None, exc.strerror or type(exc).__name__
    mode = status.st_mode
    # Taking what is left of a source already read for the whole file would hide its
    # accounts. A character device is exempt: /dev/null is a way to say there are none.
    if stat.S_ISREG(mode):
        if len(data) < status.st_size:
            return None, "it was not read from its start, as with a descriptor used before"
    elif not data and not stat.S_ISCHR(mode):
        return None, "nothing could be read from it, as when it was read before"
    if warn_mode and stat.S_ISREG(mode) and mode & 0o077:
        LOG.warning(
            "accounts_file_permissive_mode",
            path=str(path),
            mode=oct(stat.S_IMODE(mode)),
            hint="expected 0600 file permissions",
        )
    return data, ""


def _is_lost(path: Path) -> bool:
    """Whether *path*, which was not found, or its directory is a link to nowhere.

    Somebody made such a link to hold accounts, so there may be some. There may be
    too when the links cannot be looked at.
    """
    try:
        return any(link.is_symlink() and not link.exists() for link in (path, path.parent))
    except OSError:
        return True


def _parse(data: bytes) -> tuple[dict[str, Any], str]:
    """The document in *data*, or an empty one and what is wrong with it."""
    try:
        return tomllib.loads(data.decode("utf-8-sig")), ""
    except UnicodeDecodeError:
        return {}, "not UTF-8 text"
    except (ValueError, RecursionError) as exc:
        # tomllib lets int()'s ValueError and a RecursionError through as they
        # are, and those give no position.
        position = _TOML_POSITION_RE.search(str(exc))
        if position is None:
            return {}, "not valid TOML"
        where = position.group(1).replace("end of document", "the end of the file")
        return {}, f"not valid TOML: the problem is at {where}"


def ensure_accounts_file(path: Path) -> None:
    """Create *path*, empty and private to its owner, and its parents.

    A file that exists is left as it is. When *path* is a link to a file that does
    not exist, that file is created.

    Raises:
        OSError: The file cannot be created, or *path* is a directory.
    """
    if path.is_dir():
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(path))
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))


def _own_blocks(plugin: CLIPluginProtocol) -> list[str]:
    """The names a block of *plugin* can have, in the order a login tries them."""
    return [name for name in dict.fromkeys((plugin.site_name, session_base(plugin))) if name]


def _alias_owner(name: str, names: PluginNames[CLIPluginProtocol]) -> CLIPluginProtocol | None:
    """The plugin that *name* is an alias of, unless it can name that plugin's block."""
    owner = names.resolve(name)
    return owner if owner is not None and name not in _own_blocks(owner) else None


def _selected_block(plugin: CLIPluginProtocol, accounts: AccountsFile) -> str | None:
    """The first of *plugin*'s own blocks that holds anything, or None."""
    for name in _own_blocks(plugin):
        if accounts.blocks.get(name) not in (None, {}):
            return name
    return None


@dataclass(frozen=True)
class BlockUse:
    """What the installed plugins make of a block's name.

    Attributes:
        known: Whether it is a plugin's ``site_name``, ``session_name``, or alias.
        alias_of: The ``site_name`` to use instead, when it is an alias.
        passed_over_by: Each plugin that could use the block through its
            ``session_name`` and has one of its own, when no plugin uses the block.
        fields: The login fields of the plugins that use the block. Empty when none
            does, or when they cannot be read.
    """

    known: bool = True
    alias_of: str | None = None
    passed_over_by: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()


def _fields_of_login(plugin: CLIPluginProtocol) -> tuple[str, ...]:
    """The login fields of *plugin*, or none when it has no login or cannot say."""
    try:
        if has_login_method(plugin) or has_declarative_login(plugin):
            return tuple(resolve_login_fields(plugin))
    except Exception:  # noqa: BLE001, S110 - plugin boundary: a property may raise anything
        pass
    return ()


def block_uses(accounts: AccountsFile) -> dict[str, BlockUse]:
    """What the installed plugins make of the name of each block of *accounts*."""
    installed = plugins.discover_all_plugins()
    names = plugin_names(installed)
    uses: dict[str, BlockUse] = {}
    for name in accounts.blocks:
        sharing = [plugin for plugin in installed if name in _own_blocks(plugin)]
        if not sharing:
            owner = _alias_owner(name, names)
            uses[name] = BlockUse(owner is not None, owner.site_name if owner else None)
            continue
        passed_over = all(
            name != plugin.site_name and _selected_block(plugin, accounts) not in (None, name)
            for plugin in sharing
        )
        sites = dict.fromkeys(plugin.site_name for plugin in sharing)
        users = [plugin for plugin in sharing if _selected_block(plugin, accounts) == name]
        fields = dict.fromkeys(field for plugin in users for field in _fields_of_login(plugin))
        uses[name] = BlockUse(
            passed_over_by=tuple(sites) if passed_over else (), fields=tuple(fields)
        )
    return uses


def block_for(plugin: CLIPluginProtocol, accounts: AccountsFile) -> str | None:
    """The name of the block that holds *plugin*'s accounts, or None.

    That is its ``site_name``, then its ``session_name``, whichever first has an
    account, so two plugins that share one saved session can share accounts.

    Raises:
        AccountError: A block is named for an alias of *plugin*, or one of its own
            blocks holds details but no account. Going on without the block would
            sign in with other details than the ones in the file.
    """
    site = plugin.site_name
    names = plugin_names(plugins.discover_all_plugins())
    for name in accounts.blocks:
        if _alias_owner(name, names) is plugin:
            raise AccountError(
                f"In the accounts file {accounts.path}, [{name}] is named for an alias of "
                f"{site}. Name each account [{site}.<account>].",
                site=site,
            )
    selected = _selected_block(plugin, accounts)
    if selected is not None and not accounts_in(accounts.blocks[selected]):
        raise AccountError(
            f"In the accounts file {accounts.path}, [{selected}] holds details without an "
            f"account name. Write them under [{selected}.<account>], such as "
            f"[{selected}.store2].",
            site=site,
        )
    return selected


def has_account(plugin: CLIPluginProtocol, label: str) -> bool:
    """Whether the accounts file has an account *label* for *plugin*.

    No command is run. A file that cannot be read has none, and neither has one that
    reading here would use up for a login. The file's mode is not reported: whoever
    asks here may not have used the file.
    """
    if not is_usable(label) or _is_used_up_by_reading(paths.accounts_path()):
        return False
    try:
        accounts = read_accounts_file(warn_mode=False)
        block = block_for(plugin, accounts)
    except AccountError:
        return False
    return block is not None and label in accounts_in(accounts.blocks[block])


def account_credentials(
    plugin: CLIPluginProtocol, label: str, accounts: AccountsFile
) -> dict[str, str]:
    """The login fields of *plugin*'s account *label*, its commands run.

    Every field is checked before any command runs, and they all come from the
    account: nothing is taken from the variables. A key that is not a login field
    logs ``account_unknown_field``, as does a detail beside the site's accounts, with
    an empty ``account``. A text that holds ``$(`` and was not quoted as one logs
    ``account_partial_substitution_unsupported``: it may be a command with a stray
    space or newline.

    Raises:
        AccountError: There is no such account, or one of its fields is missing,
            empty, or not text, or has a command that fails or prints nothing.
            :func:`block_for` raises it too.
    """
    site = plugin.site_name
    block = block_for(plugin, accounts)
    if block is None:
        raise AccountError(
            f"The accounts file {accounts.path} has no accounts for {site}.",
            site=site,
            account=label,
        )
    found = accounts_in(accounts.blocks[block])

    def warn_unknown(key: str, account: str) -> None:
        LOG.warning(
            "account_unknown_field",
            path=str(accounts.path),
            site=site,
            account=account,
            field=key,
        )

    for key in accounts.blocks[block]:
        if key not in found:
            warn_unknown(key, account="")
    if label not in found or not is_usable(label):
        raise AccountError(
            f"The accounts file {accounts.path} has no account {label!r} for {site}. "
            + _names_in(found),
            site=site,
            account=label,
        )
    account = found[label]
    fields = resolve_login_fields(plugin)
    for key in account:
        if key not in fields:
            warn_unknown(key, account=label)

    def stopped(name: str, problem: str) -> AccountError:
        return AccountError(
            f"The {name} of [{block}.{label}] in the accounts file {accounts.path} {problem}.",
            site=site,
            account=label,
            field=name,
        )

    values: dict[str, AccountValue] = {}
    for name in fields:
        value = account.get(name)
        if value is None:
            raise stopped(name, "is missing")
        if not isinstance(value, str):
            raise stopped(name, "is not text: put it in quotes")
        if not value:
            raise stopped(name, "is empty")
        values[name] = parse_value(value)
        if values[name].command is None and values[name].text == value and "$(" in value:
            LOG.warning(
                "account_partial_substitution_unsupported",
                path=str(accounts.path),
                site=site,
                account=label,
                field=name,
                hint="used as text: only a value that is $(...) from end to end is a command",
            )

    credentials = {name: value.text for name, value in values.items() if value.command is None}
    for name, value in values.items():
        if value.command is None:
            continue
        # The other details of this account are the ones a failing command can show.
        with log_secrets(Redaction.from_credentials(credentials).secrets):
            output, problem = _run(
                value.command, path=str(accounts.path), site=site, account=label, field=name
            )
        if problem:
            raise stopped(name, problem)
        credentials[name] = output
    return {name: credentials[name] for name in fields}


def static_credentials(plugin: CLIPluginProtocol) -> list[dict[str, str]]:
    """The text details the accounts file holds for *plugin*, each in a dict of its own.

    For scrubbing, so in doubt a detail is included: every block named for the
    plugin's ``site_name``, its ``session_name``, or an alias counts, and so does
    every text in it at any depth, usable for a login or not. A text in an array has
    the array's key. No command is run, and a command value is left out.

    Raises:
        AccountError: The path is not a regular file, and was not opened because
            reading it could use up what a login needs; or
            :func:`read_accounts_file` raises it.
    """
    path = paths.accounts_path()
    if _is_used_up_by_reading(path):
        raise AccountError(f"The accounts file {path} is not a regular file, so it was not read.")
    accounts = read_accounts_file()
    names = dict.fromkeys((*_own_blocks(plugin), *_aliases_of(plugin)))
    # A list and not recursion: dotted table names can nest deeper than Python calls can.
    waiting = [(name, accounts.blocks.get(name)) for name in names]
    found: list[dict[str, str]] = []
    while waiting:
        key, item = waiting.pop()
        if isinstance(item, dict):
            waiting.extend(item.items())
        elif isinstance(item, list):
            waiting.extend((key, member) for member in item)
        elif isinstance(item, str):
            value = parse_value(item)
            if value.command is None:
                found.append({key: value.text})
    return found


def _is_used_up_by_reading(path: Path) -> bool:
    """Whether *path* exists and may not give the same when it is read again."""
    real = os.path.realpath(path)
    if real == os.devnull:
        return False
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    # macOS reports the descriptor of a regular file as one, and opening its path
    # there shares the descriptor's position. On Linux the real path is the file's
    # own, and opening it starts from the beginning.
    return not stat.S_ISREG(mode) or os.path.dirname(real) == "/dev/fd"


def _aliases_of(plugin: CLIPluginProtocol) -> tuple[str, ...]:
    """The aliases *plugin* declares, or none when they cannot be read."""
    try:
        return declared_aliases(plugin)
    except Exception:  # noqa: BLE001 - plugin boundary: a property may raise anything
        return ()


def _names_in(found: dict[str, Any]) -> str:
    """Which accounts there are, for a message about one that is not."""
    usable = [name for name in found if is_usable(name)]
    texts = [f"It has: {', '.join(usable)}."] if usable else []
    texts += [
        f"{name!r} is not a usable account name: use lowercase letters, digits, '-' and '_'."
        for name in found
        if name not in usable
    ]
    return " ".join(texts)


def _run(command: str, **where: str) -> tuple[str, str]:
    """What *command* printed, or an empty text and what went wrong, which is logged
    with *where*."""
    try:
        result = run_command(command)
    except (OSError, ValueError) as exc:
        # By type alone: the text of a UnicodeDecodeError shows bytes of the output.
        LOG.error("account_command_failed", exc_type=type(exc).__name__, **where)
        if isinstance(exc, UnicodeDecodeError):
            return "", "has a command whose output is not text"
        return "", "has a command that could not be run"
    if result.value:
        return result.value, ""
    LOG.error("account_command_failed", returncode=result.returncode, stderr=result.stderr, **where)
    if result.value is None:
        return "", f"has a command that failed with status {result.returncode}"
    return "", "has a command that printed nothing"
