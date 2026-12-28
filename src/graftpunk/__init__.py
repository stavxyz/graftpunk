"""graftpunk - Authenticated browser sessions, captured once and replayed over plain
HTTP: stealth login, encrypted at rest, pluggable storage.

Log in through a real browser once; graftpunk captures the authenticated session —
cookies, browser-fingerprinted headers, CSRF/API tokens — encrypts it at rest, and
replays it over plain HTTP from Python or a generated CLI, so a site's own XHR/JSON
endpoints become scriptable without a WebDriver in the loop.

This package provides:
- Encrypted browser session persistence
- Stealth browser automation
- Pluggable storage backends (local, Supabase, S3)
- Keepalive daemon for session maintenance
- Plugin architecture for site-specific commands

Example:
    >>> from graftpunk import BrowserSession, cache_session, load_session_for_api
    >>> session = BrowserSession(headless=False)
    >>> # Log in manually in the browser...
    >>> cache_session(session, "mysite")
    >>> # Later, use like an API:
    >>> api = load_session_for_api("mysite")
    >>> response = api.get("https://mysite.com/api/data")
"""

from importlib import import_module as _import_module
from typing import TYPE_CHECKING, Any

from graftpunk._distribution import install_command as _install_command
from graftpunk._distribution import installed as _installed_distribution
from graftpunk.backends import BrowserBackend, get_backend, list_backends, register_backend
from graftpunk.cache import (
    cache_session,
    clear_session_cache,
    get_session_metadata,
    list_sessions,
    list_sessions_with_metadata,
    load_session,
    load_session_for_api,
    load_session_for_api_from_bytes,
    load_session_for_api_resolved,
    update_session_status,
    validate_session_name,
)
from graftpunk.client import GraftpunkClient
from graftpunk.config import GraftpunkSettings, get_settings
from graftpunk.encryption import decrypt_data, encrypt_data, get_encryption_key
from graftpunk.exceptions import (
    AccountError,
    AmbiguousSessionError,
    BrowserError,
    EncryptionError,
    GraftpunkError,
    LoginError,
    LoginInterruptedError,
    LoginNotSavedError,
    LoginRefusedError,
    MissingEncryptionKeyError,
    NewerSessionRecord,
    RealSessionClassUnavailable,
    SessionExpiredError,
    SessionInvalidatedError,
    SessionNotFoundError,
    TokenExtractionError,
    TokenPatternMismatchError,
)
from graftpunk.graftpunk_session import get_role_headers, list_roles, register_role
from graftpunk.storage.base import SessionMetadata, SessionStorageBackend


def login_account(site: str, account: str, *, headless: bool | None = None) -> str:
    """Sign in to a named account of the accounts file and return its session's name.

    It does what ``gp <site> login --as <account>`` does for an account of that file,
    without printing or asking for anything::

        name = login_account("mysite", "store2", headless=True)
        with GraftpunkClient("mysite", session=name) as client:
            ...

    The file is read, and the account's commands are run, once for each call. No detail
    comes from the environment variables of a login without an account.

    The call blocks until the login has ended. Calls from several threads of a process
    run one at a time, except that a call still running when the login that started it
    ends can overlap an unrelated one. From a coroutine, call it in a thread
    (``await asyncio.to_thread(login_account, "mysite", "store2")``).

    A plugin's ``login()`` may sign in to another site with it, directly or, from an
    async ``login()``, through ``asyncio.to_thread``. It must not wait for a call made
    in a ``threading.Thread`` or with ``loop.run_in_executor``: those do not carry the
    context that tells such a call from an unrelated one, so the call waits for the
    ``login()`` that waits for it. The same goes for a call made in a thread or a task
    that an earlier login left running.

    Two protections depend on how a plugin's own ``login()`` is written:

    - The session saved before is kept until the login reports success when the plugin
      signs in through ``browser_session()``. A ``login()`` that calls ``cache_session``
      or ``cache_login_session`` itself replaces it at once, even if it then fails.
    - An observe run that ``browser_session()`` records is scrubbed by the shape of what
      is posted, and not by the account's values, which it is not given.

    graftpunk itself prints nothing here; what a plugin's own code prints, or logs with
    the standard library, is the plugin's. graftpunk's warnings go to its log, those
    about the saved session as ``login_advisory``.

    Args:
        site: The plugin's ``site_name``, or one of its aliases.
        account: The account's name in the accounts file.
        headless: Whether the login's browser is headless. None leaves it to the
            plugin. A login that does not take the choice logs
            ``login_headless_ignored``.

    Returns:
        The name of the session this login saved, for :class:`GraftpunkClient`.

    Raises:
        AccountError: The account is missing or incomplete, or the accounts file cannot
            be read. No sign-in was attempted.
        LoginRefusedError: The login reported failure. ``reason`` and ``url`` say why and
            on which page, when they are known.
        LoginInterruptedError: The login raised or called ``sys.exit``, or its session
            could not be stored. ``reason`` tells a timeout, a missing browser package,
            and a check for bots (``LoginConfig.bot_check``) from the rest.
        LoginNotSavedError: The login reported success, but it saved nothing under the
            account's session, or the store could not be read to confirm that it did.
        PluginError: There is no such site, it has no login, or its plugin cannot be read.
        ValueError: *account* cannot be the name of an account.
        RuntimeError: The call came from a running event loop.

        The first four are each a :class:`LoginError`, with ``site`` and ``account``, and
        are safe to log: they hold no secret of the login and no reference to the
        original error. When the login raised, graftpunk's log has that error's
        traceback without the secrets, but not where a ``sys.exit`` was called. An
        unexpected error while the account was read is logged by its type and where it
        was raised. A secret shorter than three characters is not recognized, and the name
        of the account's session is given whole, also when a secret is part of it.
    """
    # Imported here: importing graftpunk loads no login code.
    from graftpunk.login_api import login_account as run_login

    return run_login(site, account, headless=headless)


