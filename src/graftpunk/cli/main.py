"""graftpunk CLI.

Manage encrypted browser sessions from the terminal.
"""

import enum
import json
import os
from collections.abc import Mapping
from typing import Annotated

import typer
from packaging.version import InvalidVersion, Version
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

import graftpunk

# Workstation env bootstrap MUST precede plugin registration below (which
# constructs the settings singleton) so file statics are visible to it.
# It's sandwiched between two configure_logging() calls below: the first
# (pre-bootstrap) ensures any warning bootstrap itself emits goes to stderr,
# the second (post-bootstrap) picks up file statics for
# GRAFTPUNK_LOG_LEVEL/GRAFTPUNK_LOG_FORMAT. get_settings() also calls
# ensure_bootstrap() — idempotent, order-owned there.
from graftpunk import _distribution, signals, workstation_env
from graftpunk.cli.accounts_commands import accounts_app
from graftpunk.cli.config_commands import config_app
from graftpunk.cli.http_commands import http_app
from graftpunk.cli.keepalive_commands import keepalive_app
from graftpunk.cli.observe_commands import observe_app
from graftpunk.cli.session_commands import session_app
from graftpunk.config import get_settings
from graftpunk.console import err_console
from graftpunk.contracts import contract_mismatch, installation_facts
from graftpunk.logging import (
    configure_logging,
    configured_by_consumer,
    enable_network_debug,
    get_logger,
)
from graftpunk.plugins import (
    discover_keepalive_handlers,
    discover_site_plugins,
    discover_storage_backends,
)
from graftpunk.plugins.yaml_plugin import create_yaml_plugins

# Configure logging BEFORE workstation-env bootstrap so any line
# ensure_bootstrap() logs (permissive file mode, malformed line, mixed
# substitution) uses the level and format GRAFTPUNK_LOG_LEVEL and
# GRAFTPUNK_LOG_FORMAT ask for. (Unconfigured, graftpunk's loggers already
# write WARNING and above to stderr, never to stdout.) Importing this module
# is starting the gp program; graftpunk.cli imports it only on first access
# to graftpunk.cli.app, so importing a sibling submodule configures nothing.
# We avoid calling get_settings() here because GraftpunkSettings.__init__
# creates directories as a side effect, which breaks test isolation; env vars
# are read directly instead.
#
# A host program that embeds this Typer app and configured structlog itself
# keeps its configuration: only the -v/--log-format flags in main_callback()
# (an explicit CLI invocation) reconfigure over it.


def _configure_cli_logging_from_env() -> None:
    if configured_by_consumer():
        return
    configure_logging(
        level=os.environ.get("GRAFTPUNK_LOG_LEVEL", "WARNING"),
        json_output=os.environ.get("GRAFTPUNK_LOG_FORMAT", "console") == "json",
    )


_configure_cli_logging_from_env()

workstation_env.ensure_bootstrap()

# Re-configure logging: ensure_bootstrap() may have just injected file-static
# GRAFTPUNK_LOG_LEVEL/GRAFTPUNK_LOG_FORMAT into os.environ (only when the
# real env didn't already set them), so re-read them now. configure_logging()
# is idempotent, so this is a no-op unless the file actually changed one of
# those two vars.
# The -v/-vv and --log-format flags in main_callback() may reconfigure later.
_configure_cli_logging_from_env()

LOG = get_logger(__name__)

app = typer.Typer(
    name="graftpunk",
    help=f"""
    🔌 graftpunk — {escape(graftpunk.DESCRIPTION)}

    {escape(graftpunk.LONG_DESCRIPTION)}

    \b
    Quick start:
      gp session list          Show all cached sessions
      gp session show <name>   View session details
      gp session clear <name>  Remove a session
      gp config                Show config / manage the env and accounts files

    \b
    Documentation: https://github.com/stavxyz/graftpunk
    """,
    no_args_is_help=True,
    rich_markup_mode="rich",
    context_settings={"help_option_names": ["-h", "--help"]},
    # A frame's locals hold a command's options, a secret one included, and
    # login credentials; an uncaught exception's traceback must not print them.
    pretty_exceptions_show_locals=False,
)
console = Console(emoji=False)


class ObserveMode(enum.StrEnum):
    off = "off"
    full = "full"


