"""gp config — inspect and manage graftpunk configuration.

Bare `gp config` renders the settings panel (behavior migrated verbatim from
the old root-level command); the verbs manage the workstation env file
(spec: docs/rfcs/2026-07-28-workstation-env.md).
"""

import os
import shlex
import subprocess
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from graftpunk import paths, workstation_env
from graftpunk.config import get_settings
from graftpunk.plugins.login_fields import SECRET_KEYWORDS

console = Console(emoji=False)
err_console = Console(stderr=True, emoji=False)

config_app = typer.Typer(
    name="config",
    help="Show configuration; manage the workstation env file and the accounts file.",
    invoke_without_command=True,
    no_args_is_help=False,
)


def render_settings_panel(target_console: Console) -> None:
    """The settings display formerly at `gp config` (migrated verbatim)."""
    settings = get_settings()

    storage_display = settings.storage_backend
    if settings.storage_backend == "supabase":
        storage_display = f"{escape(str(settings.storage_backend))} [dim](cloud)[/dim]"
    elif settings.storage_backend == "local":
        storage_display = f"{escape(str(settings.storage_backend))} [dim](filesystem)[/dim]"

    env_path = paths.workstation_env_path()
    env_display = escape(str(env_path))
    if not env_path.exists():
        env_display += " [dim](does not exist)[/dim]"

    info = f"""
[dim]Config directory:[/dim]   {escape(str(settings.config_dir))}
[dim]Sessions directory:[/dim] {escape(str(settings.sessions_dir))}
[dim]Workstation env:[/dim]    {env_display}
[dim]Storage backend:[/dim]    {storage_display}
[dim]Session TTL:[/dim]        {settings.session_ttl_hours}h ({settings.session_ttl_hours // 24}d)
[dim]Session format:[/dim]     {settings.session_format}
[dim]Log level:[/dim]          {settings.log_level}
[dim]Log format:[/dim]         {settings.log_format}"""

    target_console.print(Panel(info.strip(), title="⚙ Configuration", border_style="cyan"))


@config_app.callback(invoke_without_command=True)
def config_root(ctx: typer.Context) -> None:
    """Show current graftpunk configuration."""
    if ctx.invoked_subcommand is None:
        render_settings_panel(console)


@config_app.command("show")
def show() -> None:
    """Show current graftpunk configuration."""
    render_settings_panel(console)


@config_app.command("path")
def path_cmd() -> None:
    """Print the workstation env file's path."""
    typer.echo(str(paths.workstation_env_path()))


@config_app.command("list")
def list_cmd() -> None:
    """List workstation env entries (raw values; commands unevaluated).

    Command entries carry a trailing `[command]` marker — per the spec's
    design note, list surfaces each entry's kind so misclassifications
    (e.g. an accidentally-static secret) are visible at a glance.
    """
    for entry in workstation_env.load().entries():
        suffix = "  [command]" if entry.kind == workstation_env.COMMAND else ""
        typer.echo(f"{entry.name}={entry.raw_value}{suffix}")


@config_app.command("get")
def get_cmd(
    name: str,
    resolve: bool = typer.Option(
        False,
        "--resolve",
        help="Evaluate a command value and print the result (may print a secret). "
        "Inspects the FILE's stored value directly — the one intentional "
        "exception to lookup()-only resolution.",
    ),
) -> None:
    """Print the raw stored value for NAME (or resolve it with --resolve)."""
    entry = workstation_env.load().get(name)
    if entry is None:
        env_path = escape(str(paths.workstation_env_path()))
        err_console.print(f"[red]{escape(str(name))} is not set in {env_path}[/red]")
        raise typer.Exit(1)
    if not resolve:
        typer.echo(entry.raw_value)
        return
    # File-tier resolution via the module's primitive — command-execution
    # mechanics stay with their single owner (workstation_env).
    env = workstation_env.load()
    value = env.resolve_file_value(name)
    if value is None:
        stderr = env.last_resolve_error(name)
        if stderr:
            # markup=False: stderr is arbitrary foreign-process output, not
            # ours to interpret as Rich markup -- a literal "[flags]" token
            # would otherwise vanish, and an unbalanced "[/...]" token would
            # raise MarkupError. highlight=False: Rich's automatic repr
            # highlighter would otherwise still wrap bracketed substrings
            # in ANSI styling of its own. style="red" keeps the visual
            # treatment without touching the text itself.
            err_console.print(
                f"command for {name} failed: {stderr}",
                style="red",
                markup=False,
                highlight=False,
                emoji=False,
            )
        else:
            err_console.print(f"[red]command for {escape(str(name))} failed (see log output)[/red]")
        raise typer.Exit(1)
    typer.echo(value)


