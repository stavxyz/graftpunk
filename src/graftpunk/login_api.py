"""``graftpunk.login_account``: one login to a named account, for a program.

It runs the code ``gp <site> login --as <account>`` runs and turns what happened into
a session name or a :class:`~graftpunk.exceptions.LoginError`.

A program logs such an error with its chain, and some log the variables of its frames
too. So :func:`_attempt`, whose frames hold the credentials, returns the error, made of
text without the login's secrets, and :func:`login_account` raises it from a frame that
holds neither the credentials nor the plugin.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from typing import Any

from graftpunk import _distribution
from graftpunk._safe_text import safe_text
from graftpunk.accounts import account_credentials, read_accounts_file
from graftpunk.exceptions import (
    AccountError,
    LoginError,
    LoginInterruptedError,
    LoginNotSavedError,
    LoginRefusedError,
    PluginError,
)
from graftpunk.logging import get_logger, log_secrets
from graftpunk.login_run import (
    Advisory,
    LoginOutcome,
    PreparedLogin,
    absent_browser_module,
    accepts_headless,
    is_timeout,
    login_secrets,
    prepare_login,
    resolve_login_callable,
    secrets_put_in,
    sign_in,
)
from graftpunk.observe.run import redact_text
from graftpunk.plugins import get_plugin
from graftpunk.plugins.cli_plugin import CLIPluginProtocol
from graftpunk.plugins.login_fields import resolve_login_fields
from graftpunk.session_identity import validate_account_label

LOG = get_logger(__name__)

# Two logins at once would share the plugin's one instance. Reentrant, since a plugin's
# login() may itself sign in to another site.
_ONE_AT_A_TIME = threading.RLock()


def login_account(site: str, account: str, *, headless: bool | None = None) -> str:
    """See :func:`graftpunk.login_account`, which calls this."""
    if _in_running_loop():
        raise RuntimeError(
            "login_account() blocks and cannot run inside an event loop. Call it in a "
            "thread, such as with: await asyncio.to_thread(login_account, site, account)"
        )
    validate_account_label(account)
    result = _attempt(site, account, headless)
    if isinstance(result, LoginError):
        raise result
    return result


def _in_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _attempt(site: str, account: str, headless: bool | None) -> str | LoginError:
    """The name of the session saved, or the error to raise. Only a ``PluginError``,
    from before any credential is read, and a ``KeyboardInterrupt`` are raised here."""
    plugin, site_name, login = _plugin_and_login(site)
    with _ONE_AT_A_TIME:
        absent = absent_browser_module(plugin)
        if absent is not None:
            return _missing_browser(absent, "", site_name, account)
        try:
            credentials = account_credentials(plugin, account, read_accounts_file())
        except AccountError as exc:
            # A new one: the frames of this one hold credentials.
            return AccountError(str(exc), site=site_name, account=account, field=exc.field)
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # noqa: BLE001 (its frames can hold credentials)
            # By type alone: nothing knows yet which secrets its text could show.
            return AccountError(
                f"The details of account {account!r} of {site_name} could not be read "
                f"({type(exc).__name__}).",
                site=site_name,
                account=account,
            )
        # Read before the login runs: it is handed this same dict and may empty it.
        secrets = login_secrets(credentials)
        try:
            prepared = prepare_login(plugin, credentials, label=account)
            _log_advisories(prepared.advisories, site_name, account)
            if headless is not None and not accepts_headless(login):
                _warn("login_headless_ignored", site=site_name, account=account, headless=headless)
            outcome = sign_in(prepared, login, headless=headless)
            _log_advisories(outcome.advisories, site_name, account)
            return _result(prepared, outcome, site_name, account)
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # noqa: BLE001 (it can hold a credential, as can its frames)
            return _interrupted(exc, secrets + secrets_put_in(credentials), site_name, account)


def _plugin_and_login(site: str) -> tuple[CLIPluginProtocol, str, Callable[..., Any]]:
    """The plugin *site* names, its ``site_name``, and its login.

    Raises:
        PluginError: There is no such plugin, it has no login, or something the login
            needs of it raises when read. Without this check, that would be found only
            after the account's commands had run.
    """
    try:
        plugin = get_plugin(site)
        site_name = plugin.site_name
        _ = plugin.session_name
        resolve_login_fields(plugin)
        login = resolve_login_callable(plugin)
    except PluginError:
        raise
    except Exception as exc:  # noqa: BLE001 (plugin boundary: a property may raise anything)
        raise PluginError(
            f"The plugin for {site!r} cannot be read: {type(exc).__name__}: {safe_text(exc)}"
        ) from exc
    if login is None:
        raise PluginError(f"Plugin '{site_name}' has no login.")
    return plugin, site_name, login


def _result(
    prepared: PreparedLogin, outcome: LoginOutcome, site: str, account: str
) -> str | LoginError:
    """What *outcome* is to the caller. ``outcome.migration`` can name a session after
    a secret, so nothing here takes text from it."""
    if outcome.missing_module:
        return _missing_browser(outcome.missing_module, outcome.error_type, site, account)
    if outcome.status == "raised":
        return LoginInterruptedError(
            f"The login to {site} as {account} did not finish: {outcome.error_text}",
            site=site,
            account=account,
            reason=outcome.error_reason or "other",
            original_type=outcome.error_type,
        )
    if outcome.status == "refused":
        verdict = outcome.verdict
        message = f"The login to {site} as {account} did not complete"
        message += f": {verdict.reason}." if verdict.reason else "."
        if verdict.url:
            stale = "" if verdict.url_live else " (may be out of date: the page did not answer)"
            message += f" Page: {verdict.url}{stale}"
        return LoginRefusedError(
            message, site=site, account=account, reason=verdict.reason, url=verdict.url
        )
    name = prepared.target_name
    if outcome.landed is False:
        return LoginNotSavedError(
            f"The login to {site} as {account} reported success but saved nothing to '{name}'.",
            site=site,
            account=account,
        )
    # A session found after the login may be an earlier one when the store could not
    # be read before it.
    if outcome.landed is None or not prepared.stored_before_known:
        return LoginNotSavedError(
            f"The login to {site} as {account} reported success, but graftpunk could not "
            f"confirm that it saved '{name}': the session store could not be read.",
            site=site,
            account=account,
        )
    return name


def _missing_browser(
    module: str, original_type: str, site: str, account: str
) -> LoginInterruptedError:
    return LoginInterruptedError(
        f"The login to {site} needs the browser automation stack, which is not installed "
        f"(no module named {module!r}). Install it with: "
        f"{_distribution.install_command('browser')}",
        site=site,
        account=account,
        reason="missing_browser",
        original_type=original_type,
    )


def _interrupted(
    exc: BaseException, secrets: tuple[str, ...], site: str, account: str
) -> LoginInterruptedError:
    """The error for an exception that came out of the shared login code itself, among
    them the ``SystemExit`` that it lets through."""
    original_type = redact_text(type(exc).__name__, secrets)
    text = redact_text(safe_text(exc), secrets)
    if isinstance(exc, SystemExit):
        text = original_type if exc.code is None else f"{original_type}: {text}"
    with contextlib.suppress(Exception), log_secrets(secrets):
        LOG.exception(
            "login_account_failed",
            site=site,
            account=account,
            exc_type=original_type,
            exc_info=exc,
        )
    return LoginInterruptedError(
        f"The login to {site} as {account} did not finish: {text or original_type}",
        site=site,
        account=account,
        reason="timeout" if is_timeout(exc) else "other",
        original_type=original_type,
    )


def _log_advisories(advisories: tuple[Advisory, ...], site: str, account: str) -> None:
    """Log the warnings. The login engine's own, on the verdict, it has logged itself."""
    for advisory in advisories:
        if advisory.level == "warn":
            _warn("login_advisory", site=site, account=account, text=advisory.text)


def _warn(event: str, **fields: Any) -> None:
    """Log a warning. A program's own log configuration may raise, and that must not
    turn a login that worked into a failed one."""
    with contextlib.suppress(Exception):
        LOG.warning(event, **fields)