@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    verbose: Annotated[
        int,
        typer.Option(
            "--verbose",
            "-v",
            count=True,
            help="Increase verbosity (-v for info, -vv for debug)",
        ),
    ] = 0,
    log_format: Annotated[
        str | None,
        typer.Option(
            "--log-format",
            help="Log output format: console (human-readable) or json (structured)",
        ),
    ] = None,
    network_debug: Annotated[
        bool,
        typer.Option(
            "--network-debug",
            help="Enable deep HTTP/network debug logging (urllib3, httpx, http.client)",
        ),
    ] = False,
    observe: Annotated[
        ObserveMode,
        typer.Option(
            "--observe",
            help="Observability capture mode",
        ),
    ] = ObserveMode.off,
) -> None:
    """graftpunk CLI entry point; the help text lives on the ``typer.Typer(help=...)`` above."""
    settings = get_settings()
    json_output = (log_format or settings.log_format) == "json"

    # Reconfigure logging if -v flags or --log-format override the settings default
    if verbose >= 2:
        configure_logging(level="DEBUG", json_output=json_output)
    elif verbose >= 1:
        configure_logging(level="INFO", json_output=json_output)
    elif log_format is not None:
        configure_logging(level=settings.log_level, json_output=json_output)

    if network_debug:
        enable_network_debug()

    # Arm the termination handlers for the first browser this command opens.
    # Setting a flag claims no signal slot, so a command that never starts a
    # browser leaves the process's dispositions exactly as it found them (#96).
    signals.auto_install = True

    ctx.ensure_object(dict)["observe_mode"] = observe.value


def _warn_if_both_installed() -> None:
    """graftpunk and graftpunk-lite write the same files, so metadata cannot say
    whose are on disk; the version gp reports is graftpunk's."""
    found = _distribution.all_installed()
    if len(found) < 2:
        return
    both = " and ".join(f"{name} {version}" for name, version in found)
    typer.echo(
        f"Warning: {both} are both installed here. They share one package, so gp "
        f"reports {found[0][0]}'s version, and uninstalling either deletes the other's "
        "files. Keep one: pip uninstall graftpunk-lite, then pip install "
        "--force-reinstall graftpunk (or the reverse).",
        err=True,
    )


@app.command("version")
def version(
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the installation facts as JSON")
    ] = False,
    at_least: Annotated[
        str | None,
        typer.Option(
            "--at-least",
            metavar="VERSION",
            help="Exit 0 when the installed graftpunk is at least VERSION, 1 otherwise",
        ),
    ] = None,
    contract: Annotated[
        list[str],
        typer.Option(
            "--contract",
            metavar="SURFACE=N",
            help="Exit 3 unless this graftpunk writes SURFACE at schema N (repeatable)",
        ),
    ] = [],  # noqa: B006 - Typer reads this default at decoration time, never mutated per-call
) -> None:
    """Show graftpunk version and installation info."""
    floor: Version | None = None
    if at_least is not None:
        try:
            floor = Version(at_least)
        except InvalidVersion:
            typer.echo(f"--at-least: {at_least!r} is not a version graftpunk can order.", err=True)
            raise typer.Exit(1) from None
    expected: list[tuple[str, int]] = []
    for value in contract:
        surface, separator, number = value.partition("=")
        if not surface or not separator or not (number.isascii() and number.isdigit()):
            typer.echo(f"--contract: {value!r} is not SURFACE=N, as in endpoints=1.", err=True)
            raise typer.Exit(1)
        expected.append((surface, int(number)))
    _warn_if_both_installed()
    if as_json:
        typer.echo(json.dumps(installation_facts(), sort_keys=True))
    elif floor is None and not expected:
        # A caller passing --at-least or --contract without --json wants the
        # exit status, not the panel.
        settings = get_settings()
        # Each phrase the graft skill's preflight matches ("graftpunk-lite 1" and
        # "Browser: not installed") is one style span, so no color code splits it.
        browser = (
            ""
            if _distribution.has_browser_stack()
            else "\n[yellow]Browser: not installed[/yellow], so gp cannot record a site "
            f"or log in; add it: {escape(_distribution.install_commands('browser'))}"
        )
        console.print(
            Panel(
                f"[bold cyan]{_distribution.name()} {graftpunk.__version__}[/bold cyan]\n"
                f"{escape(graftpunk.DESCRIPTION)}\n\n"
                f"[dim]Config:[/dim]  {escape(str(settings.config_dir))}\n"
                f"[dim]Storage:[/dim] {escape(str(settings.storage_backend))}"
                f"{browser}",
                title="graftpunk",
                border_style="cyan",
            )
        )
    if floor is not None and Version(graftpunk.__version__) < floor:
        raise typer.Exit(1)
    mismatches = [
        message
        for surface, reads in expected
        if (message := contract_mismatch(surface, reads)) is not None
    ]
    for message in mismatches:
        typer.echo(message, err=True)
    if mismatches:
        raise typer.Exit(3)