@config_app.command("set")
def set_cmd(name: str, value: str) -> None:
    """Add or replace NAME=VALUE (stored verbatim; quote $(…) in your shell)."""
    try:
        workstation_env.set_entry(name, value)
    except (ValueError, OSError) as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    is_secret_name = any(kw in name.lower() for kw in SECRET_KEYWORDS)
    if is_secret_name and "$(" not in value:
        err_console.print(
            f"[yellow]warning:[/yellow] {escape(str(name))} looks secret but the value is a "
            "literal — if you meant a command, single-quote it: "
            f"gp config set {escape(str(name))} '$(op read ...)'. A plaintext secret is now "
            "on disk (0600)."
        )


@config_app.command("unset")
def unset_cmd(name: str) -> None:
    """Remove NAME (all occurrences). Idempotent."""
    try:
        workstation_env.unset_entry(name)
    except (ValueError, OSError) as exc:
        # ValueError covers UnicodeDecodeError: unset_entry() reads the
        # file directly (it must diff line-by-line, unlike load(), which
        # already degrades a non-UTF-8 file to "empty" via its own guard).
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc


def open_in_editor(path: Path) -> int:
    """Open *path* in $VISUAL, else $EDITOR, else vi, and return its exit status.

    The file is private to its owner (0600) afterwards, also when the editor could
    not be started or the wait for it was interrupted.

    Raises:
        OSError: The editor cannot be started, or the mode cannot be set.
        ValueError: The variable cannot be split into a command, as with an open quote.
    """
    variable = "VISUAL" if os.environ.get("VISUAL") else "EDITOR"
    editor = os.environ.get(variable) or "vi"
    # shlex.split: $EDITOR/$VISUAL commonly carry flags (e.g.
    # `EDITOR="code --wait"`) -- passing the whole string as argv[0]
    # would exec a binary literally named "code --wait" and fail.
    try:
        argv = [*shlex.split(editor), str(path)]
    except ValueError as exc:
        raise ValueError(f"${variable} cannot be read as a command: {exc}") from exc
    try:
        return subprocess.call(argv)  # noqa: S603
    finally:
        # Some editors write via a temp-file-then-rename (replace-on-write),
        # which leaves the new inode with the process umask's permissions
        # rather than preserving the original 0600 -- re-assert it here so
        # every write path (not just workstation_env's own writers) honors
        # the spec's "every CLI write is 0600" invariant. An editor that
        # deleted the file outright isn't our error to report -- skip the
        # chmod and return the editor's own exit code.
        if path.is_file():
            os.chmod(path, 0o600)


@config_app.command("edit")
def edit_cmd() -> None:
    """Open the workstation env file in $VISUAL, else $EDITOR, else vi."""
    try:
        workstation_env.ensure_file()
        exit_code = open_in_editor(paths.workstation_env_path())
    except (OSError, ValueError) as exc:
        # Covers ensure_file()/chmod failures and, notably, the editor
        # binary itself being missing (subprocess.call raises
        # FileNotFoundError rather than returning a nonzero exit code).
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    raise typer.Exit(exit_code)
