"""Run-time execution pipeline for plugin CLI commands.

Execution ONLY (the construction factory lives in ``cli/command_factory.py``).
``run_plugin_command`` is the verbatim 12-step pipeline formerly inlined in
``_create_plugin_command``'s callback: session load -> observe -> token inject
-> execute_plugin_command -> 403-refresh -> session persist -> format_output,
with the CommandError/PluginError/generic error->exit funnel.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any, Literal, NoReturn

import requests
import typer
from rich.console import Console

from graftpunk import _distribution
from graftpunk import console as gp_console
from graftpunk.cache import list_sessions, load_session_for_api_resolved, update_session_cookies
from graftpunk.cli.command_factory import BUILTIN_OPTIONS
from graftpunk.cli.errors import exit_ambiguous_session, exit_missing_browser_stack
from graftpunk.cookies import BrowserCookieSession
from graftpunk.exceptions import (
    AccountError,
    AmbiguousSessionError,
    BrowserError,
    CommandError,
    PluginError,
    SessionInvalidatedError,
    SessionNotFoundError,
    SessionRejectedError,
    TokenPatternMismatchError,
)
from graftpunk.graftpunk_session import apply_plugin_context
from graftpunk.logging import get_logger, log_secrets
from graftpunk.observe import ObservabilityContext, build_observe_context
from graftpunk.observe.run import redact_text
from graftpunk.plugins.cli_plugin import CLIPluginProtocol, CommandContext, CommandSpec
from graftpunk.plugins.formatters import format_output
from graftpunk.plugins.site_requests import error_for_status
from graftpunk.session_context import get_active_session
from graftpunk.session_identity import compute_operating_session_name, split_session_name

if TYPE_CHECKING:
    from graftpunk.observe.run import Redaction

LOG = get_logger(__name__)
_format_console = Console(emoji=False)


def _driver_of(session: object) -> Any:
    """The WebDriver behind a ``BrowserSession``, ``None`` for any other session.

    Looked up in ``sys.modules`` because graftpunk-lite never loads
    ``graftpunk.session``. An object can be a ``BrowserSession`` only once that
    module is loaded, so an unloaded module means "not one".
    """
    module = sys.modules.get("graftpunk.session")
    if module is None or not isinstance(session, module.BrowserSession):
        return None
    return session.driver


def _exit_session_load_failed(plugin: CLIPluginProtocol, exc: Exception) -> NoReturn:
    gp_console.error(f"Failed to load session: {exc}")
    LOG.exception("session_load_failed", plugin=plugin.site_name)
    raise SystemExit(1) from exc


def format_source_is_commandline(ctx: typer.Context) -> bool:
    """True when --format was explicitly passed on the command line.

    Compares the parameter source by NAME, not enum identity: typer<0.26 runs
    external Click, typer>=0.26 runs its vendored fork, and their
    ``ParameterSource`` enums are distinct classes whose members never compare
    equal across the boundary. ``source.name`` is stable on both.
    """
    source = ctx.get_parameter_source("format")
    return source is not None and source.name == "COMMANDLINE"


def run_plugin_command(
    plugin: CLIPluginProtocol,
    cmd_spec: CommandSpec,
    ctx: typer.Context,
    **kwargs: Any,
) -> None:
    # CHANGED: built-in pop defaults come from the shared BUILTIN_OPTIONS
    # contract (declared in command_factory) instead of inline literals.
    output_format = kwargs.pop("format", BUILTIN_OPTIONS["format"])
    # CHANGED: typer passes --view as a list (or None) -- normalize to tuple.
    view_args: tuple[str, ...] = tuple(kwargs.pop("view", BUILTIN_OPTIONS["view"]) or ())
    output_path: str = kwargs.pop("output", BUILTIN_OPTIONS["output"])
    explicit_session: str = kwargs.pop("session", BUILTIN_OPTIONS["session"])
    # CHANGED: explicit --format detection now uses the Typer-injected context
    # (name-compare; see format_source_is_commandline) instead of external
    # click.get_current_context()/click.core.ParameterSource.
    format_is_explicit = format_source_is_commandline(ctx)

    # Per-command requires_session override
    needs_session = (
        cmd_spec.requires_session
        if cmd_spec.requires_session is not None
        else plugin.requires_session
    )

    # --- Session loading (CLI-specific error handling) ---
    operating_name = ""
    try:
        if needs_session:
            # Session-identity policy stays logging-free (#151); log the
            # base-scoped ambient-ignore decision here, at the one CLI call
            # site, instead of importing graftpunk.logging into that module.
            ambient: str | None = None
            ambient_pins = False
            if not explicit_session:
                # Read ONCE here and hand the value to the chain, so the log
                # and the decision cannot disagree and the env/file is read
                # a single time per invocation.
                ambient = get_active_session()
                if ambient:
                    ambient_pins = split_session_name(ambient)[0] == plugin.session_name
                    if not ambient_pins:
                        LOG.debug(
                            "ambient_session_ignored_foreign_base",
                            ambient=ambient,
                            base=plugin.session_name,
                        )
            # list_sessions is passed UNCALLED: a pinned --session or a
            # matching ambient pin must not pay for a listing (#151).
            operating_name = compute_operating_session_name(
                explicit_session or None,
                plugin.session_name,
                list_sessions,
                ambient=ambient,
            )
            # A pin may name a BASE (--session myshop, GRAFTPUNK_SESSION=myshop):
            # the loader resolves it and reports the slot it landed on, which
            # from here on IS the operating name — for the ctx and for the
            # write-back below, which keys off it literally (#182). A name that
            # came out of the chain's resolution tier instead resolved against
            # the same listing already, so it loads exact-only rather than
            # paying for a second one.
            # Only a BARE pin asks the loader to resolve: the fallback matches
            # on the base, so resolving a labelled pin can only list uselessly.
            pinned = bool(explicit_session) or ambient_pins
            session, operating_name = load_session_for_api_resolved(
                operating_name,
                resolve=pinned and split_session_name(operating_name)[1] is None,
            )
        else:
            session = BrowserCookieSession()
    except SessionNotFoundError:
        # operating_name is "" when the failure came from the resolution step
        # itself; name the plugin's base session rather than an empty string.
        named = operating_name or plugin.session_name
        gp_console.error(f"Session '{named}' not found. Please create a session first.")
        raise SystemExit(1) from None
    except PluginError as exc:
        gp_console.error(f"Plugin error: {exc}")
        raise SystemExit(1) from exc
    except AmbiguousSessionError as exc:
        exit_ambiguous_session(exc)
    except ValueError as exc:
        if isinstance(exc, OSError):
            # io.UnsupportedOperation is both: an I/O failure, not a bad name.
            _exit_session_load_failed(plugin, exc)
        # A pin that cannot name a session (--session ../../x, a garbage
        # GRAFTPUNK_SESSION): a caller/config error, refused before storage.
        gp_console.error(f"Invalid session name: {exc}")
        raise SystemExit(1) from exc
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        module = _distribution.missing_browser_module(exc)
        if module is not None:
            exit_missing_browser_stack(
                ctx.command_path if ctx is not None else f"gp {plugin.site_name}", module
            )
        _exit_session_load_failed(plugin, exc)

    # gp_base_url (Referer paths, and the origin the role and CSRF rules
    # compare with), and the plugin's declared roles where nothing was captured.
    apply_plugin_context(session, plugin, declared_roles_override_captured=False)

    # --- Observability context (CLI-specific) ---
    # CHANGED: root-context lookup uses the injected Typer ctx (same
    # find_root()/obj API) instead of external click.get_current_context().
    observe_mode: Literal["off", "full"] = "off"
    if ctx is not None:
        parent = ctx.find_root()
        observe_mode = (parent.obj or {}).get("observe_mode", "off")

    backend_type = plugin.backend
    try:
        driver = _driver_of(session)
    except (BrowserError, AttributeError):
        driver = None
        LOG.debug(
            "driver_not_available_for_observe",
            plugin=plugin.site_name,
        )
    # A command runs on a requests session, not a browser: with no driver the
    # run records that session's HTTP traffic instead, scrubbed of the
    # plugin's secret credentials and the command's secret options as each
    # entry is recorded.
    option_secrets = cmd_spec.secret_values(kwargs)
    secrets = _observe_secrets(plugin, observe_mode, option_secrets)
    # Every log line from here on, the handler's and the recorder's included,
    # is scrubbed of the secret options.
    with log_secrets(option_secrets):
        observe_ctx = build_observe_context(
            plugin.site_name,
            backend_type,
            driver,
            observe_mode,
            http_session=session if driver is None else None,
            redact=secrets,
        )
        observe_ctx.start()
        try:
            _inject_tokens_and_run(
                plugin,
                cmd_spec,
                session,
                needs_session=needs_session,
                operating_name=operating_name,
                observe_ctx=observe_ctx,
                output_format=output_format,
                format_is_explicit=format_is_explicit,
                view_args=view_args,
                output_path=output_path,
                kwargs=kwargs,
                option_secrets=option_secrets,
            )
        finally:
            observe_ctx.finish(redact=secrets)


def _observe_secrets(
    plugin: CLIPluginProtocol, observe_mode: str, option_secrets: tuple[str, ...] = ()
) -> Redaction:
    """What a plugin command's run is scrubbed of: every login credential gp can
    read (:func:`graftpunk.plugins.login_fields.known_credentials`) and the text
    details of the site's accounts (:func:`graftpunk.accounts.static_credentials`),
    split as a login run's are
    (:meth:`graftpunk.observe.run.Redaction.from_credentials`), and the values of
    the command's secret options, as secrets."""
    from graftpunk.observe.run import Redaction

    if observe_mode == "off":
        return Redaction()
    from graftpunk.accounts import static_credentials
    from graftpunk.plugins.login_fields import known_credentials

    try:
        credentials = Redaction.from_credentials(known_credentials(plugin))
    except Exception as exc:  # noqa: BLE001 - the run is still written, unscrubbed of these
        LOG.error("observe_secrets_unavailable", error=str(exc), exc_type=type(exc).__name__)
        credentials = Redaction()
    secrets = credentials.secrets + option_secrets
    identifiers = credentials.identifiers
    try:
        accounts = static_credentials(plugin)
    except AccountError as exc:
        LOG.warning("observe_accounts_unavailable", plugin=plugin.site_name, error=str(exc))
        accounts = []
    except Exception as exc:  # noqa: BLE001 - the command runs whatever is wrong with the file
        # By type alone: the text of an unexpected error can hold a value of the file.
        LOG.warning(
            "observe_accounts_unavailable", plugin=plugin.site_name, exc_type=type(exc).__name__
        )
        accounts = []
    for detail in accounts:
        found = Redaction.from_credentials(detail)
        secrets += found.secrets
        identifiers += found.identifiers
    return Redaction(secrets, identifiers)


