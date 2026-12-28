"""One login of one plugin, run without printing: prepare it, sign in, return what happened.

:func:`prepare_login` works out the session the login writes and deals with a slot
graftpunk 1.24.0 named after a secret; :func:`sign_in` runs the login and checks
what it saved. Neither prints, prompts, or exits. Each returns its messages as
:class:`Advisory` data, so ``gp`` can print them where its users expect them and a
program can call the same code.

Each runs whole under :func:`graftpunk.logging.log_secrets`, and the text it returns
goes through the same redaction, so no line in here has to remember to: no graftpunk
log line written while it runs, no message, reason, address, or error text it returns,
and no ``SystemExit`` it lets through shows one of the login's secrets, in any form
that :mod:`graftpunk.observe.run` knows. A secret the login itself puts into the
credentials is known only once the login has ended: it is out of what is returned and
of the log line for a failure or an odd return value, not of earlier lines.

That does not cover a secret shorter than three characters, the name of the session
the login writes, which every message gives whole, a ``KeyboardInterrupt``, which
passes through as it is, what a plugin's own code prints or logs with the
standard library, or a thread that outlives the login. The data is not scrubbed: the
credentials, the session names, and the ``LegacySlotMigration``, which ``repr`` leaves
out.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from graftpunk import _distribution
from graftpunk._safe_text import safe_text
from graftpunk.cache import (
    get_session_metadata,
    list_sessions,
    login_saves,
    read_session_metadata,
)
from graftpunk.exceptions import PluginError
from graftpunk.logging import get_logger, log_secrets
from graftpunk.observe import OBSERVE_BASE_DIR
from graftpunk.observe.run import Redaction, redact_text
from graftpunk.plugins.cli_plugin import (
    CLIPluginProtocol,
    SitePlugin,
    has_declarative_login,
)
from graftpunk.plugins.login_engine import generate_login_method
from graftpunk.plugins.login_fields import (
    SECRET_KEYWORDS,
    legacy_secret_field_of,
    login_method,
)
from graftpunk.plugins.login_settle import LoginVerdict, recording_login_verdict
from graftpunk.session_context import SESSION_FILE_NAME
from graftpunk.session_identity import (
    derive_account_identity,
    join_session_name,
    split_session_name,
)
from graftpunk.session_migration import (
    LegacySlotMigration,
    finish_superseded_slot,
    migrate_legacy_account_slot,
    records_legacy_secret,
    replace_legacy_record,
)
from graftpunk.session_scope import operating_session

LOG = get_logger(__name__)

# Stands for the login's own session name in a message until the message is scrubbed: a
# secret, such as a customer number, can be part of the name an account was given.
_TARGET = "\ue000"

_TIMEOUT_CLASS_NAMES = frozenset({"TimeoutError", "TimeoutException", "Timeout"})


@dataclass(frozen=True)
class Advisory:
    """A message for whoever runs the login. It never decides how the login ended."""

    level: Literal["info", "warn"]
    text: str


class _Advisories:
    """Collects the messages of one step, in the order they are given. A message names
    the session the login writes as :data:`_TARGET`."""

    def __init__(self) -> None:
        self.items: list[Advisory] = []

    def info(self, text: str) -> None:
        self.items.append(Advisory("info", text))

    def warn(self, text: str) -> None:
        self.items.append(Advisory("warn", text))


@dataclass(frozen=True)
class PreparedLogin:
    """A login that is ready to run.

    Attributes:
        plugin: The plugin to sign in with.
        credentials: The resolved login fields. Kept out of ``repr``.
        target_name: The session name the login writes.
        identifier: The account identifier among the credentials, if any.
        migration: What was done about a slot graftpunk 1.24.0 named after a secret.
        stored_before: The metadata *target_name* had before the attempt, or None when
            it had none or it could not be read.
        stored_before_known: Whether it could be read.
        advisories: Messages to show before the login runs.
    """

    plugin: CLIPluginProtocol
    credentials: dict[str, str] = field(repr=False)
    target_name: str
    identifier: str | None
    migration: LegacySlotMigration | None = field(repr=False)
    stored_before: dict[str, Any] | None = field(repr=False)
    stored_before_known: bool
    advisories: tuple[Advisory, ...] = ()


@dataclass(frozen=True)
class LoginOutcome:
    """How a login ended.

    Attributes:
        status: ``"ok"``, ``"refused"`` (the login returned False), or ``"raised"``.
        verdict: What the login engine recorded: the reason, the page, and its own
            messages.
        landed: Whether the login saved the target session. None when the store could
            not be read after the login, and for a login that did not succeed.
        migration: The prepared login's migration, finished if the login finished it.
        advisories: Messages to show after the report that the login succeeded.
        error_text: The text of the exception, when the login raised, or the name of
            its type when it has none.
        error_type: The name of its type.
        error_reason: What a caller can branch on, when the login raised.
        missing_module: The absent browser module, when that is the reason.
    """

    status: Literal["ok", "refused", "raised"]
    verdict: LoginVerdict
    landed: bool | None = None
    migration: LegacySlotMigration | None = field(default=None, repr=False)
    advisories: tuple[Advisory, ...] = ()
    error_text: str = ""
    error_type: str = ""
    error_reason: Literal["", "timeout", "missing_browser", "bot_check", "other"] = ""
    missing_module: str = ""


def login_secrets(credentials: Mapping[str, str]) -> tuple[str, ...]:
    """The values of *credentials* that no message or log line may show: every
    field's but an account identifier's, as an observe run is scrubbed."""
    return Redaction.from_credentials(credentials).secrets


def secrets_put_in(credentials: Mapping[Any, Any]) -> tuple[str, ...]:
    """:func:`login_secrets` of the dict as the login left it: a value it trimmed or
    a one-time code it added. Only text, since a login may keep anything there."""
    return login_secrets(
        {k: v for k, v in dict(credentials).items() if isinstance(k, str) and isinstance(v, str)}
    )


def text_or_type(value: object) -> str:
    """The text of *value*, or its type's name when it has none or making it raises.

    Anything raised there is caught, a ``KeyboardInterrupt`` too: it would leave with
    the error whose text was asked for, and its secret, as its context.
    """
    try:
        return safe_text(value) or type(value).__name__
    except BaseException:  # noqa: BLE001 (as the docstring says)
        return type(value).__name__


def _scrubbed_exit_code(code: Any, secrets: tuple[str, ...]) -> int | str | None:
    """*code* as a ``SystemExit`` may carry it: Python prints any but a number or None."""
    if code is None or isinstance(code, int):
        return code
    if type(code) is str and not code:
        return code
    return redact_text(text_or_type(code), secrets)


def _scrubbed(
    advisories: tuple[Advisory, ...], secrets: tuple[str, ...], target_name: str
) -> tuple[Advisory, ...]:
    """*advisories* with *secrets* replaced, and then *target_name* put in, whole."""
    return tuple(
        replace(a, text=redact_text(a.text, secrets).replace(_TARGET, target_name))
        for a in advisories
    )


def _scrubbed_outcome(
    outcome: LoginOutcome, secrets: tuple[str, ...], target_name: str
) -> LoginOutcome:
    """*outcome* with *secrets* replaced in all of its text but *target_name*."""
    verdict = outcome.verdict
    return replace(
        outcome,
        verdict=replace(
            verdict,
            reason=redact_text(verdict.reason, secrets),
            url=redact_text(verdict.url, secrets),
            advisories=[redact_text(text, secrets) for text in verdict.advisories],
        ),
        advisories=_scrubbed(outcome.advisories, secrets, target_name),
        error_text=redact_text(outcome.error_text, secrets),
        error_type=redact_text(outcome.error_type, secrets),
    )


def resolve_login_callable(plugin: CLIPluginProtocol) -> Callable[..., Any] | None:
    """Return the login callable for a plugin, or None if login is not available.

    Checks two sources in order:
    1. A user-defined ``login()`` method (not decorated as a CLI command).
    2. A declarative ``login_config`` that can generate a login method.

    Args:
        plugin: Plugin instance to inspect.

    Returns:
        A callable that accepts a credentials dict, or None.
    """
    login = login_method(plugin)
    if login is not None:
        return login
    if has_declarative_login(plugin):
        login_func = generate_login_method(plugin)
        LOG.debug("declarative_login_generated", plugin=plugin.site_name)
        return login_func
    return None


def accepts_headless(login_callable: Callable[..., Any]) -> bool:
    """True when the login callable takes a ``headless`` kwarg (generated logins do)."""
    return "headless" in _accepted_login_kwargs(login_callable, headless=None)


def absent_browser_module(plugin: CLIPluginProtocol) -> str | None:
    """The browser module *plugin*'s login needs and this environment lacks, or None.

    A login generated from ``login_config`` drives a browser; a hand-written
    ``login()`` may be plain requests, so only the generated one is checked.
    """
    if login_method(plugin) is None and has_declarative_login(plugin):
        return _distribution.absent_browser_module(getattr(plugin, "backend", ""))
    return None


def prepare_login(
    plugin: CLIPluginProtocol, credentials: dict[str, str], *, label: str = ""
) -> PreparedLogin:
    """Work out the session a login writes, and deal with a slot named after a secret.

    Args:
        plugin: The plugin to sign in with.
        credentials: The resolved login fields.
        label: The account label for the session name, already validated. Empty
            derives it from the credentials.
    """
    secrets = login_secrets(credentials)
    with log_secrets(secrets):
        prepared = _prepare_login(plugin, credentials, label)
        advisories = _scrubbed(prepared.advisories, secrets, prepared.target_name)
        return replace(prepared, advisories=advisories)


def _prepare_login(
    plugin: CLIPluginProtocol, credentials: dict[str, str], label: str
) -> PreparedLogin:
    """:func:`prepare_login`, before its messages are scrubbed."""
    say = _Advisories()
    # The operating identity: derived from the RESOLVED credentials.
    identifier, derived_label = derive_account_identity(credentials)
    label = label or derived_label or ""
    target_name = join_session_name(plugin.session_name, label) if label else plugin.session_name
    migration = _migrate_legacy_slot(plugin, credentials, target_name, identifier, say)
    # The one pre-attempt metadata fetch; the comparison and the
    # emission happen only after a successful login. A storage hiccup
    # must not stop a login over an advisory warning.
    stored_before_known = True
    try:
        stored_before = read_session_metadata(target_name)
    except Exception as exc:  # noqa: BLE001 (advisory read; never blocks login)
        LOG.warning(
            "session_metadata_lookup_failed",
            session=target_name,
            error=str(exc),
            exc_type=type(exc).__name__,
        )
        stored_before = None
        stored_before_known = False
    return PreparedLogin(
        plugin=plugin,
        credentials=credentials,
        target_name=target_name,
        identifier=identifier,
        migration=migration,
        stored_before=stored_before,
        stored_before_known=stored_before_known,
        advisories=tuple(say.items),
    )


def sign_in(
    prepared: PreparedLogin,
    login_callable: Callable[..., Any],
    *,
    headless: bool | None = None,
    observe_mode: str = "off",
    while_signing_in: contextlib.AbstractContextManager[Any] | None = None,
) -> LoginOutcome:
    """Run *login_callable* for *prepared* and return how it ended.

    The saves graftpunk holds are written only when the login did not return
    False or raise. ``KeyboardInterrupt`` passes through. So does ``SystemExit``, as
    a new one with the same code, its text scrubbed, and with no cause or context. Any
    other exception is a login that raised, one that is no ``Exception`` too, such as
    ``asyncio.CancelledError``.

    Args:
        prepared: What :func:`prepare_login` returned.
        login_callable: What :func:`resolve_login_callable` returned.
        headless: Overrides ``LoginConfig.headless`` when not None.
        observe_mode: The ``--observe`` mode the login records under.
        while_signing_in: Entered for the sign-in and its saves, and left before
            anything is logged or checked about them (gp's spinner).
    """
    # Read before the login runs: it is handed this same dict and may empty it.
    secrets = login_secrets(prepared.credentials)
    with log_secrets(secrets):
        try:
            outcome = _sign_in(prepared, login_callable, headless, observe_mode, while_signing_in)
        except SystemExit as exc:
            code = exc.code
        else:
            secrets += secrets_put_in(prepared.credentials)
            return _scrubbed_outcome(outcome, secrets, prepared.target_name)
        # Outside the handler, or Python would hang the original on it as its context.
        raise SystemExit(_scrubbed_exit_code(code, secrets + secrets_put_in(prepared.credentials)))


@contextlib.contextmanager
def _observing(plugin: CLIPluginProtocol, observe_mode: str) -> Iterator[None]:
    """Within the block, *plugin* carries *observe_mode* for its ``browser_session()``.

    What it carried before is put back: a login can run inside another login of the
    same plugin instance, or in a program that set a mode itself.
    """
    # A hand-written ``login(credentials)`` does not declare observe_mode, so
    # _accepted_login_kwargs rightly drops it -- and then nothing told
    # ``browser_session()`` the option was set, and ``--observe full`` wrote
    # no run at all for such a plugin (#411). The plugin instance carries it
    # instead, which needs no change to any plugin's signature.
    #
    # Narrowed to SitePlugin, which is where the attribute lives, rather
    # than adding it to CLIPluginProtocol: that protocol is @runtime_checkable
    # and discover_all_plugins() validates instances against it, so a data
    # member there would make any plugin not derived from SitePlugin fail
    # discovery. Nothing is lost -- browser_session() is a SitePlugin method,
    # so only a SitePlugin can ever read this.
    if not isinstance(plugin, SitePlugin):
        yield
        return
    before = plugin.observe_mode
    plugin.observe_mode = observe_mode
    try:
        yield
    finally:
        plugin.observe_mode = before


def _sign_in(
    prepared: PreparedLogin,
    login_callable: Callable[..., Any],
    headless: bool | None,
    observe_mode: str,
    while_signing_in: contextlib.AbstractContextManager[Any] | None,
) -> LoginOutcome:
    """:func:`sign_in`, before its text is scrubbed."""
    plugin = prepared.plugin
    target_name = prepared.target_name
    identifier = prepared.identifier
    login_kwargs = _accepted_login_kwargs(
        login_callable,
        headless=headless,
        observe_mode=observe_mode,
        session_name=target_name,
        account_identifier=identifier,
    )
    verdict = LoginVerdict()
    try:
        with (
            recording_login_verdict(verdict),
            _observing(plugin, observe_mode),
            while_signing_in or contextlib.nullcontext(),
            operating_session(target_name, identifier),
            login_saves() as write_saves,
        ):
            result = login_callable(prepared.credentials, **login_kwargs)
            # An awaitable back means an async login, whatever shape the callable
            # had (an async def, a sync wrapper or callable object around one, or
            # a custom awaitable), so it is run here rather than read as an
            # unexpected return.
            if inspect.isawaitable(result):
                # Suppress asyncio "Loop ... is closed" warning that fires when
                # asyncio.run() closes the event loop while nodriver's subprocess
                # handlers are still pending. Suppression covers the entire
                # asyncio.run() call because the warning fires during shutdown,
                # which is inseparable from the run() call itself.
                from graftpunk.logging import suppress_asyncio_noise

                with suppress_asyncio_noise():
                    result = asyncio.run(_awaited(result))
            if result is not False:
                write_saves()

        if result is False:
            return LoginOutcome("refused", verdict, migration=prepared.migration)
        if result is not True:
            with log_secrets(secrets_put_in(prepared.credentials)):
                LOG.warning(
                    "login_unexpected_return",
                    plugin=plugin.site_name,
                    result_type=type(result).__name__,
                    result=repr(result),
                )
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:  # noqa: BLE001 (the caller decides what a failed login does)
        module = _distribution.missing_browser_module(exc)
        error_text = text_or_type(exc)
        if module is None:
            with log_secrets(secrets_put_in(prepared.credentials)):
                LOG.exception(
                    "plugin_login_failed",
                    plugin=plugin.site_name,
                    error=error_text,
                    exc_type=type(exc).__name__,
                )
        return LoginOutcome(
            "raised",
            verdict,
            migration=prepared.migration,
            error_text=error_text,
            error_type=type(_original(exc)).__name__,
            error_reason="missing_browser" if module is not None else interruption_reason(exc),
            missing_module=module or "",
        )
    return _after_success(prepared, verdict)


def _after_success(prepared: PreparedLogin, verdict: LoginVerdict) -> LoginOutcome:
    """Check what a login that succeeded saved, and finish with a slot it supersedes.

    Advisory only: the login has already succeeded, so nothing here can turn it
    into a failed one. Each step gets its own try, so a storage hiccup in one
    costs that step's message alone.
    """
    plugin = prepared.plugin
    target_name = prepared.target_name
    identifier = prepared.identifier
    stored_before = prepared.stored_before
    migration = prepared.migration
    say = _Advisories()
    landed: bool | None = None
    legacy_record = _holds_legacy_record(plugin, target_name, stored_before)
    try:
        # A 1.24.0 record of a secret is replaced below; naming it in a
        # "recorded for" warning would print the secret (#293).
        if not legacy_record:
            _warn_if_slot_changes_hands_post(stored_before, identifier, target_name, say)
        # What prepare_login computed, not what landed: compare the slot across
        # the login, since the one pre-attempt fetch already captured it.
        # Existence alone would not answer it: a hand-written login caching
        # under self.session_name by hand now writes the bare base (#174),
        # and if the target slot happened to exist already from an earlier
        # login, an existence test would stay silent while the user keeps
        # using a stale session. Nor would modified_at, which another program
        # changes when it writes its cookies back during the login: login_id is
        # made anew by each save of a whole session, and by nothing else. A slot
        # without one was saved by a release before 1.48.2, so not by this login.
        # A pre-attempt fetch that failed leaves stored_before None; a slot that
        # exists afterwards is then taken as landed, because nothing here can
        # prove otherwise.
        say.info(f"Session name: {_TARGET}")
        stored_after = read_session_metadata(target_name)
        if stored_after is None:
            landed = False
        elif stored_before is None:
            landed = True
        else:
            login_id = stored_after.get("login_id")
            landed = login_id is not None and login_id != stored_before.get("login_id")
        if not landed:
            LOG.warning(
                "login_cached_outside_target_slot",
                plugin=plugin.site_name,
                target=target_name,
            )
            say.warn(
                f"Nothing was written to '{_TARGET}' by this login. If it "
                "caches by hand, call cache_login_session(self, session) or "
                "accept session_name and account_identifier keyword arguments."
            )
    except Exception as exc:  # noqa: BLE001 (advisory output: the login already succeeded)
        LOG.warning(
            "post_login_advisory_failed",
            stage="target_slot_check",
            plugin=plugin.site_name,
            session=target_name,
            error=str(exc),
            exc_type=type(exc).__name__,
        )
        if landed is None:
            say.warn(
                f"Could not confirm that this login saved '{_TARGET}': the session "
                "store could not be read."
            )

    if migration is not None and migration.action == "superseded":
        migration = _finish_superseded(plugin, migration, say, landed=landed is True)
    if legacy_record:
        _replace_legacy_record(plugin, target_name, identifier, say)
    return LoginOutcome(
        "ok", verdict, landed=landed, migration=migration, advisories=tuple(say.items)
    )


def _original(exc: BaseException) -> BaseException:
    """What the login raised: *exc*, or what it was raised from when it names a check
    for bots in place of the login's own error."""
    if isinstance(exc, PluginError) and exc._bot_check and exc.__cause__ is not None:
        return exc.__cause__
    return exc


def interruption_reason(exc: BaseException) -> Literal["bot_check", "timeout", "other"]:
    """Why a login raised *exc*. A check for bots is mostly found because a wait for the
    form ran out, so it is looked for first."""
    if any(isinstance(link, PluginError) and link._bot_check for link in _chain(exc)):
        return "bot_check"
    return "timeout" if is_timeout(exc) else "other"


def is_timeout(exc: BaseException) -> bool:
    """Whether *exc*, or an exception that led to it, is a timeout.

    By class name, since the browser and HTTP libraries each have a class of
    their own and the browser ones may not be installed. graftpunk's own waits for an
    element raise a ``PluginError`` that is marked.
    """
    return any(
        (isinstance(link, PluginError) and link._timed_out)
        or any(cls.__name__ in _TIMEOUT_CLASS_NAMES for cls in type(link).__mro__)
        for link in _chain(exc)
    )


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """*exc*, then what led to it, followed as ``_distribution.missing_browser_module`` does."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _accepted_login_kwargs(login_callable: Callable[..., Any], **candidates: Any) -> dict[str, Any]:
    """Keep only the kwargs ``login_callable`` declares as optional (or ``**kwargs``).

    Generated declarative logins accept ``headless`` and ``observe_mode``; a
    plugin's hand-written ``login(credentials)`` usually does not, and must
    not receive arguments it never asked for. A same-named *required*
    positional parameter does not count either: it would receive ``None``
    for an unset flag, which is not what such a signature means.
    """
    try:
        params = inspect.signature(login_callable).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidates)
    return {
        k: v
        for k, v in candidates.items()
        if k in params
        and (
            params[k].kind is inspect.Parameter.KEYWORD_ONLY
            or params[k].default is not inspect.Parameter.empty
        )
    }


async def _awaited(awaitable: Any) -> Any:
    """*awaitable*'s result: ``asyncio.run`` takes only a coroutine, and a login may
    return any awaitable."""
    return await awaitable


def _warn_if_slot_changes_hands_post(
    stored: dict[str, Any] | None,
    incoming_identifier: str | None,
    session_name: str,
    say: _Advisories,
) -> None:
    """Warn when a successful login overwrote a slot recorded for another account.

    The pure compare/emit half: :func:`prepare_login` performs the one
    pre-attempt metadata fetch, and :func:`sign_in` calls this only after success.
    Both identifiers must be present and unequal; a missing identifier on either
    side never warns (legacy slots, refresh writes). Note ``get_session_metadata`` returns
    ``dict | None`` -- read with ``.get``, never ``getattr``.
    """
    if not incoming_identifier:
        return
    stored_id = stored.get("account_identifier") if stored else None
    if stored_id and stored_id != incoming_identifier:
        LOG.warning(
            "session_slot_changing_account",
            session=session_name,
            stored=stored_id,
            incoming=incoming_identifier,
        )
        say.warn(
            f"Session '{_TARGET}' was recorded for {stored_id}; this login "
            f"replaces it as {incoming_identifier}."
        )


def _migrate_legacy_slot(
    plugin: CLIPluginProtocol,
    credentials: dict[str, str],
    target_name: str,
    identifier: str | None,
    say: _Advisories,
) -> LegacySlotMigration | None:
    """Deal with the slot graftpunk 1.24.0 named after a secret for these credentials (#293).

    Runs before the login attempt (see
    :func:`graftpunk.session_migration.migrate_legacy_account_slot`); a stale
    slot that must wait for the login is finished by :func:`_finish_superseded`.
    Advisory: a failure is logged and the login goes on. The old name is never
    printed or logged, since it holds the secret.
    """
    try:
        migration = migrate_legacy_account_slot(
            plugin.session_name,
            credentials,
            SECRET_KEYWORDS,
            target_name=target_name,
            identifier=identifier,
            observe_base_dir=OBSERVE_BASE_DIR,
            environ=os.environ,
            cwd=Path.cwd(),
            existing_names=list_sessions,
        )
    except Exception as exc:  # noqa: BLE001 (a migration hiccup must not block a login)
        LOG.warning(
            "legacy_account_slot_migration_failed",
            plugin=plugin.site_name,
            session=target_name,
            exc_type=type(exc).__name__,
        )
        return None
    if migration is not None:
        _report_before_login(migration, say)
    return migration


def _report_before_login(migration: LegacySlotMigration, say: _Advisories) -> None:
    """What the pre-login step did, naming the field and never the old name."""
    source = f"the {migration.source_field} field, which is not an account identifier"
    if migration.action == "superseded":
        if migration.problem:
            say.warn(migration.problem)
    else:
        _report_slot_outcome(migration, say)
    if migration.leftovers:
        base = split_session_name(migration.new_name)[0]
        one = migration.leftovers == 1
        count = "Another session" if one else f"{migration.leftovers} sessions"
        say.warn(
            f"{count} of {base} cached by graftpunk 1.24.0 or earlier "
            f"{'is' if one else 'are'} named after {source}, and gp cannot tell which "
            f"account {'it belongs' if one else 'each belongs'} to, so it leaves "
            f"{'it' if one else 'them'} alone. To remove one you no longer use, find its "
            "name with: gp session list, then run: gp session clear <name>"
        )


def _finish_superseded(
    plugin: CLIPluginProtocol, migration: LegacySlotMigration, say: _Advisories, *, landed: bool
) -> LegacySlotMigration:
    """Delete a superseded stale slot once the login has written its slot (#293). Advisory."""
    try:
        finished = finish_superseded_slot(
            migration, landed=landed, observe_base_dir=OBSERVE_BASE_DIR, cwd=Path.cwd()
        )
    except Exception as exc:  # noqa: BLE001 (advisory: the login already succeeded)
        LOG.warning(
            "legacy_account_slot_migration_failed",
            plugin=plugin.site_name,
            session=migration.new_name,
            exc_type=type(exc).__name__,
        )
        return migration
    _report_slot_outcome(finished, say)
    return finished


def _report_slot_outcome(migration: LegacySlotMigration, say: _Advisories) -> None:
    """What happened to the stale slot, if anything, and the pins that named it."""
    why = (
        f"its name came from the {migration.source_field} field, which is not an account identifier"
    )
    if migration.action == "renamed":
        say.info(f"Renamed this account's earlier session to '{_TARGET}': {why}.")
    elif migration.action == "deleted":
        say.info(f"Removed this account's earlier session: {why}.")
    elif migration.action == "kept" and migration.problem:
        say.warn(migration.problem.replace(f"'{migration.new_name}'", f"'{_TARGET}'"))
        return
    else:
        return
    if migration.pin_updated:
        say.info(f"Updated {SESSION_FILE_NAME} here to {_TARGET}.")
    if migration.env_pinned:
        say.warn(f"GRAFTPUNK_SESSION names the old session; set it to {_TARGET}.")
    say.info(f"If another directory pins the old session, run there: gp session use {_TARGET}")


def _holds_legacy_record(
    plugin: CLIPluginProtocol, target_name: str, stored: dict[str, Any] | None
) -> bool:
    """Whether *target_name* records a secret 1.24.0 took for the account (#293).

    That includes a slot whose own name is the recorded value: its record is
    kept, but it is still a secret, so it is not printed either. A check that
    fails answers True: it only withholds a warning that would otherwise print
    the recorded value, and the replacement after the login checks again.
    """
    try:
        return legacy_secret_field_of(plugin) is not None and records_legacy_secret(stored)
    except Exception as exc:  # noqa: BLE001 (advisory: never blocks a login)
        LOG.warning("legacy_record_check_failed", exc_type=type(exc).__name__)
        return True


def _replace_legacy_record(
    plugin: CLIPluginProtocol, target_name: str, identifier: str | None, say: _Advisories
) -> None:
    """After a successful login: make sure *target_name* no longer records a 1.24.0 secret."""
    try:
        secret_field = legacy_secret_field_of(plugin)
        replace_legacy_record(target_name, identifier, secret_field=secret_field)
        metadata = get_session_metadata(target_name)
    except Exception as exc:  # noqa: BLE001 (advisory: the login already succeeded)
        LOG.warning(
            "legacy_account_record_not_replaced",
            session=target_name,
            exc_type=type(exc).__name__,
        )
        say.warn(
            f"Could not replace the account recorded on '{_TARGET}' by an earlier "
            "graftpunk; the next successful login tries again."
        )
        return
    if records_legacy_secret(metadata):
        # Only a slot named after its own record gets here: it keeps the record.
        return
    say.info(
        f"Replaced the account recorded on '{_TARGET}': it came from the "
        f"{secret_field} field, which is not an account identifier."
    )