# The one owner of how graftpunk describes itself inside the package. The gp --help
# banner and the gp version panel derive from these; the module docstring above
# restates them in prose; pyproject.toml and README.md carry the only file-based
# copies, and tests/unit/test_project_description.py pins every surface to them.
DESCRIPTION = (
    "Authenticated browser sessions, captured once and replayed over plain HTTP: "
    "stealth login, encrypted at rest, pluggable storage."
)
LONG_DESCRIPTION = (
    "Log in through a real browser once; graftpunk captures the authenticated session "
    "— cookies, browser-fingerprinted headers, CSRF/API tokens — encrypts it at rest, "
    "and replays it over plain HTTP from Python or a generated CLI, so a site's own "
    "XHR/JSON endpoints become scriptable without a WebDriver in the loop."
)

# Browser-only symbols, resolved lazily by __getattr__ below. Declared here so
# type checkers and IDEs still see them (PEP 562 lazy attributes are invisible to
# static analysis otherwise).
if TYPE_CHECKING:
    from graftpunk.session import BrowserSession
    from graftpunk.stealth import create_stealth_driver

_LAZY_BROWSER_SYMBOLS = {
    "BrowserSession": ("graftpunk.session", "BrowserSession"),
    "create_stealth_driver": ("graftpunk.stealth", "create_stealth_driver"),
}


def __getattr__(name: str) -> Any:  # PEP 562 lazy attribute loading
    """Lazy-load browser-only symbols so `import graftpunk` works without the
    browser stack (selenium/requestium/etc.) installed — e.g. under Pyodide.

    A missing browser stack is reported as an ImportError naming the extra to
    install. Without that translation the caller sees the raw transitive failure
    (``No module named 'httpie'``), which names a package they never asked for
    and gives no hint that the browser stack is the fix. The message names the
    install command for the installed distribution
    (``pip install 'graftpunk-lite[browser]'`` on graftpunk-lite).

    Note: ImportError (not AttributeError) is deliberate — this is a missing
    dependency, and ``except ImportError`` is what callers reach for. The
    trade-off is that ``hasattr(graftpunk, "BrowserSession")`` propagates rather
    than returning False, so probe for the browser stack with try/except
    ImportError instead of hasattr. (The two cannot both be satisfied:
    ImportError and AttributeError have incompatible C layouts and cannot be
    combined into one exception class.)
    """
    target = _LAZY_BROWSER_SYMBOLS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr = target
    try:
        module = _import_module(module_name)
    except ImportError as exc:
        raise ImportError(
            f"graftpunk.{name} requires the browser automation stack, which is not "
            f"installed. Install it with: {_install_command('browser')}"
        ) from exc
    return getattr(module, attr)


def __dir__() -> list[str]:
    """Include the lazily-loaded browser symbols in dir()/tab-completion.

    PEP 562 ``__getattr__`` does not feed ``dir()``, so without this the two
    browser symbols silently disappear from introspection.
    """
    return sorted(set(globals()) | set(_LAZY_BROWSER_SYMBOLS))


# Single source of truth: the version lives in pyproject.toml and is read back
# from the installed package metadata (graftpunk's or graftpunk-lite's, which
# share it). There is no literal to bump (or forget), so __version__ can never
# drift from the packaged version.
_installed = _installed_distribution()
# None: running from a source tree without an install.
__version__ = _installed[1] if _installed else "0.0.0+unknown"

__all__ = [
    # Version and description
    "__version__",
    "DESCRIPTION",
    "LONG_DESCRIPTION",
    # Python API
    "GraftpunkClient",
    "login_account",
    # Session management
    "BrowserSession",
    "create_stealth_driver",
    # Browser backends
    "BrowserBackend",
    "get_backend",
    "list_backends",
    "register_backend",
    # Header roles
    "register_role",
    "list_roles",
    "get_role_headers",
    # Cache operations
    "cache_session",
    "load_session",
    "load_session_for_api",
    "load_session_for_api_from_bytes",
    "load_session_for_api_resolved",
    "list_sessions",
    "list_sessions_with_metadata",
    "clear_session_cache",
    "get_session_metadata",
    "update_session_status",
    "validate_session_name",
    # Encryption
    "encrypt_data",
    "decrypt_data",
    "get_encryption_key",
    # Storage
    "SessionMetadata",
    "SessionStorageBackend",
    # Configuration
    "GraftpunkSettings",
    "get_settings",
    # Exceptions
    "GraftpunkError",
    "AccountError",
    "AmbiguousSessionError",
    "BrowserError",
    "LoginError",
    "LoginInterruptedError",
    "LoginNotSavedError",
    "LoginRefusedError",
    "SessionExpiredError",
    "SessionNotFoundError",
    "EncryptionError",
    "MissingEncryptionKeyError",
    "NewerSessionRecord",
    "RealSessionClassUnavailable",
    "TokenExtractionError",
    "SessionInvalidatedError",
    "TokenPatternMismatchError",
]