def _inject_tokens_and_run(
    plugin: CLIPluginProtocol,
    cmd_spec: CommandSpec,
    session: Any,
    *,
    needs_session: bool,
    operating_name: str,
    observe_ctx: ObservabilityContext,
    output_format: Any,
    format_is_explicit: bool,
    view_args: tuple[str, ...],
    output_path: str,
    kwargs: dict[str, Any],
    option_secrets: tuple[str, ...] = (),
) -> None:
    """Token injection, execution, the 403 retry, write-back and output.

    An error message or log line that can carry what the handler sent (a URL,
    an exception's text) is scrubbed of *option_secrets* first."""
    from graftpunk.client import execute_plugin_command

    # --- Token injection (CLI-specific ValueError handling) ---
    token_config = getattr(plugin, "token_config", None)
    if token_config is not None and needs_session:
        _prepare_tokens_or_exit(plugin, session, token_config, operating_name)

    # --- Build context and execute via shared pipeline ---
    try:
        cmd_ctx = CommandContext(  # CHANGED: renamed local (ctx is the Typer context)
            session=session,
            plugin_name=plugin.site_name,
            command_name=cmd_spec.name,
            api_version=plugin.api_version,
            base_url=getattr(plugin, "base_url", ""),
            config=getattr(plugin, "_plugin_config", None),
            observe=observe_ctx,
            _operating_session_name=operating_name,
        )

        try:
            result = execute_plugin_command(
                cmd_spec,
                cmd_ctx,
                plugin_formatters=getattr(plugin, "format_overrides", None) or None,
                **kwargs,
            )
        except requests.exceptions.HTTPError as exc:
            if (
                exc.response is not None
                and exc.response.status_code == 403
                and token_config is not None
            ):
                from graftpunk.tokens import clear_cached_tokens

                LOG.info(
                    "token_403_retry",
                    command=cmd_spec.name,
                    url=exc.response.url,
                )
                clear_cached_tokens(session)
                _prepare_tokens_or_exit(plugin, session, token_config, operating_name)
                cmd_ctx._session_dirty = True
                result = execute_plugin_command(
                    cmd_spec,
                    cmd_ctx,
                    plugin_formatters=getattr(plugin, "format_overrides", None) or None,
                    **kwargs,
                )
            else:
                raise

        # Persist session if requested. operating_name is the name the load
        # resolved to (#182) — update_session_cookies uses it literally, so
        # keying this off the raw pin would drop the refresh.
        if (cmd_spec.saves_session or cmd_ctx._session_dirty) and needs_session:
            update_session_cookies(session, operating_name)

        format_output(
            result,
            output_format,
            _format_console,
            user_explicit=format_is_explicit,
            view_args=view_args,
            output_path=output_path,
            plugin_formatters=getattr(plugin, "format_overrides", None) or None,
        )
    except (SystemExit, KeyboardInterrupt):
        raise
    except CommandError as exc:
        message = _rejection_advice(exc, plugin, operating_name)
        gp_console.error(redact_text(message, option_secrets))
        raise SystemExit(1) from exc
    except PluginError as exc:
        gp_console.error(redact_text(f"Plugin error: {exc}", option_secrets))
        raise SystemExit(1) from exc
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        status_error = _status_error(plugin.site_name, exc)
        if status_error is not None:
            # A status the site answered (a YAML command's raise_for_status, or
            # a handler's own response.raise_for_status()) is an expected
            # failure: the advice request_json gives, and no traceback. It
            # reaches here only after the token 403 retry above has run.
            LOG.debug(
                "plugin_command_http_error",
                plugin=plugin.site_name,
                command=cmd_spec.name,
                status=getattr(status_error, "status", None),
                error=redact_text(str(exc), option_secrets),
            )
            message = _rejection_advice(status_error, plugin, operating_name)
            gp_console.error(redact_text(message, option_secrets))
            raise SystemExit(1) from exc
        error = redact_text(str(exc), option_secrets)
        # The traceback is kept: under log_secrets the logger formats it into
        # ``exception`` and scrubs it (graftpunk.logging.log_secrets).
        LOG.exception(
            "plugin_command_failed",
            plugin=plugin.site_name,
            command=cmd_spec.name,
            error=error,
            exc_type=type(exc).__name__,
        )
        gp_console.error(f"Command failed: {error}")
        raise SystemExit(1) from exc