# Observe subcommand group (defined in observe_commands.py)
app.add_typer(observe_app)

# Session subcommand group (defined in session_commands.py)
app.add_typer(session_app)

# Keepalive subcommand group (defined in keepalive_commands.py)
app.add_typer(keepalive_app)

# HTTP subcommand group (defined in http_commands.py)
app.add_typer(http_app)

# Config subcommand group (defined in config_commands.py)
app.add_typer(config_app)

# Accounts subcommand group, under config (defined in accounts_commands.py)
config_app.add_typer(accounts_app)


@app.command("plugins")
def plugins() -> None:
    """List discovered plugins (storage, handlers, sites, CLI)."""
    storage = discover_storage_backends()
    handlers = discover_keepalive_handlers()
    site_plugins = discover_site_plugins()
    yaml_plugins, _ = create_yaml_plugins()  # Errors shown via plugin_commands
    from graftpunk.plugins.python_loader import discover_python_plugins

    python_file_plugins = discover_python_plugins()

    # Combine all plugin names from all sources. An entry-point plugin is listed
    # by its entry-point name; its aliases are looked up by its class's site_name.
    from graftpunk.cli.plugin_commands import alias_note, registered_aliases

    site_name_of: dict[str, str] = {}
    for name, plugin_class in site_plugins.items():
        declared = getattr(plugin_class, "site_name", None)
        site_name_of[name] = declared if isinstance(declared, str) and declared else name
    for plugin in yaml_plugins:
        site_name_of[plugin.site_name] = plugin.site_name
    for plugin in python_file_plugins.plugins:
        site_name_of[plugin.site_name] = plugin.site_name
    all_plugin_names = set(site_name_of)

    total = len(storage) + len(handlers) + len(all_plugin_names)

    # Each plugin once, with the aliases the CLI mounted for it beside its name.
    aliases = registered_aliases()
    site_labels: set[str] = set()
    for name, site_name in site_name_of.items():
        mounted = aliases.get(site_name, ())
        site_labels.add(f"{name} {alias_note(mounted)}" if mounted else name)

    def _fmt_section(title: str, names: set[str] | Mapping[str, object]) -> str:
        if names:
            items = "\n".join(f"  [green]✓[/green] {escape(str(n))}" for n in sorted(names))
            return f"[bold]{title}[/bold]\n{items}"
        return f"[bold]{title}[/bold]\n  [dim](none installed)[/dim]"

    sections = [
        _fmt_section("Storage Backends", storage),
        _fmt_section("Keepalive Handlers", handlers),
        _fmt_section("Site Plugins", site_labels),
    ]

    content = "\n\n".join(sections)
    console.print(
        Panel(
            content,
            title=f"🔌 Plugins ({total} installed)",
            border_style="cyan",
        )
    )


# Register plugin commands dynamically at module load time so they appear in --help.
# Plugin sub-apps (including the scaffold's plugin_app, below) are attached
# with app.add_typer() at import time.
_registered_plugins: dict[str, str] = {}
try:
    from graftpunk.cli.plugin_commands import register_plugin_commands
    from graftpunk.cli.scaffold_commands import register as register_scaffold_commands

    # register() imports scaffold_project_commands itself (attaching
    # info/add-command/upgrade/check to plugin_app as a decorator side
    # effect, the same way importing scaffold_commands attaches "new"), and
    # then attaches plugin_app and snapshots the reserved top-level names
    # from *app*, right before plugin discovery mounts any site plugin's own
    # sub-app, so the snapshot never includes an installed plugin's name.
    register_scaffold_commands(app)

    _registered_plugins = register_plugin_commands(app)
    if _registered_plugins:
        LOG.debug("plugins_registered", count=len(_registered_plugins))
except (SystemExit, KeyboardInterrupt):
    raise
except Exception as exc:
    LOG.exception("plugin_registration_failed", error=str(exc))
    # Notify user - plugins are optional but they should know if they fail
    # stderr: gp's stdout may be a piped JSON/CSV stream.
    err_console.print(f"[yellow]Warning: Plugin registration failed: {escape(str(exc))}[/yellow]")

if __name__ == "__main__":
    app()
