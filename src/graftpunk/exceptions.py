"""Custom exceptions for graftpunk package."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal


class GraftpunkError(Exception):
    """Base exception class for all graftpunk errors."""


class BrowserError(GraftpunkError):
    """Raised when browser automation or interaction fails."""


class ChromeDriverError(BrowserError):
    """Raised when ChromeDriver initialization or version mismatch occurs."""


class SessionExpiredError(GraftpunkError):
    """A *cached* session could not be loaded: expired TTL, or it failed to decrypt/deserialize.

    Raised by the cache and storage layers. For a session that loads fine but is
    no longer authenticated against the site, see :class:`SessionInvalidatedError`.
    """


class NewerSessionRecord(GraftpunkError):  # noqa: N818 - the stored format's names
    """A stored session record has a version newer than this release reads.

    Never reported as an expired session, and never written over by a
    write-back (``update_session_cookies``, ``copy_session``): the newer
    release that wrote it can still read it. A fresh save, such as a login,
    replaces it as it replaces any stored session.
    """

    def __init__(self, version: int) -> None:
        self.version = version
        super().__init__(
            f"This session was stored as session record version {version}, which this "
            "release of graftpunk cannot read. Upgrade graftpunk to load it."
        )


class InvalidSessionRecord(GraftpunkError):  # noqa: N818 - the stored format's names
    """Stored bytes start as a session record but are not a valid one.

    Internal to the record codec: the public loaders report it as
    :class:`SessionExpiredError`, as they report a corrupt pickle.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Not a valid session record: {reason}")


class RealSessionClassUnavailable(ImportError):  # noqa: N818 - the stored format's names
    """The class a stored session needs to load as itself cannot be imported.

    An ``ImportError``, so code that caught the ``ImportError`` a missing
    browser stack raised before keeps catching it.
    """


class SessionNotFoundError(GraftpunkError):
    """Raised when no cached session can be found for the requested key."""


class EncryptionError(GraftpunkError):
    """Raised when encryption or decryption operations fail."""


class MissingEncryptionKeyError(EncryptionError):
    """Raised when no session key exists and graftpunk must not generate one.

    Distinct from a key that is present but wrong: a missing key is fixed by
    copying the key or passing ``key=``, never by clearing sessions, so the
    session loaders pass it through instead of reporting the session as
    expired (#196).
    """


class StorageError(GraftpunkError):
    """Raised when a storage backend operation fails."""


class SessionNotFullyClearedError(StorageError):
    """A slot's delete went through without error but left some of its files.

    Attributes:
        removed: The keys or paths that were deleted.
        remaining: The keys or paths listed for the delete and still there.
    """

    def __init__(self, name: str, removed: list[str], remaining: list[str]) -> None:
        self.name = name
        self.removed = list(removed)
        self.remaining = list(remaining)
        super().__init__(
            f"Session '{name}' kept {len(self.remaining)} file(s) after the delete: "
            + ", ".join(self.remaining)
        )


class PluginError(GraftpunkError):
    """Raised when plugin loading or execution fails."""

    # Set on one that says a wait ran out (login_run.is_timeout). A subclass or a
    # TimeoutError as its cause would change what callers of the wait have caught so far.
    _timed_out: bool = False
    # Set on one that says the site showed a check for bots (plugins/login_bot_check.py).
    _bot_check: bool = False


class CommandError(PluginError):
    """Expected command failure with a user-facing message.

    Plugin authors raise this for anticipated errors (validation failures,
    business rule violations). The framework displays user_message cleanly
    without traceback.

    Example:
        raise CommandError("Amount must be positive")
    """

    def __init__(self, user_message: str) -> None:
        self.user_message = user_message
        super().__init__(user_message)