def _login_command(plugin: CLIPluginProtocol, operating_name: str) -> str:
    """The command that signs in to the session *operating_name* again.

    It has ``--as`` only when the accounts file has the session's label as an account
    of *plugin*. Without it, that login would take the variables, which can be another
    account's. A label that is no account would stop a login with ``--as``.
    """
    command = f"gp {plugin.site_name} login"
    base, label = split_session_name(operating_name)
    if not label or base != plugin.session_name:
        return command
    from graftpunk.accounts import has_account

    try:
        return f"{command} --as {label}" if has_account(plugin, label) else command
    except Exception as exc:  # noqa: BLE001 - advice must not hide the rejection it is for
        LOG.warning(
            "login_advice_without_account", plugin=plugin.site_name, exc_type=type(exc).__name__
        )
        return command


def _rejection_advice(exc: CommandError, plugin: CLIPluginProtocol, operating_name: str) -> str:
    """The message of *exc*, whose advice to sign in again, when it is a
    ``SessionRejectedError``, names the account in use (:func:`_login_command`)."""
    message = exc.user_message
    plain = f"Run: gp {plugin.site_name} login"
    if not isinstance(exc, SessionRejectedError) or not message.endswith(plain):
        return message
    return f"{message.removesuffix(plain)}Run: {_login_command(plugin, operating_name)}"


