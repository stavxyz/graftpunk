"""CSRF token and dynamic header extraction for authenticated sessions."""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

import requests

from graftpunk.browser_launch import (
    NodriverBrowserHandle,
    arm_termination_handlers,
    browser_connect_failure_message,
    prepare_browser_launch,
)
from graftpunk.cdp_wait import answer_by
from graftpunk.chrome_orphans import base_browser_args, remove_browser_temp_profile
from graftpunk.dialogs import answer_dialogs, answer_dialogs_in_new_tabs, close_dialogs_in_new_tabs
from graftpunk.exceptions import (
    SessionInvalidatedError,
    TokenExtractionError,
    TokenPatternMismatchError,
)
from graftpunk.logging import get_logger
from graftpunk.page_values import PageValueKind, page_values, skipped_region_mentioning

# isort: off
# Re-exported for two reasons: a pickle names `graftpunk.tokens.CachedToken`, and
# `plugins/login_engine.py` and programs outside graftpunk import these names from
# here (the two identity names were importable here through 1.44.0). Guarded by
# test_session_format_modules.
from graftpunk.session_identity import (
    GP_ACCOUNT_ATTR as GP_ACCOUNT_ATTR,
    GP_SESSION_NAME_ATTR as GP_SESSION_NAME_ATTR,
)
from graftpunk.session_riders import (
    _CACHE_ATTR as _CACHE_ATTR,
    _CSRF_ORIGIN_ATTR as _CSRF_ORIGIN_ATTR,
    _CSRF_TOKENS_ATTR as _CSRF_TOKENS_ATTR,
    _HEADER_ROLE_ORIGINS_ATTR as _HEADER_ROLE_ORIGINS_ATTR,
    _HEADER_ROLES_ATTR as _HEADER_ROLES_ATTR,
    _MEMORY_ONLY_SESSION_RIDER_ATTRS as _MEMORY_ONLY_SESSION_RIDER_ATTRS,
    PICKLED_SESSION_RIDER_ATTRS as PICKLED_SESSION_RIDER_ATTRS,
    SESSION_RIDER_ATTRS as SESSION_RIDER_ATTRS,
    SESSION_RIDER_DEFAULTS as SESSION_RIDER_DEFAULTS,
    CachedToken as CachedToken,
)

# isort: on
from graftpunk.signals import register_live_browser, unregister_live_browser

LOG = get_logger(__name__)

# Polling constants for browser-based token extraction.
# Tokens may not appear immediately (e.g. anti-bot challenges, lazy-rendered pages);
# each token's Token.wait says how long its page is read for it.
_TOKEN_POLL_INTERVAL = 0.5  # seconds between reads of the page
_TOKEN_NAV_TIMEOUT = 30  # seconds: per-URL max for navigation, before the tokens' wait
_TOKEN_WAIT_DEFAULT = 3.0
# A bound so a typo cannot hold a command for an hour.
_TOKEN_WAIT_MAX = 120.0


class _BrowserExtractionNeeded(Exception):  # noqa: N818 — internal control flow signal, not an error
    """Raised when a token requires browser-based extraction.

    This is an internal signal used by ``extract_token()`` to tell
    ``prepare_session()`` that this token should be batched into the
    browser extraction pass. Not a user-facing error.
    """


async def nodriver_start(*, headless: bool = True) -> Any:
    """Start a nodriver browser instance.

    Thin wrapper to isolate the nodriver import for testability.
    Retries on connection failure, matching NoDriverBackend._start_async().

    The switches are ``base_browser_args()``, the same list the other two
    launch sites start from, so this browser carries the owner marker that
    makes it identifiable as graftpunk's if it is ever orphaned (#96).
    """
    import nodriver

    max_attempts = 3
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await nodriver.start(
                headless=headless,
                sandbox=False,
                browser_args=await asyncio.to_thread(base_browser_args),
            )
        except Exception as exc:
            last_exc = exc
            if "Failed to connect to browser" not in str(exc):
                raise
            if attempt < max_attempts:
                LOG.warning(
                    "nodriver_start_retry",
                    attempt=attempt,
                    max_attempts=max_attempts,
                )
                await asyncio.sleep(1.0 * attempt)

    raise RuntimeError(browser_connect_failure_message(max_attempts)) from last_exc