class SessionRejectedError(CommandError):
    """A command's live request was refused by the site: 401, 403, or a login page on a 2xx.

    Distinct from :class:`SessionExpiredError` (the cached blob itself
    failed to load) and :class:`SessionInvalidatedError` (token extraction
    found the site wants a fresh login): this one means a request the
    session actually sent came back rejected.
    """

    def __init__(self, plugin_name: str, method: str, path: str, status: int) -> None:
        self.plugin_name = plugin_name
        self.method = method
        self.path = path
        self.status = status
        super().__init__(
            f"The site rejected the cached session ({status} on {method} {path}). "
            f"Run: gp {plugin_name} login"
        )


class HTTPStatusError(CommandError):
    """``request_json`` or ``request_text`` got a 4xx or 5xx other than 401 and 403.

    Carries ``status`` so a plugin can treat one status differently from
    another without reading it back out of the message. 429 raises
    :class:`RateLimitedError` and 500, 502, 503 and 504 raise
    :class:`SiteServerError`, both subclasses of this one.
    """

    def __init__(self, method: str, path: str, status: int, advice: str = "") -> None:
        self.method = method
        self.path = path
        self.status = status
        message = f"{method} {path} returned {status}"
        super().__init__(f"{message}: {advice}" if advice else message)


# The longest Retry-After wait reported, in seconds (one day). A longer one is
# treated as unusable: a site asking for days is better read as "a while" than
# as a number the user cannot act on.
MAX_RETRY_AFTER = 86400


class RateLimitedError(HTTPStatusError):
    """A 429: the site is limiting how often the session may ask.

    ``retry_after`` is the wait the site asked for, in whole seconds, read from
    a ``Retry-After`` header given as seconds or as an HTTP date; ``None`` when
    the response carried no usable one, including a wait over
    ``MAX_RETRY_AFTER`` (one day) or below zero.
    """

    def __init__(self, method: str, path: str, retry_after: int | None) -> None:
        if retry_after is not None and not 0 <= retry_after <= MAX_RETRY_AFTER:
            retry_after = None
        self.retry_after = retry_after
        if retry_after is None:
            when = "Wait a while and try again."
        elif retry_after == 0:
            when = "Try again now."
        else:
            when = f"Try again in {_duration(retry_after)}."
        super().__init__(method, path, 429, f"the site is rate limiting requests. {when}")


class SiteServerError(HTTPStatusError):
    """A 500, 502, 503 or 504: the site failed to answer, not the request."""

    def __init__(self, method: str, path: str, status: int) -> None:
        super().__init__(method, path, status, "the site is having trouble. Try again later.")