def _prepare_tokens_or_exit(
    plugin: Any, session: Any, token_config: Any, operating_name: str = ""
) -> None:
    """Extract the plugin's tokens into *session*, before the handler and again
    in the 403 retry, or print why not under "Token extraction failed" and exit
    1. A token page that answered with a 4xx or 5xx is described as
    ``request_json`` describes that status. The token config's URL holds no
    option value, so nothing here needs the option secrets scrubbed."""
    from graftpunk.tokens import prepare_session

    try:
        prepare_session(session, token_config, getattr(plugin, "base_url", ""))
    except SessionInvalidatedError as exc:
        gp_console.error(f"Token extraction failed: {exc}")
        login = _login_command(plugin, operating_name)
        gp_console.info(f"The session is no longer authenticated; run: {login}")
        raise SystemExit(1) from exc
    except TokenPatternMismatchError as exc:
        gp_console.error(f"Token extraction failed: {exc}")
        gp_console.info("The site's response no longer matches the Token config; update it.")
        raise SystemExit(1) from exc
    except requests.RequestException as exc:
        # An http extraction re-raises the request's failure (tokens.extract_token).
        status_error = _status_error(plugin.site_name, exc)
        if status_error is not None:
            message = _rejection_advice(status_error, plugin, operating_name)
            gp_console.error(f"Token extraction failed: {message}")
            raise SystemExit(1) from exc
        gp_console.error(f"Token extraction failed: {exc}")
        gp_console.info("The token page could not be fetched; check the network and retry.")
        raise SystemExit(1) from exc
    except ValueError as exc:
        gp_console.error(f"Token extraction failed: {exc}")
        raise SystemExit(1) from exc


def _status_error(plugin_name: str, exc: Exception) -> CommandError | None:
    """The status error a ``requests.HTTPError`` carrying a 4xx or 5xx
    response means (``site_requests.error_for_status``), or ``None`` for any
    other exception, which stays a crash with its traceback logged."""
    if not isinstance(exc, requests.exceptions.HTTPError) or exc.response is None:
        return None
    return error_for_status(plugin_name, exc.response)
