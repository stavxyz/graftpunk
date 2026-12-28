"""Login command generation for plugins.

Creates auto-generated 'login' CLI commands from plugin login() methods
or declarative LoginConfig.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable
from typing import Any

import typer
from rich.status import Status

from graftpunk import console as gp_console
from graftpunk import workstation_env
from graftpunk.accounts import account_credentials, block_for, read_accounts_file
from graftpunk.cache import get_session_metadata
from graftpunk.cli.errors import exit_missing_browser_stack
from graftpunk.exceptions import AccountError
from graftpunk.logging import get_logger
from graftpunk.login_run import (
    Advisory,
    absent_browser_module,
    accepts_headless,
    prepare_login,
    sign_in,
)
from graftpunk.plugins.cli_plugin import CLIPluginProtocol
from graftpunk.plugins.login_fields import (
    SECRET_KEYWORDS,
    credential_envvar,
    legacy_secret_field_of,
)
from graftpunk.plugins.login_settle import LoginVerdict
from graftpunk.session_context import get_active_session
from graftpunk.session_identity import split_session_name, validate_account_label
from graftpunk.session_migration import (
    LegacySlotMigration,
    earlier_name,
    hidden_name,
    is_legacy_secret_slot,
)

LOG = get_logger(__name__)


def _observe_mode_from_ctx(ctx: Any) -> str:
    """Read ``--observe`` from the root Typer context; "off" when unavailable."""
    try:
        return str((ctx.find_root().obj or {}).get("observe_mode", "off"))
    except AttributeError:
        return "off"


def make_login_body(
    plugin: CLIPluginProtocol,
    login_callable: Callable[..., Any],
    fields: dict[str, str],
) -> Callable[..., None]:
    """Build the login command BODY: credential resolution -> login callable.

    With ``--as``, a site that has accounts in the accounts file signs in with the
    named one, and every field comes from it. An account that is missing or
    incomplete, or a file that cannot be read, exits with status 2. Any other login
    never takes a credential from that file.

    Otherwise, credential resolution order: environment variables ({SITE_PREFIX}_{FIELD}
    or plugin-level username_envvar/password_envvar overrides), then the
    workstation env file (static or $(…) command values, resolved lazily), then
    interactive prompts (masked for password/secret/token/key fields), each after
    a line on stderr naming the variable that had no value. The resolved
    credentials dict is passed INTO the login callable.
    """

    def body(ctx: typer.Context, **kwargs: Any) -> None:
        # Before any prompt or workstation env lookup: a $(...) credential
        # command must not run, nor a password be typed, for a login that
        # cannot start.
        absent = absent_browser_module(plugin)
        if absent is not None:
            exit_missing_browser_stack(ctx.command_path, absent)
        # --headless -> True, --headful -> False, neither -> None (LoginConfig decides).
        want_headless = bool(kwargs.pop("headless", False))
        want_headful = bool(kwargs.pop("headful", False))
        if want_headless and want_headful:
            raise typer.BadParameter("--headless and --headful are mutually exclusive")
        headless_override: bool | None = (
            True if want_headless else (False if want_headful else None)
        )
        # Validate before any prompting: a typo in --as must not cost the
        # user a password entry first.
        as_label: str | None = kwargs.pop("as_label", None)
        if as_label:
            try:
                validate_account_label(as_label)
            except ValueError as exc:
                raise typer.BadParameter(str(exc)) from exc
        # An empty name was still given (--as "$STORE" with STORE unset): it must not
        # sign in with the variables when the site has accounts to choose from.
        credentials = None if as_label is None else _account_credentials(plugin, as_label)
        if credentials is None:
            credentials = _credentials_from_variables(plugin, fields)

        prepared = prepare_login(plugin, credentials, label=as_label or "")
        _print_advisories(prepared.advisories)
        observe_mode = _observe_mode_from_ctx(ctx)
        outcome = sign_in(
            prepared,
            login_callable,
            headless=headless_override,
            observe_mode=observe_mode,
            while_signing_in=Status("Logging in...", console=gp_console.err_console),
        )
        verdict = outcome.verdict
        _print_engine_advisories(verdict)
        if outcome.missing_module:
            exit_missing_browser_stack(ctx.command_path, outcome.missing_module)
        if outcome.status == "raised":
            gp_console.error(f"Login failed: {outcome.error_text}{_page_line(verdict)}")
            raise SystemExit(1)
        if outcome.status == "refused":
            gp_console.error(
                _did_not_complete(plugin.site_name, verdict, observed=observe_mode != "off")
            )
            raise SystemExit(1)
        gp_console.success(f"Logged in to {plugin.site_name} (session cached)")
        _print_advisories(outcome.advisories)

        # get_active_session() reads the environment (cwd, .gp-session) and can
        # raise on a removed cwd or an unreadable file.
        try:
            current = get_active_session()
            if current and current != prepared.target_name:
                current = _shown_pin(plugin, current, outcome.migration)
                gp_console.info(
                    f"This shell is pinned to {current} — "
                    f"run: gp session use {prepared.target_name} to switch"
                )
        except Exception as exc:  # noqa: BLE001 (advisory output: never blocks a login)
            LOG.warning(
                "post_login_advisory_failed",
                stage="ambient_pin_hint",
                plugin=plugin.site_name,
                session=prepared.target_name,
                error=str(exc),
                exc_type=type(exc).__name__,
            )

    return body


def _account_credentials(plugin: CLIPluginProtocol, label: str) -> dict[str, str] | None:
    """The details of account *label* in the accounts file, or None when the file has
    no accounts for *plugin*, which is said when it has some for other sites and
    *label*, which may be empty, names the session.

    An ``AccountError`` is printed and exits with status 2.
    """
    try:
        accounts = read_accounts_file()
        if block_for(plugin, accounts) is not None:
            return account_credentials(plugin, label, accounts)
    except AccountError as exc:
        gp_console.error(str(exc))
        raise SystemExit(2) from None
    others = accounts.sites()
    if others and label:
        gp_console.info(
            f"The accounts file has no accounts for {plugin.site_name} (it has "
            f"{', '.join(others)}), so this login uses the variables, and --as only "
            "names the session."
        )
    return None


def _credentials_from_variables(
    plugin: CLIPluginProtocol, fields: dict[str, str]
) -> dict[str, str]:
    """Each of *fields* from its variable, the workstation env file, or a prompt."""
    credentials: dict[str, str] = {}

    for field_name in fields:
        is_secret = any(kw in field_name.lower() for kw in SECRET_KEYWORDS)
        envvar = credential_envvar(plugin, field_name)

        # env -> workstation file, via the single precedence-owning
        # lookup() (empty-string env counts as a miss and falls through
        # to the file tier, a deliberate change from the old
        # login_envvar_empty behavior). Command values (e.g.
        # $(op read ...)) execute here, at login time only.
        env_file = workstation_env.load()
        env_value = env_file.lookup(envvar)
        if env_value:
            credentials[field_name] = env_value
        else:
            # The name is where a plugin that shares another's login goes wrong: its
            # own site_name gives a variable nobody has set.
            entry = env_file.get(envvar)
            if entry is not None and entry.kind == workstation_env.COMMAND:
                why = f"The gp config command for {envvar} gave no value"
            else:
                why = f"{envvar} has no value in the environment or in gp config"
            gp_console.info(f"{why}, so gp asks for it.")
            credentials[field_name] = typer.prompt(
                field_name.replace("_", " ").title(),
                hide_input=is_secret,
            )
    return credentials


def _print_advisories(advisories: Iterable[Advisory]) -> None:
    for advisory in advisories:
        if advisory.level == "warn":
            gp_console.warn(advisory.text)
        else:
            gp_console.info(advisory.text)


def _print_engine_advisories(verdict: LoginVerdict) -> None:
    """The warnings the login engine recorded while the login ran."""
    for text in verdict.advisories:
        gp_console.warn(text)


def _page_line(verdict: LoginVerdict) -> str:
    """The verdict's continuation line naming the page the login ended on, if known."""
    if not verdict.url:
        return ""
    if not verdict.url_live:
        # nodriver's Tab.url copy: the page did not say where it was.
        return (
            f"\n    Page: {verdict.url} (nodriver's last copy of the tab's URL, "
            "which may be stale: the page did not answer)"
        )
    return f"\n    Page: {verdict.url}"