def _deregister_nodriver_browser(browser: Any) -> None:
    """Remove browser from nodriver's global registry to prevent atexit noise."""
    try:
        from nodriver.core.util import get_registered_instances

        get_registered_instances().discard(browser)
    except Exception:  # noqa: BLE001 — best-effort cleanup
        LOG.debug("deregister_nodriver_browser_failed", exc_info=True)


def _read_tokens(
    tokens: list[Token],
    html: str,
    results: dict[str, str],
    url: str,
    log_prefix: str,
) -> list[Token]:
    """Read each of *tokens* from *html* into *results*; return those not there."""
    unmatched = []
    for token in tokens:
        value = read_page_token(token, html)
        if value is None:
            unmatched.append(token)
        else:
            results[token.name] = value
            LOG.info(f"{log_prefix}_extracted", name=token.name, url=url)
    return unmatched


def _waited_out(tokens: list[Token], waited: float) -> tuple[list[Token], list[Token]]:
    """Split *tokens* into those still waited for after *waited* seconds and
    those whose ``wait`` has passed."""
    return [t for t in tokens if t.wait > waited], [t for t in tokens if t.wait <= waited]


def _not_found(tokens: list[Token], url: str, log_prefix: str, **extra: Any) -> None:
    for token in tokens:
        LOG.warning(f"{log_prefix}_pattern_not_found", name=token.name, url=url, **extra)


def _group_wait(tokens: list[Token]) -> float:
    return max(t.wait for t in tokens)


class _PageDeadlineError(TimeoutError):
    """The page's deadline passed during the reads; ``results`` holds the tokens
    read on it before then, which the caller keeps."""

    def __init__(self, results: dict[str, str]) -> None:
        super().__init__("page token read deadline")
        self.results = results


async def _poll_for_tokens(
    tab: Any,
    tokens: list[Token],
    url: str,
    log_prefix: str,
    *,
    end: float,
) -> dict[str, str]:
    """Read the tab's page for *tokens* until each is found or its ``wait`` has
    passed: at once, then every ``_TOKEN_POLL_INTERVAL`` seconds.

    Args:
        tab: Nodriver tab to extract content from.
        tokens: List of tokens to extract from this page.
        url: Full URL (for logging).
        log_prefix: Log event prefix ("browser_token" or "login_token").
        end: The loop time by which the page must have been read; a read or
            pause still running there is abandoned without being cancelled
            (:func:`graftpunk.cdp_wait.answer_by`).

    Returns:
        Mapping of successfully extracted token names to values.

    Raises:
        TimeoutError: *end* passed; its ``results`` attribute holds the tokens
            read before then.
    """
    loop = asyncio.get_running_loop()
    start = loop.time()
    paused = 0.0
    results: dict[str, str] = {}
    unmatched = list(tokens)
    while unmatched:
        try:
            content = await answer_by(tab.get_content(), end=end)
        except TimeoutError:
            raise _PageDeadlineError(results) from None
        unmatched = _read_tokens(unmatched, content, results, url, log_prefix)
        # Time waited is the clock's, or the pauses' when those are longer, so a
        # pause that returns early cannot turn the poll into a busy loop.
        unmatched, given_up = _waited_out(unmatched, max(loop.time() - start, paused))
        _not_found(given_up, url, log_prefix)
        if not unmatched:
            break
        try:
            await answer_by(tab.sleep(_TOKEN_POLL_INTERVAL), end=end)
        except TimeoutError:
            raise _PageDeadlineError(results) from None
        paused += _TOKEN_POLL_INTERVAL
    return results