def _duration(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds} second{'s' if seconds != 1 else ''}"
    minutes = -(-seconds // 60)
    if minutes < 120:
        return f"{minutes} minutes"
    return f"{-(-minutes // 60)} hours"


class UnexpectedResponseError(CommandError):
    """``request_json`` got a 2xx whose body is neither JSON nor a login page."""

    def __init__(self, method: str, path: str, content_type: str) -> None:
        self.method = method
        self.path = path
        self.content_type = content_type
        super().__init__(f"{method} {path} returned {content_type or 'no content type'}, not JSON")


class LoginError(GraftpunkError):
    """A login to a named account did not end with a saved session.

    :func:`graftpunk.login_account` raises one of the four subclasses. Each is safe to
    log: it holds none of the login's secrets and no reference to the original error.

    Attributes:
        site: The plugin's ``site_name``, or empty when the problem is not one site's.
        account: The account's name, or empty likewise.
    """

    def __init__(self, message: str, *, site: str = "", account: str = "") -> None:
        super().__init__(message)
        self.site = site
        self.account = account


class AccountError(LoginError):
    """An account is missing or incomplete, or the accounts file cannot be read.

    No sign-in was attempted.

    Attributes:
        field: The login field that has no usable value, when that is the problem.
    """

    def __init__(
        self, message: str, *, site: str = "", account: str = "", field: str | None = None
    ) -> None:
        super().__init__(message, site=site, account=account)
        self.field = field


class LoginRefusedError(LoginError):
    """The login ran and reported failure: it returned False.

    Attributes:
        reason: Why, or empty when the login did not say.
        url: The page the login ended on, or empty when it is not known.
    """

    def __init__(
        self, message: str, *, site: str = "", account: str = "", reason: str = "", url: str = ""
    ) -> None:
        super().__init__(message, site=site, account=account)
        self.reason = reason
        self.url = url


class LoginInterruptedError(LoginError):
    """The login could not run to its end, or its session could not be stored.

    Attributes:
        reason: ``"timeout"``, ``"missing_browser"`` (the browser packages are not
            installed), ``"bot_check"`` (the page showed the text the plugin declares as
            ``LoginConfig.bot_check``), or ``"other"``.
        original_type: The name of the original error's type. Empty when there was
            none: a missing browser package can be found before the login starts.
    """

    def __init__(
        self,
        message: str,
        *,
        site: str = "",
        account: str = "",
        reason: Literal["timeout", "missing_browser", "bot_check", "other"] = "other",
        original_type: str = "",
    ) -> None:
        super().__init__(message, site=site, account=account)
        self.reason = reason
        self.original_type = original_type


class LoginNotSavedError(LoginError):
    """The login reported success, but no session it saved was found for the account.

    The message says when that is because the session store could not be read.
    """


class KeepaliveError(GraftpunkError):
    """Raised when a keepalive operation fails."""


class MFARequiredError(GraftpunkError):
    """Multi-factor authentication is required to proceed.

    This exception should be raised by site plugins when login fails
    due to an MFA challenge that cannot be automatically resolved.

    Attributes:
        mfa_type: Type of MFA required (e.g., 'totp', 'sms', 'email', 'push').
        message: Human-readable message describing the MFA requirement.
    """

    def __init__(self, message: str = "MFA is required", mfa_type: str | None = None) -> None:
        """Initialize MFARequiredError.

        Args:
            message: Human-readable error message.
            mfa_type: Type of MFA required (optional).
        """
        super().__init__(message)
        self.mfa_type = mfa_type
        self.message = message


class TokenExtractionError(GraftpunkError, ValueError):
    """A token could not be extracted from the page, response or cookie jar.

    Also a ``ValueError``, permanently: earlier releases raised plain
    ``ValueError`` here, and dropping the base would be a fresh breaking change
    with nothing to gain. Catch the subtypes to tell a stale session from
    configuration drift:

    - :class:`SessionInvalidatedError` — re-login and retry.
    - :class:`TokenPatternMismatchError` — the site changed; fix the Token config.

    Browser-mode extraction failures raise this base class: by the time the
    batch comes back empty the cause (a redirect to the login page, or a
    pattern that no longer matches the rendered page) is not distinguishable
    without inspecting the page, so neither subtype would be honest.
    """


class SessionInvalidatedError(TokenExtractionError):
    """A cookie the token is read from is absent from the session.

    Raised for ``source="cookie"`` tokens. That is the one extraction failure
    graftpunk can attribute to the session itself; it is recoverable by a
    fresh login, not by retrying with the same session. (A mistyped
    ``cookie_name`` produces the same signal — check the Token config if a
    re-login does not help.) Distinct from :class:`SessionExpiredError`, which
    is about the *cached* session failing to load at all.
    """


class TokenPatternMismatchError(TokenExtractionError):
    """The configured page pattern or response header is not in what the site returned.

    Raised for ``source="page"`` and ``source="response_header"`` tokens in
    HTTP mode. The most likely cause is that the site changed and the Token
    configuration needs an update; a missing header can occasionally mean the
    server no longer serves the authenticated response, so if updating the
    config does not help, try a fresh login.
    """


class AmbiguousSessionError(GraftpunkError):
    """Several cached sessions match a plugin and none was selected.

    Pick one with ``--session``, the ``GRAFTPUNK_SESSION`` env var, or
    ``gp session use``.
    """

    def __init__(self, base_name: str, candidates: Sequence[str]) -> None:
        self.base_name = base_name
        self.candidates = list(candidates)
        names = ", ".join(candidates)
        super().__init__(f"Several sessions cached for '{base_name}': {names}. Pick one.")