def _did_not_complete(site_name: str, verdict: LoginVerdict, *, observed: bool) -> str:
    """The verdict for a login that returned False: what was detected, and where.

    It is printed last, after whatever the browser and the capture logged on the
    way, and carries its own reason so a truncated terminal still shows it (#275).
    A hand-written login that returns False records no reason, and none is
    invented for it. *observed* drops the --observe=full hint from a run that
    already recorded one.
    """
    reason = verdict.reason or (
        "the page did not reach the expected post-login state (see the warnings above)"
    )
    hint = (
        ""
        if observed
        else "\n    Re-run with --observe=full to capture a screenshot and the page source."
    )
    return f"Login did not complete for {site_name}: {reason}.{_page_line(verdict)}{hint}"


def _shown_pin(
    plugin: CLIPluginProtocol, current: str, migration: LegacySlotMigration | None
) -> str:
    """*current* as the pin hint may print it: a name 1.24.0 took from a secret is masked."""
    base = plugin.session_name
    if migration is not None and current == migration.stale_name:
        return earlier_name(base)
    if split_session_name(current)[0] != base or split_session_name(current)[1] is None:
        return current
    if legacy_secret_field_of(plugin) is None:
        return current
    with hidden_name(current):
        metadata = get_session_metadata(current)
    return earlier_name(base) if is_legacy_secret_slot(current, metadata) else current