def _poll_page_tokens_sync(
    read_html: Callable[[], str],
    tokens: list[Token],
    url: str,
    log_prefix: str,
    *,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> dict[str, str]:
    """:func:`_poll_for_tokens` for a synchronous browser (Selenium's
    ``driver.page_source``): *read_html* is called at once, then every
    ``_TOKEN_POLL_INTERVAL`` seconds, until each token is found or its
    ``wait`` has passed. *clock* and *sleep* default to ``time.monotonic``
    and ``time.sleep``, looked up per call so a patch of either applies."""
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    start = clock()
    paused = 0.0
    results: dict[str, str] = {}
    unmatched = list(tokens)
    while unmatched:
        unmatched = _read_tokens(unmatched, read_html(), results, url, log_prefix)
        unmatched, given_up = _waited_out(unmatched, max(clock() - start, paused))
        _not_found(given_up, url, log_prefix)
        if not unmatched:
            break
        sleep(_TOKEN_POLL_INTERVAL)
        paused += _TOKEN_POLL_INTERVAL
    return results


# The HTTP status of the tab's document, from the navigation timing entry's
# responseStatus (read as 403 from Chrome 158, headless, on 2026-11-27); 0 when
# the page has no such entry or the entry has no status.
_PAGE_STATUS_JS = (
    "(function () { var e = performance.getEntriesByType('navigation')[0];"
    " return (e && e.responseStatus) || 0; })()"
)
_PAGE_STATUS_READ_S = 5.0


async def _page_error_status(tab: Any, *, within: float = _PAGE_STATUS_READ_S) -> int | None:
    """The HTTP error status (400 or above) the tab's page was answered with, or
    None for a success, a status that cannot be read, or no answer in *within*
    seconds (the read is then abandoned, not cancelled: graftpunk.cdp_wait)."""
    try:
        end = asyncio.get_running_loop().time() + within
        status = await answer_by(tab.evaluate(_PAGE_STATUS_JS, return_by_value=True), end=end)
    except Exception as exc:  # noqa: BLE001 - the status only words the error; any failure leaves it unknown
        LOG.debug("browser_token_page_status_unread", error=str(exc), exc_type=type(exc).__name__)
        return None
    if isinstance(status, int) and not isinstance(status, bool) and status >= 400:
        return status
    return None


async def _extract_tokens_browser(
    session: requests.Session,
    tokens: list[Token],
    base_url: str,
    *,
    headless: bool = True,
    http_errors: dict[str, int] | None = None,
) -> dict[str, str]:
    """Extract multiple tokens using a single nodriver browser session.

    Starts one nodriver browser, headless unless *headless* is False, injects
    session cookies, and navigates to each unique page_url to extract tokens.
    Tokens sharing a page_url are extracted from a single navigation.

    Args:
        session: Authenticated requests.Session with cookies to inject.
        tokens: List of ``page`` Token configs to extract.
        base_url: Plugin's base URL for resolving relative page_url paths.
        headless: ``TokenConfig.headless``.
        http_errors: Filled with each page URL whose tokens were not all read
            and whose document was answered with an HTTP error status, and
            that status.

    Returns:
        Mapping of token name to extracted value. Missing keys indicate
        extraction failure for that specific token.
    """
    from graftpunk.session import inject_cookies_to_nodriver

    by_url: dict[str, list[Token]] = defaultdict(list)
    for token in tokens:
        by_url[token.page_url].append(token)

    # End the Chromes earlier runs left behind before adding one more (#96).
    # This site launches nodriver directly rather than through
    # NoDriverBackend, so it calls the same helpers the backend does. It runs
    # on a worker thread: the sweep shells out to ps and sleeps through a
    # grace period. Nothing is printed, because a plugin's token refresh has
    # no user watching it.
    report = await asyncio.to_thread(prepare_browser_launch)
    if report:
        LOG.info(
            "chrome_orphans_cleaned",
            reaped=len(report.reaped),
            profiles_removed=len(report.profiles_removed),
        )

    try:
        browser = await nodriver_start(headless=headless)
    except Exception as exc:
        if headless:
            raise
        # A visible browser needs a display, which a cron job or a CI runner
        # may not have; say which setting asked for one.
        names = ", ".join(t.name for t in tokens)
        raise TokenExtractionError(
            f"Could not start the visible browser that TokenConfig(headless=False) asks for "
            f"to read token(s) {names}: {exc}. On a machine without a display, set "
            "TokenConfig(headless=True)."
        ) from exc
    handle = NodriverBrowserHandle(browser)
    register_live_browser(handle)
    try:
        tab = browser.main_tab
        # Nobody watches a command's token read, headless or not, so nobody can
        # answer a page's alert; one left open stops the page and every DevTools
        # call to it (#320). Browser.get navigates the first page target, which
        # main_tab may not be on nodriver 0.48.
        await answer_dialogs(browser.tabs[0] if browser.tabs else tab)
        await answer_dialogs_in_new_tabs(browser)
        injected, _skipped = await inject_cookies_to_nodriver(tab, session.cookies)
        LOG.debug("token_extraction_cookies_injected", count=injected)

        results: dict[str, str] = {}

        for page_url, token_group in by_url.items():
            url = f"{base_url.rstrip('/')}{page_url}"
            try:
                # Not asyncio.timeout: the browser is used again for the next page
                # (graftpunk.cdp_wait says why a cancelled call would hang it).
                budget = _TOKEN_NAV_TIMEOUT + _group_wait(token_group)
                end = asyncio.get_running_loop().time() + budget
                tab = await answer_by(browser.get(url), end=end)
                extracted = await _poll_for_tokens(tab, token_group, url, "browser_token", end=end)
                results.update(extracted)
                if http_errors is not None and any(t.name not in results for t in token_group):
                    # Read after the full wait, not before: a challenge page can
                    # answer 403 and then load the real page with its token.
                    status = await _page_error_status(tab)
                    if status is not None:
                        http_errors[url] = status
                        LOG.warning(
                            "browser_token_page_http_error",
                            url=url,
                            status=status,
                            headless=headless,
                        )
            except TimeoutError as exc:
                # A deadline during the reads keeps what they read (1.45.0 lost it).
                results.update(getattr(exc, "results", {}))
                LOG.warning(
                    "browser_token_navigation_timeout",
                    url=url,
                    timeout=budget,
                    token_count=len(token_group),
                )
                continue
            except Exception as exc:  # noqa: BLE001 — per-URL isolation; nodriver raises varied exception types
                LOG.warning(
                    "browser_token_navigation_failed",
                    url=url,
                    error=str(exc),
                    exc_type=type(exc).__name__,
                    token_count=len(token_group),
                )
                continue

        return results
    finally:
        # The releases sit behind the stop in a finally, so a stop that raises
        # still leaves both registries clean and the temp profile gone.
        # nodriver deletes that directory only from the atexit handler that
        # iterates the registry the deregister call removes this browser from,
        # so without the last call every token extraction leaks one directory
        # (#96).
        from graftpunk.backends.nodriver import reap_stopped_chrome

        # Read before the stop, which sets it to None when it cannot signal Chrome.
        proc = getattr(browser, "_process", None)
        try:
            # Before Chrome ends, on the loop the answerer's listener runs on (#353).
            await close_dialogs_in_new_tabs(browser)
        finally:
            try:
                browser.stop()
            finally:
                try:
                    await reap_stopped_chrome(proc)
                finally:
                    _deregister_nodriver_browser(browser)
                    unregister_live_browser(handle)
                    remove_browser_temp_profile(browser)


async def extract_tokens_from_tab(
    tab: Any,
    tokens: list[Token],
    base_url: str,
) -> dict[str, str]:
    """Extract tokens using an already-open browser tab.

    Used during login to piggyback on the existing browser session
    rather than launching a separate browser for token extraction.

    Args:
        tab: An open nodriver tab with authenticated session.
        tokens: List of Token configs to extract (page-source tokens only).
        base_url: Plugin's base URL for resolving relative page_url paths.

    Returns:
        Mapping of token name to extracted value.
    """
    by_url: dict[str, list[Token]] = defaultdict(list)
    for token in tokens:
        if token.source == "page":
            by_url[token.page_url].append(token)

    results: dict[str, str] = {}
    for page_url, token_group in by_url.items():
        url = f"{base_url.rstrip('/')}{page_url}"
        try:
            # Not asyncio.timeout: the login goes on to read cookies from this
            # browser (graftpunk.cdp_wait says why a cancelled call would hang it).
            budget = _TOKEN_NAV_TIMEOUT + _group_wait(token_group)
            end = asyncio.get_running_loop().time() + budget
            tab = await answer_by(tab.browser.get(url), end=end)
            extracted = await _poll_for_tokens(tab, token_group, url, "login_token", end=end)
            results.update(extracted)
        except TimeoutError as exc:
            # A deadline during the reads keeps what they read (1.45.0 lost it).
            results.update(getattr(exc, "results", {}))
            LOG.warning(
                "login_token_extraction_timeout",
                url=url,
                timeout=budget,
                token_count=len(token_group),
            )
            continue
        except Exception as exc:  # noqa: BLE001 — per-URL isolation; best-effort during login
            LOG.warning(
                "login_token_extraction_failed",
                url=url,
                error=str(exc),
                exc_type=type(exc).__name__,
                token_count=len(token_group),
            )
            continue

    return results


@dataclass(frozen=True)
class Token:
    """Configuration for extracting a dynamic token from a web page or session."""

    name: str  # Header name to inject (e.g. "CSRFToken")
    source: Literal["page", "cookie", "response_header"]
    pattern: str | None = None  # Regex with capture group (for "page" source)
    cookie_name: str | None = None  # Cookie name (for "cookie" source)
    response_header: str | None = None  # Response header (for "response_header" source)
    page_url: str = "/"  # URL to fetch for extraction (for "page" source)
    cache_duration: float = 300  # Cache TTL in seconds
    extraction: Literal["http", "browser", "auto"] = "auto"
    # Extraction strategy (only applies to page and response_header sources):
    #   source="cookie"           -> extraction is ignored (always direct lookup)
    #   source="page"             -> "http": requests only, "browser": nodriver only,
    #                                "auto": try HTTP then fall back to browser
    #   source="response_header"  -> same as "page"
    # A "page" token built by from_meta_tag or from_hidden_input names the element
    # instead of a pattern, read by graftpunk.page_values: the reader the digest
    # pairs a header with, so the value extracted is the value it compared (#369).
    element: PageValueKind | None = None
    element_name: str | None = None
    # Seconds a browser read polls the page for this token before giving up
    # (a command's browser fallback and a login's read). A cookie token is never
    # read in a browser, nor is a response_header token without a pattern.
    wait: float = _TOKEN_WAIT_DEFAULT

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("Token.name must be non-empty")
        if self.source not in ("page", "cookie", "response_header"):
            raise ValueError(
                f"Token.source must be 'page', 'cookie', or 'response_header', got {self.source!r}"
            )
        if self.element is not None:
            if self.source != "page" or self.pattern or not self.element_name:
                raise ValueError(
                    "Token with element requires source='page', an element_name, and no pattern"
                )
            if self.element not in ("meta", "hidden_input"):
                raise ValueError(
                    f"Token.element must be 'meta' or 'hidden_input', got {self.element!r}"
                )
        elif self.source == "page" and not self.pattern:
            raise ValueError("Token with source='page' requires a pattern")
        if self.source == "cookie" and not self.cookie_name:
            raise ValueError("Token with source='cookie' requires cookie_name")
        if self.source == "response_header" and not self.response_header:
            raise ValueError("Token with source='response_header' requires response_header")
        if self.extraction not in ("http", "browser", "auto"):
            raise ValueError(
                f"Token.extraction must be 'http', 'browser', or 'auto', got {self.extraction!r}"
            )
        if self.cache_duration <= 0:
            raise ValueError("Token.cache_duration must be positive")
        wait = self.wait
        if isinstance(wait, bool) or not isinstance(wait, (int, float)):
            raise ValueError(f"Token.wait must be a number of seconds, got {wait!r}")
        if math.isnan(wait) or not 0 < wait <= _TOKEN_WAIT_MAX:
            raise ValueError(
                f"Token.wait must be more than 0 and at most {_TOKEN_WAIT_MAX:g} seconds, "
                f"got {wait!r}"
            )

    @classmethod
    def from_meta_tag(
        cls,
        name: str,
        header: str,
        page_url: str = "/",
        cache_duration: float = 300,
        extraction: Literal["http", "browser", "auto"] = "auto",
        wait: float = _TOKEN_WAIT_DEFAULT,
    ) -> Token:
        """Create token config for HTML ``<meta name="..." content="...">`` on
        *page_url*: the first such tag with a non-empty content, its attributes in
        any order and case, the content decoded (graftpunk.page_values)."""
        return cls(
            name=header,
            source="page",
            element="meta",
            element_name=name,
            page_url=page_url,
            cache_duration=cache_duration,
            extraction=extraction,
            wait=wait,
        )

    @classmethod
    def from_hidden_input(
        cls,
        name: str,
        header: str,
        page_url: str = "/",
        cache_duration: float = 300,
        extraction: Literal["http", "browser", "auto"] = "auto",
        wait: float = _TOKEN_WAIT_DEFAULT,
    ) -> Token:
        """Create token config for an HTML ``<input type="hidden" name="..." value="...">``
        on *page_url*, in a form or not: the first such input with a non-empty value,
        its attributes in any order and case, the value decoded
        (graftpunk.page_values)."""
        return cls(
            name=header,
            source="page",
            element="hidden_input",
            element_name=name,
            page_url=page_url,
            cache_duration=cache_duration,
            extraction=extraction,
            wait=wait,
        )

    @classmethod
    def from_cookie(cls, cookie_name: str, header: str, cache_duration: float = 300) -> Token:
        """Create token config for cookie-based CSRF (e.g. Django csrftoken)."""
        return cls(
            name=header,
            source="cookie",
            cookie_name=cookie_name,
            cache_duration=cache_duration,
        )

    @classmethod
    def from_js_variable(
        cls,
        pattern: str,
        header: str,
        page_url: str = "/",
        cache_duration: float = 300,
        extraction: Literal["http", "browser", "auto"] = "auto",
        wait: float = _TOKEN_WAIT_DEFAULT,
    ) -> Token:
        """Create token config for JavaScript variable extraction."""
        return cls(
            name=header,
            source="page",
            pattern=pattern,
            page_url=page_url,
            cache_duration=cache_duration,
            extraction=extraction,
            wait=wait,
        )

    @classmethod
    def from_response_header(
        cls,
        response_header: str,
        request_header: str,
        page_url: str = "/",
        cache_duration: float = 300,
        extraction: Literal["http", "browser", "auto"] = "auto",
    ) -> Token:
        """Create token config for response header extraction."""
        return cls(
            name=request_header,
            source="response_header",
            response_header=response_header,
            page_url=page_url,
            cache_duration=cache_duration,
            extraction=extraction,
        )


def read_page_token(token: Token, html: str) -> str | None:
    """The value a ``page`` *token* reads from *html*, or None when absent: the
    named element's (graftpunk.page_values) for a token built with ``element``,
    else the first group of the first match of its pattern."""
    if token.element is not None:
        return page_values(html).get((token.element, token.element_name or ""))
    if token.pattern is None:
        raise ValueError(f"Token '{token.name}' has source='page' but no pattern")
    match = re.search(token.pattern, html)
    return match.group(1) if match else None


def _element_target(token: Token) -> str:
    """The element a token built with ``element`` reads, for an error message."""
    if token.element == "meta":
        return f'<meta name="{token.element_name}">'
    return f'<input type="hidden" name="{token.element_name}">'


def _element_not_found(token: Token, html: str, url: str) -> str:
    """The error for an element token *html* holds no such element for: when the
    tag's text is there but inside a script, comment, or other content a browser
    does not read as a tag (1.39.0's regex read it there), say so and how to read
    it."""
    message = f"{_element_target(token)} not found in {url}"
    if token.element is None:
        return message
    where = skipped_region_mentioning(html, token.element, token.element_name or "")
    if where is None:
        return message
    place = "a comment" if where == "comment" else f"a <{where}> element"
    message += (
        f": the tag appears only inside {place}, which a browser does not read as a tag; "
        "read it with Token.from_js_variable and a pattern"
    )
    if where == "script":
        message += ', or use extraction="auto" so a browser runs the script that writes it'
    return message


@dataclass(frozen=True)
class TokenConfig:
    """Collection of token extraction rules for a plugin.

    ``headless`` is the mode of the browser a command starts to read a token
    HTTP could not (``extraction="browser"``, or ``"auto"`` after the HTTP read
    failed). False opens a visible window, for a site that refuses a headless
    browser; it needs a display.
    """

    tokens: tuple[Token, ...]
    headless: bool = True

    def __post_init__(self) -> None:
        if not self.tokens:
            raise ValueError("TokenConfig.tokens must be non-empty")
        if not isinstance(self.headless, bool):
            raise ValueError(f"TokenConfig.headless must be True or False, got {self.headless!r}")
        names = [t.name for t in self.tokens]
        if len(names) != len(set(names)):
            dupes = [n for n in names if names.count(n) > 1]
            raise ValueError(f"TokenConfig has duplicate token names: {set(dupes)}")


def _run_browser_extraction(
    session: requests.Session,
    tokens: list[Token],
    base_url: str,
    *,
    headless: bool = True,
    http_errors: dict[str, int] | None = None,
) -> dict[str, str]:
    """Run browser extraction, handling sync/async context detection.

    Args:
        session: Authenticated session with cookies.
        tokens: Tokens needing browser extraction.
        base_url: Plugin's base URL.
        headless: ``TokenConfig.headless``.
        http_errors: Passed to :func:`_extract_tokens_browser`.

    Returns:
        Mapping of token name to extracted value.
    """
    # Arm the termination handlers on this thread. Signal dispositions can
    # only be set from the main thread, and the async branch below runs the
    # extraction in a worker thread, where arming would silently do nothing
    # (#96).
    arm_termination_handlers()

    coro = _extract_tokens_browser(
        session, tokens, base_url, headless=headless, http_errors=http_errors
    )

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # Sync context — suppress asyncio cleanup noise
        from graftpunk.logging import suppress_asyncio_noise

        with suppress_asyncio_noise():
            return asyncio.run(coro)
    else:
        # Async context — run in a thread to avoid nested asyncio.run()
        import concurrent.futures

        LOG.debug("browser_extraction_using_thread_pool", reason="running_event_loop_detected")
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(asyncio.run, coro)
            return cast("dict[str, str]", future.result())


def extract_token(session: requests.Session, token: Token, base_url: str) -> str:
    """Extract a token value using the configured strategy.

    Args:
        session: Authenticated requests.Session with cookies.
        token: Token extraction configuration.
        base_url: Plugin's base URL for relative page_url resolution.

    Returns:
        Extracted token value.

    Raises:
        SessionInvalidatedError: The cookie the token comes from is absent, so the
            session is no longer authenticated.
        TokenPatternMismatchError: The configured header or pattern is not present
            in the response.
        ValueError: The Token configuration itself is invalid.
        _BrowserExtractionNeeded: If token needs browser extraction
            (extraction="browser", or extraction="auto" after HTTP failure).
        requests.RequestException: If HTTP extraction fails and
            extraction="http" (no browser fallback).
    """
    if token.source == "cookie":
        value = session.cookies.get(token.cookie_name)
        if not value:
            raise SessionInvalidatedError(f"Cookie '{token.cookie_name}' not found in session")
        return value

    # Browser-only: skip HTTP entirely
    if token.extraction == "browser":
        raise _BrowserExtractionNeeded(token.name)

    if token.source == "response_header":
        url = f"{base_url.rstrip('/')}{token.page_url}"
        try:
            resp = session.head(url, timeout=10, allow_redirects=True)
        except requests.RequestException:
            if token.extraction == "auto":
                raise _BrowserExtractionNeeded(token.name) from None
            raise
        value = resp.headers.get(token.response_header)
        if not value:
            raise TokenPatternMismatchError(
                f"Header '{token.response_header}' not found in response from {url}"
            )
        return value

    if token.source == "page":
        url = f"{base_url.rstrip('/')}{token.page_url}"
        try:
            resp = session.get(url, timeout=15)
            resp.raise_for_status()
        except requests.RequestException:
            if token.extraction == "auto":
                raise _BrowserExtractionNeeded(token.name) from None
            raise
        value = read_page_token(token, resp.text)
        if value is None:
            if token.extraction == "auto":
                raise _BrowserExtractionNeeded(token.name)
            if token.element is not None:
                raise TokenPatternMismatchError(_element_not_found(token, resp.text, url))
            raise TokenPatternMismatchError(f"Token pattern not found in {url}: {token.pattern}")
        return value

    raise ValueError(f"Unknown token source: {token.source}")


def _store_csrf_token(session: requests.Session, name: str, value: str) -> None:
    """Store a CSRF token for method-scoped injection in prepare_request().

    Tokens are stored on a separate session attribute rather than
    session.headers so they are only sent on mutation methods
    (POST/PUT/PATCH/DELETE), matching browser CSRF behavior.

    Args:
        session: The requests session to store the token on.
        name: Header name (e.g. "CSRFToken").
        value: Token value.
    """
    csrf_tokens: dict[str, str] = getattr(session, _CSRF_TOKENS_ATTR, {})
    csrf_tokens[name] = value
    setattr(session, _CSRF_TOKENS_ATTR, csrf_tokens)


# The refusals (unauthorized, forbidden, rate-limited) a site that turns away
# headless browsers can answer with; a 404 or a 500 says nothing about the mode.
_HEADLESS_REFUSAL_STATUSES = frozenset({401, 403, 429})


def _browser_read_failed(
    token: Token, base_url: str, http_errors: dict[str, int], headless: bool
) -> str:
    """The error text for a *token* a command's browser read did not find: the
    HTTP error its page was answered with when the read saw one, and, for a
    headless read, the setting a site refusing headless browsers needs."""
    url = f"{base_url.rstrip('/')}{token.page_url}"
    headless_hint = (
        "; a site that refuses a headless browser answers this way, and "
        "TokenConfig(headless=False) reads the page in a visible one"
    )
    status = http_errors.get(url)
    if status is not None:
        refused = headless and status in _HEADLESS_REFUSAL_STATUSES
        return (
            f"Browser extraction failed for token '{token.name}': its page {url} answered "
            f"HTTP {status}{headless_hint if refused else ''}; see the browser_token_* log "
            "lines for the per-URL result"
        )
    looks_the_same = (
        "; a site that refuses a headless browser can look the same, and "
        "TokenConfig(headless=False) is the setting to try"
    )
    return (
        f"Browser extraction failed for token '{token.name}': the page may have redirected "
        "to login (re-login) or the pattern no longer matches (update the Token config)"
        f"{looks_the_same if headless else ''}; see the browser_token_* log lines for the "
        "per-URL result"
    )


def prepare_session(
    session: requests.Session,
    token_config: TokenConfig,
    base_url: str,
) -> requests.Session:
    """Extract all tokens and store for method-scoped injection.

    Uses a two-phase flow:
    1. Try cookie/HTTP extraction for each token; collect tokens that raise
       _BrowserExtractionNeeded into a deferred batch
    2. Extract all deferred tokens in a single headless browser session

    Tokens are stored in a separate attribute (not session.headers) so that
    GraftpunkSession.prepare_request() can inject them only on mutation
    methods (POST/PUT/PATCH/DELETE).

    Args:
        session: Authenticated requests.Session.
        token_config: Token extraction rules.
        base_url: Plugin's base URL.

    Returns:
        The same session with tokens ready for method-scoped injection.

    Raises:
        SessionInvalidatedError: A cookie-source token's cookie is absent (re-login).
        TokenPatternMismatchError: A page pattern or response header did not match
            in HTTP mode (update the Token config).
        TokenExtractionError: Browser-mode extraction returned nothing for a token.
        ValueError: The token configuration itself is invalid.
        requests.RequestException: HTTP extraction failed and extraction="http"
            (no browser fallback).
    """
    cache: dict[str, CachedToken] = getattr(session, _CACHE_ATTR, {})
    browser_needed: list[Token] = []
    setattr(session, _CSRF_ORIGIN_ATTR, base_url)

    # Phase 1: Try non-browser extraction, collect browser-needed tokens
    for token in token_config.tokens:
        cached = cache.get(token.name)
        if cached:
            # EAFP: inject even if expired — if the server rejects with 403,
            # the retry path in plugin_commands clears cache and re-extracts
            _store_csrf_token(session, token.name, cached.value)
            if cached.is_expired:
                LOG.debug("token_injecting_expired", name=token.name)
            continue

        try:
            value = extract_token(session, token, base_url)
            cache[token.name] = CachedToken(
                name=token.name,
                value=value,
                extracted_at=time.time(),
                ttl=token.cache_duration,
            )
            _store_csrf_token(session, token.name, value)
            LOG.info("token_extracted", name=token.name, source=token.source)
        except _BrowserExtractionNeeded:
            LOG.info("token_needs_browser", name=token.name, source=token.source)
            browser_needed.append(token)
        except ValueError:
            LOG.exception("token_extraction_failed", name=token.name)
            raise

    # Phase 2: Batch browser extraction
    for token in browser_needed:
        if token.source == "response_header" and token.pattern is None:
            # A browser read sees the page's HTML, never a response's headers; one
            # with a pattern is matched against the page, as in 1.45.0.
            why = (
                "extraction='browser' skips the HTTP read"
                if token.extraction == "browser"
                else f"its HTTP request to {base_url.rstrip('/')}{token.page_url} failed"
            )
            raise TokenExtractionError(
                f"Token '{token.name}' reads the response header '{token.response_header}', "
                f"which a browser read of the page cannot see, and {why}; a response_header "
                "token without a pattern is read over HTTP only (extraction='http' or 'auto')"
            )
    if browser_needed:
        LOG.info("browser_extraction_batch", count=len(browser_needed))
        http_errors: dict[str, int] = {}
        results = _run_browser_extraction(
            session,
            browser_needed,
            base_url,
            headless=token_config.headless,
            http_errors=http_errors,
        )

        for token in browser_needed:
            value = results.get(token.name)
            if value is None:
                raise TokenExtractionError(
                    _browser_read_failed(token, base_url, http_errors, token_config.headless)
                )
            cache[token.name] = CachedToken(
                name=token.name,
                value=value,
                extracted_at=time.time(),
                ttl=token.cache_duration,
            )
            _store_csrf_token(session, token.name, value)

    setattr(session, _CACHE_ATTR, cache)
    return session


def clear_cached_tokens(session: requests.Session) -> None:
    """Clear all cached tokens from a session (e.g. for retry after 403)."""
    if hasattr(session, _CACHE_ATTR):
        getattr(session, _CACHE_ATTR).clear()
    if hasattr(session, _CSRF_TOKENS_ATTR):
        getattr(session, _CSRF_TOKENS_ATTR).clear()