def create_login_fn(
    plugin: CLIPluginProtocol,
    login_callable: Callable[..., Any],
    fields: dict[str, str],
) -> Callable[..., None]:
    """Synthesize the ``login`` command function.

    Credentials are gathered at runtime (the accounts file, or env, workstation
    file, and prompts), so the only parameters are ``--as``, which chooses the
    account, and ``--headless`` / ``--headful``, those two only
    when the login callable can honour them (generated declarative logins;
    a hand-written ``login(credentials)`` gets neither, rather than an
    advertised flag that silently does nothing).
    """
    from graftpunk.cli.command_factory import synthesize_command_fn
    from graftpunk.plugins.cli_plugin import PluginParamSpec

    if getattr(login_callable, "_gp_generated_login", False):
        # The generated login's docstring describes the engine, not the site.
        help_text = f"Log in to {plugin.site_name}"
    else:
        help_text = inspect.getdoc(login_callable) or f"Log in to {plugin.site_name}"
        help_text = help_text.split("\n")[0]

    # --as is offered by EVERY generated login command: it chooses the
    # credentials and names the cached session, which the CLI (not the login
    # callable) decides, so a hand-written login(credentials) honours it just as
    # a generated one does.
    param_specs: list[PluginParamSpec] = [
        PluginParamSpec.option(
            "as_label",
            type=str,
            default=None,
            help="Account to sign in as: its details come from the accounts file "
            "(gp config accounts path) when the site has any there. Also names the "
            "saved session (default: derived from the login identifier).",
            click_kwargs={"flag": "--as"},
        )
    ]
    if accepts_headless(login_callable):
        param_specs += [
            PluginParamSpec.option(
                "headless",
                type=bool,
                default=False,
                help="Run the login browser headless (overrides LoginConfig.headless).",
            ),
            PluginParamSpec.option(
                "headful",
                type=bool,
                default=False,
                help="Show the browser window even if LoginConfig.headless is true "
                "(e.g. to solve a CAPTCHA or 2FA prompt).",
            ),
        ]
    return synthesize_command_fn(
        name="login",
        param_specs=param_specs,
        body=make_login_body(plugin, login_callable, fields),
        plugin_name=plugin.site_name,
        include_builtin_options=False,
        help_text=help_text,
    )
