"""Browser session management with pluggable browser backends.

This module provides an enhanced browser session with cookie persistence,
HTTPie export, and automatic ChromeDriver management. It supports multiple
browser backends through the `backend` parameter.

Available backends:
    - selenium: Selenium + undetected-chromedriver (default)
    - nodriver: CDP-direct Chrome automation

Note:
    For direct backend usage without requestium, use ``get_backend()``
    from ``graftpunk.backends`` instead.

Example:
    >>> from graftpunk import BrowserSession
    >>> # Default selenium backend
    >>> session = BrowserSession(headless=False, use_stealth=True)
    >>> # Explicit backend selection
    >>> session = BrowserSession(backend="selenium", headless=False)
"""

import copy
from collections.abc import Iterable
from http import cookiejar
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

import requestium
import requests.cookies
import selenium.common.exceptions
import slugify as slugify_lib

from graftpunk import console as gp_console
from graftpunk.backends.nodriver import DEFAULT_CALL_TIMEOUT_S, DEFAULT_NAVIGATE_TIMEOUT_S
from graftpunk.browser_launch import release_selenium_processes
from graftpunk.cdp_wait import answer_within
from graftpunk.cookies import (
    BrowserCookiesMixin,
    _browser_cookie_domain,
    _is_http_only,
    _set_cookie_as_is,
    _without_userinfo,
    cookie_from_browser,
    domain_from_cookies,
    importing_httpie,
)
from graftpunk.exceptions import BrowserError
from graftpunk.logging import get_logger, without_log_secrets
from graftpunk.observe import OBSERVE_BASE_DIR
from graftpunk.observe.capture import create_capture_backend
from graftpunk.observe.storage import ObserveStorage, session_dirname
from graftpunk.session_riders import PICKLED_SESSION_RIDER_ATTRS, SESSION_RIDER_DEFAULTS

if TYPE_CHECKING:
    from graftpunk.observe.run import Redaction

LOG = get_logger(__name__)


def _save_session_riders(session: Any, state: dict[str, Any]) -> None:
    """Copy the session's rider attributes into a pickle *state* dict.

    The riders are declared once in
    :data:`graftpunk.session_riders.SESSION_RIDER_ATTRS`, and the subset that belongs
    in a pickle is derived from it by excluding
    ``_MEMORY_ONLY_SESSION_RIDER_ATTRS``; both backend branches of
    ``__getstate__`` go through here so neither can forget one (#151). A rider
    the session never had is written as its declared empty value, exactly as
    the hand-written copies did.
    """
    for attr in PICKLED_SESSION_RIDER_ATTRS:
        value = getattr(session, attr, None)
        state[attr] = SESSION_RIDER_DEFAULTS[attr]() if value is None else value


def _restore_session_riders(session: Any, state: dict[str, Any]) -> None:
    """Restore the rider attributes saved by :func:`_save_session_riders`."""
    for attr in PICKLED_SESSION_RIDER_ATTRS:
        value = state.get(attr)
        setattr(session, attr, SESSION_RIDER_DEFAULTS[attr]() if value is None else value)


# requestium.Session has no type stubs, inheritance typing unavailable
class BrowserSession(BrowserCookiesMixin, requestium.Session):
    """Extended Requestium session with pluggable browser backends.

    This class combines browser automation with the requests library for
    HTTP calls, providing seamless cookie transfer and session persistence.

    Supports multiple browser backends through the `backend` parameter:
        - "selenium": Default. Uses undetected-chromedriver + selenium-stealth.
        - "nodriver": CDP-direct Chrome automation.

    Note:
        For the nodriver backend, the browser is started via
        ``await session.start_async()`` rather than at construction time.

    Attributes:
        session_name: Identifier for this session (auto-generated or manual).

    Example:
        >>> session = BrowserSession(headless=False, use_stealth=True)
        >>> session.driver.get("https://example.com")
        >>> session.transfer_driver_cookies_to_session()
    """

    # Rider attributes (graftpunk.session_riders.SESSION_RIDER_ATTRS): set by the
    # capture/token machinery, by the cache, and by __setstate__, declared here
    # so they are part of the class's shape rather than materializing out of a
    # setattr. The last two are memory-only and never reach a pickle.
    _gp_header_roles: dict[str, dict[str, str]]
    _gp_cached_tokens: dict[str, Any]
    _gp_account_identifier: str | None
    _gp_csrf_tokens: dict[str, str]
    _gp_session_name: str | None

    def __init__(
        self,
        *args: Any,
        headless: bool = True,
        default_timeout: int = 15,
        use_stealth: bool = True,
        backend: str = "selenium",
        observe_mode: str = "off",
        call_timeout: float | None = DEFAULT_CALL_TIMEOUT_S,
        navigate_timeout: float | None = DEFAULT_NAVIGATE_TIMEOUT_S,
        answer_dialogs: bool = True,
        performance_log: bool | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize browser session.

        Args:
            *args: Positional arguments passed to requestium.Session.
            headless: If True, run browser in headless mode.
            default_timeout: Accepted for compatibility and unused: the only path
                that read it, `use_stealth=False` on Selenium, was removed (#287).
            use_stealth: Selenium backend: must be True (undetected-chromedriver
                with anti-detection); False raises ValueError. Ignored by the
                nodriver backend.
            backend: Browser backend to use. Default "selenium".
                Available: "selenium" (default), "nodriver".
            observe_mode: Observability capture mode. One of "off", "full".
                Default "off".
            call_timeout: nodriver backend only. Seconds a synchronous
                backend call other than ``navigate()`` waits before it stops
                waiting and returns its fallback; None waits without a
                limit. Default 60. See ``NoDriverBackend``.
            navigate_timeout: nodriver backend only. Seconds a synchronous
                ``navigate()`` waits before it tells Chrome to stop loading
                the URL and raises ``BrowserError``; the tab stays on the
                page it showed before. None waits without a limit. Default
                120.
            answer_dialogs: When headless, accept each JavaScript dialog
                (``alert()``, ``confirm()``, ``prompt()``, ``beforeunload``) a
                page opens: on nodriver through CDP, in every tab; on Selenium
                by ChromeDriver's ``unhandledPromptBehavior`` capability. False
                leaves dialogs as before 1.36.1, for a program that answers
                them itself. Ignored when visible. Default True.
            performance_log: Selenium backend only. Launch Chrome keeping its
                performance log, which a capture reads for the request headers
                a login's header roles come from. None (the default) keeps it
                only when ``observe_mode`` is not ``"off"``. Ignored by the
                nodriver backend.
            **kwargs: Additional keyword arguments passed to requestium.Session.

        Raises:
            BrowserError: If browser session creation fails, including a
                ``call_timeout`` or ``navigate_timeout`` that is not None or a
                positive number no larger than ``threading.TIMEOUT_MAX``
                (nodriver backend).
            ValueError: If unknown backend is specified, or ``use_stealth`` is
                False on a backend other than nodriver.
        """
        # Validate backend
        from graftpunk.backends import get_backend, list_backends

        available = list_backends()
        if backend not in available:
            raise ValueError(f"Unknown backend '{backend}'. Available: {', '.join(available)}")
        if backend != "nodriver" and not use_stealth:
            # requestium 0.5 and later reject the keywords the old non-stealth
            # path passed, and on 0.3 and 0.4 its lazily created driver was
            # never reachable through BrowserSession.driver (#287).
            raise ValueError(
                "BrowserSession(use_stealth=False) is not supported on the Selenium "
                "backend. Use the default use_stealth=True, backend='nodriver', or "
                "graftpunk.backends.get_backend('selenium', use_stealth=False) for a "
                "plain Selenium driver."
            )

        self._backend_type = backend
        self._use_stealth = use_stealth
        self._backend_instance = None  # For nodriver backend
        self.current_url: str = ""  # Captured before caching for domain display
        self._observe_mode = observe_mode
        self._capture: Any = None
        self._observe_storage: ObserveStorage | None = None
        self._observe_redact: Redaction | tuple[str, ...] = ()

        if backend == "nodriver":
            # Use nodriver backend directly (CDP-based, no ChromeDriver)
            # NOTE: We don't start the backend here to avoid async context conflicts.
            # Call await session.start_async() in async context before using the driver.
            LOG.info("creating_nodriver_browser_session", headless=headless)
            try:
                from graftpunk.config import get_settings

                nodriver_opts: dict[str, Any] = {
                    "headless": headless,
                    "call_timeout": call_timeout,
                    "navigate_timeout": navigate_timeout,
                    "answer_dialogs": answer_dialogs,
                }
                # Allow pointing nodriver at a specific Chrome/Chromium binary
                # (e.g. Chrome-for-Testing) via GRAFTPUNK_BROWSER_EXECUTABLE_PATH,
                # for machines/CI without a system Chrome install.
                browser_path = get_settings().browser_executable_path
                if browser_path:
                    nodriver_opts["browser_executable_path"] = browser_path
                self._backend_instance = get_backend("nodriver", **nodriver_opts)

                # Initialize minimal session (no driver creation)
                import requests

                requests.Session.__init__(self)

                LOG.info("nodriver_browser_session_initialized", headless=headless)
            except Exception as exc:
                LOG.error("failed_to_create_nodriver_session", error=str(exc))
                raise BrowserError(f"Failed to create nodriver browser session: {exc}") from exc
            # This branch initializes requests.Session directly, past the mixin.
            self._give_new_jar_the_browser_cookie_policy()
        else:
            # Use stealth driver (undetected-chromedriver + selenium-stealth)
            from graftpunk.stealth import create_stealth_driver

            LOG.info("creating_stealth_browser_session", headless=headless)
            try:
                # Create stealth driver directly
                # The observe capture reads Chrome's performance log, which
                # ChromeDriver keeps only when asked at launch.
                if performance_log is None:
                    performance_log = observe_mode != "off"
                self._stealth_driver = create_stealth_driver(
                    headless=headless,
                    performance_log=performance_log,
                    answer_dialogs=answer_dialogs,
                )

                try:
                    # Initialize requestium Session without creating a new driver
                    # We'll override the driver property to use our stealth driver
                    kwargs_minimal = kwargs.copy()
                    kwargs_minimal["webdriver_path"] = None  # Skip driver creation
                    super().__init__(*args, **kwargs_minimal)

                    # Replace requestium's driver with our stealth driver
                    self._webdriver = self._stealth_driver

                    LOG.info("stealth_browser_session_initialized", headless=headless)
                except BaseException:
                    # A Ctrl+C no longer reaches chromedriver and Chrome
                    # (#335), so a session that failed to come up quits them.
                    self._webdriver = self._stealth_driver
                    self._quit_selenium()
                    raise
            except (selenium.common.exceptions.WebDriverException, OSError) as exc:
                LOG.error("failed_to_create_stealth_session", error=str(exc))
                raise BrowserError(f"Failed to create stealth browser session: {exc}") from exc

    @property
    def session_name(self) -> str:
        """Get the session name based on page title or hostname.

        A nodriver session is named after its cookies' domain instead: nodriver's
        ``Browser`` has no ``current_url`` or ``title``, and its tabs' ``Tab.url`` is a
        copy that may be stale (``graftpunk.plugins.login_settle.page_url_nodriver``).

        Returns:
            Slugified session name.
        """
        if not hasattr(self, "_session_name"):
            if getattr(self, "_backend_type", "selenium") == "nodriver":
                self._session_name = domain_from_cookies(self.cookies) or "default"
            else:
                hostname = urlparse(self.driver.current_url).hostname
                self._session_name = slugify_lib.slugify(self.driver.title) or hostname or "default"
            if self._session_name == "default":
                LOG.warning(
                    "session_name_fallback_to_default",
                    hint="Could not determine session name from browser state. "
                    "Set session_name explicitly to avoid collisions.",
                )
        return self._session_name

    @session_name.setter
    def session_name(self, value: str) -> None:
        """Set the session name.

        Args:
            value: Session name to set.
        """
        self._session_name = value

    @property
    def capture(self) -> Any | None:
        """The observe capture backend, or None when observe is off / not started."""
        return self._capture

    @property
    def observe_redact(self) -> tuple[str, ...]:
        """Every value scrubbed from the observe HAR before it is written."""
        from graftpunk.observe.run import as_redaction

        return as_redaction(self._observe_redact).everything

    @observe_redact.setter
    def observe_redact(self, values: "Redaction | Iterable[str]") -> None:
        """Plain values are all secrets; a :class:`graftpunk.observe.run.Redaction`
        also names identifiers, which are left in URLs."""
        from graftpunk.observe.run import Redaction

        self._observe_redact = (
            values if isinstance(values, Redaction) else tuple(str(v) for v in values if v)
        )

    @property
    def driver(self) -> Any:
        """Get the browser driver.

        For nodriver backend, returns the nodriver Browser instance.
        For selenium backend, returns the selenium WebDriver.

        Note: For nodriver backend, call `await session.start_async()` first
        in async context to initialize the browser.

        Returns:
            Browser driver instance.

        Raises:
            BrowserError: If the browser driver is not available.
        """
        backend_type = getattr(self, "_backend_type", "selenium")
        backend_instance = getattr(self, "_backend_instance", None)
        if backend_type == "nodriver":
            if backend_instance is None:
                raise BrowserError(
                    "Nodriver backend not initialized. "
                    "The session may have been closed or not yet created."
                )
            browser = backend_instance._browser
            if browser is None:
                raise BrowserError(
                    "Nodriver browser not started. "
                    "Call 'await session.start_async()' before accessing the driver."
                )
            return browser
        # Selenium backend
        webdriver = getattr(self, "_webdriver", None)
        if webdriver is None:
            raise BrowserError(
                "Selenium WebDriver not available. "
                "The browser session may have been closed or not yet initialized."
            )
        return webdriver

    async def transfer_nodriver_cookies_to_session(self, *, timeout: float = 30) -> None:
        """Transfer cookies from nodriver browser to the requests session.

        Call this after login before caching the session so that browser
        cookies are available for subsequent API calls.

        Args:
            timeout: Max seconds to wait for the browser to return cookies.

        Raises:
            BrowserError: If backend is not initialized, browser is not started,
                or the browser does not return cookies within *timeout* seconds.
        """
        backend_instance = getattr(self, "_backend_instance", None)
        if backend_instance is None or not hasattr(backend_instance, "_browser"):
            raise BrowserError(
                "Cannot transfer cookies: nodriver backend not initialized. "
                "Call start_async() before transferring cookies."
            )
        browser = backend_instance._browser
        if browser is None:
            raise BrowserError(
                "Cannot transfer cookies: browser is None. Ensure browser was started successfully."
            )
        try:
            # Not asyncio.timeout: the caller may go on using this browser
            # (graftpunk.cdp_wait says why a cancelled call would hang it).
            cookies = await answer_within(browser.cookies.get_all(), timeout)
        except TimeoutError:
            LOG.error("cookie_transfer_timeout", timeout=timeout)
            raise BrowserError(
                f"Cookie transfer timed out after {timeout}s. "
                "The browser did not return cookies; the site's WAF may be "
                "holding the connection."
            ) from None
        for cookie in cookies:
            if cookie.value is None:
                LOG.debug("skipping_none_valued_cookie", name=cookie.name, domain=cookie.domain)
                continue
            # Chrome keeps and sends a quoted value as it is.
            _set_cookie_as_is(self.cookies, cookie_from_browser(cookie))
        LOG.info("transferred_nodriver_cookies", count=len(cookies))

    def transfer_driver_cookies_to_session(self, *, copy_user_agent: bool | None = True) -> None:
        """Copy the selenium WebDriver's cookies into the requests session.

        requestium's method keeps only each cookie's name, value and domain,
        so every cookie was stored as a non-``Secure`` session cookie for path
        ``/``. This keeps the attributes that decide
        where the browser sends it (see
        :func:`graftpunk.cookies.cookie_from_browser`). Like requestium's, it
        copies every cookie the driver returns.

        Args:
            copy_user_agent: Also copy the browser's ``User-Agent`` into the
                session headers, as requestium does by default.
        """
        if copy_user_agent:
            self.copy_user_agent_from_driver()
        for cookie in self.driver.get_cookies():
            _set_cookie_as_is(self.cookies, cookie_from_browser(cookie))

    async def start_async(self) -> None:
        """Start the browser asynchronously (for nodriver backend).

        Call this method in async context before using the driver with nodriver.
        Must be awaited before accessing the driver property.

        Raises:
            BrowserError: If backend is not nodriver or backend instance is missing.
            RuntimeError: While a ``start_async()`` or ``stop_async()`` on
                another event loop of this thread is still starting or
                stopping the nodriver backend, when the event loop of
                another thread's ``start_async()`` or ``stop_async()`` holding
                the backend's lock is closed or has not run for 60 s, or when
                this start resumed after a call on another thread gave up on
                it (see ``NoDriverBackend.start_async()``).

        Example:
            >>> session = BrowserSession(backend="nodriver")
            >>> await session.start_async()
            >>> await session.driver.get("https://example.com")
        """
        backend_type = getattr(self, "_backend_type", "selenium")
        if backend_type != "nodriver":
            raise BrowserError(
                "start_async() is only supported for the nodriver backend. "
                f"Current backend: '{backend_type}'."
            )
        backend_instance = getattr(self, "_backend_instance", None)
        if backend_instance is None:
            raise BrowserError(
                "Nodriver backend instance is None. "
                "The session may have been closed or not properly initialized."
            )
        LOG.info("starting_nodriver_backend_async")
        await backend_instance.start_async()

    def _observe_driver(self) -> Any | None:
        """The driver to capture from, or None (with a warning) when there is none."""
        try:
            return self.driver
        except BrowserError:
            LOG.warning(
                "observe_start_skipped_no_driver",
                mode=self._observe_mode,
            )
            gp_console.warn(
                f"Observability capture unavailable: no browser driver. "
                f"Requested mode '{self._observe_mode}' will have no effect."
            )
            return None

    def _open_observe_storage(self) -> ObserveStorage | None:
        """Create this run's storage, or None (with a warning) when it cannot be."""
        from graftpunk.observe.run import make_run_id

        # Storage requires a filesystem-safe name; a plugin's session_name is
        # only validated non-empty. session_dirname owns that mapping (the
        # observe readers apply the same one). Opt-in diagnostics must never
        # break the primary operation, so fall back to no capture on error.
        session_name = session_dirname(getattr(self, "_session_name", "default"))
        try:
            return ObserveStorage(OBSERVE_BASE_DIR, session_name, make_run_id())
        except (ValueError, OSError) as exc:
            LOG.warning(
                "observe_start_skipped_storage_error",
                session_name=session_name,
                error=str(exc),
                exc_type=type(exc).__name__,
            )
            gp_console.warn(without_log_secrets(f"Observability capture unavailable: {exc}"))
            return None

    def _capture_start_failed(self, exc: Exception) -> None:
        """Degrade to no capture: opt-in diagnostics never break the session's work."""
        LOG.error("observe_start_capture_failed", error=str(exc), exc_type=type(exc).__name__)
        gp_console.warn(
            without_log_secrets(f"Observability capture unavailable: could not start it ({exc}).")
        )
        self._capture = None
        if self._observe_storage is not None and self._observe_storage.remove_if_empty():
            self._observe_storage = None

    def _start_observe(self) -> None:
        """Initialize observability capture if mode is not 'off' and driver exists.

        On nodriver this registers no CDP handlers, so it records no network
        traffic: that takes ``async with``, which uses ``_start_observe_async``.
        """
        if self._observe_mode == "off":
            return
        driver = self._observe_driver()
        if driver is None:
            return
        if self._backend_type == "nodriver":
            LOG.warning("observe_nodriver_sync_start_records_no_network")
            gp_console.warn(
                "Observability on nodriver records network traffic only under "
                "'async with BrowserSession(...)'; this run will have no HAR entries."
            )
        self._observe_storage = self._open_observe_storage()
        if self._observe_storage is None:
            return
        # Bodies too large for the HAR, or binary, go beside it, as gp observe's do.
        try:
            self._capture = create_capture_backend(
                self._backend_type, driver, bodies_dir=self._observe_storage.run_dir / "bodies"
            )
            self._capture.start_capture()
        except Exception as exc:  # noqa: BLE001 - opt-in diagnostics are best-effort
            self._capture_start_failed(exc)
            return
        LOG.info(
            "observe_capture_started",
            mode=self._observe_mode,
            run_id=self._observe_storage.run_dir.name,
        )

    async def _start_observe_async(self) -> None:
        """Start observability capture from ``__aenter__``, on the session's event loop.

        nodriver's capture records only through CDP handlers, which
        ``start_capture_async`` registers on a tab. It is started on the
        browser's first page tab, the one ``driver.get(url)`` navigates when no
        new tab is asked for, before anything loads in it. A page opened in
        another tab is not recorded.
        """
        if self._backend_type != "nodriver":
            self._start_observe()
            return
        if self._observe_mode == "off":
            return
        driver = self._observe_driver()
        if driver is None:
            return
        self._observe_storage = self._open_observe_storage()
        if self._observe_storage is None:
            return
        try:
            tab = driver.main_tab
            self._capture = create_capture_backend(
                "nodriver",
                driver,
                get_tab=lambda: tab,
                bodies_dir=self._observe_storage.run_dir / "bodies",
                # A headless backend answers the page's dialogs from its start
                # (#320), unless built with answer_dialogs=False; the capture
                # shares that answerer and counts its answers.
                answer_dialogs=getattr(self._backend_instance, "answers_dialogs", False) is True,
            )
            await self._capture.start_capture_async()
        except Exception as exc:  # noqa: BLE001 - opt-in diagnostics are best-effort
            self._capture_start_failed(exc)
            return
        LOG.info(
            "observe_capture_started",
            mode=self._observe_mode,
            run_id=self._observe_storage.run_dir.name,
        )

    def _take_error_screenshot(self, exc_type: type[BaseException] | None) -> None:
        """Take error screenshot if an exception occurred."""
        if exc_type is None or self._capture is None:
            return
        try:
            png_data = self._capture.take_screenshot_sync()
            if png_data is not None and self._observe_storage is not None:
                self._observe_storage.save_screenshot(0, "error-on-exit", png_data)
            elif png_data is None:
                LOG.warning("error_screenshot_unavailable")
        except Exception as exc:
            LOG.error("observe_screenshot_save_failed", error=str(exc), exc_type=type(exc).__name__)

    def _write_observe_data(self) -> None:
        """Write HAR and console logs to storage."""
        if self._observe_storage is None or self._capture is None:
            return
        from graftpunk.observe.run import write_capture_data

        # getattr: sessions restored via __setstate__ or built without
        # __init__ (tests) may predate the attribute.
        write_capture_data(
            self._observe_storage, self._capture, getattr(self, "_observe_redact", ())
        )

    def _stop_observe(
        self,
        exc_type: type[BaseException] | None = None,
    ) -> None:
        """Stop observability capture and flush data to storage.

        Each step is wrapped individually so one failure does not prevent
        the others from completing. Errors are logged at error level since
        the user explicitly opted into observability.
        """
        if self._capture is None:
            return
        self._take_error_screenshot(exc_type)
        try:
            self._capture.stop_capture()
        except Exception as exc:
            LOG.error("observe_stop_capture_failed", error=str(exc), exc_type=type(exc).__name__)
        self._write_observe_data()
        LOG.info("observe_capture_stopped")

    async def _stop_observe_async(
        self,
        exc_type: type[BaseException] | None = None,
    ) -> None:
        """Async version of _stop_observe that fetches bodies via CDP.

        Each step is wrapped individually so one failure does not prevent
        the others from completing. Errors are logged at error level since
        the user explicitly opted into observability.
        """
        if self._capture is None:
            return
        self._take_error_screenshot(exc_type)
        try:
            await self._capture.stop_capture_async()
        except Exception as exc:
            LOG.error("observe_stop_capture_failed", error=str(exc), exc_type=type(exc).__name__)
        self._write_observe_data()
        LOG.info("observe_capture_stopped")

    # Since 1.31.1 (nodriver) and 1.32.1 (selenium) a Ctrl+C reaches Python
    # only, not Chrome, so every way out of the four methods below quits the
    # browser, a second Ctrl+C during the observe save included.

    def __enter__(self) -> "BrowserSession":
        try:
            self._start_observe()
        except BaseException:
            self.quit()
            raise
        return self

    def __exit__(self, *args: object) -> None:
        # Same shape as requests.Session.__exit__(self, *args); the first
        # positional is the exception type (or None).
        exc_type = cast("type[BaseException] | None", args[0] if args else None)
        try:
            self._stop_observe(exc_type)
        finally:
            self.quit()

    async def __aenter__(self) -> "BrowserSession":
        await self.start_async()
        try:
            await self._start_observe_async()
        except BaseException:
            await self._quit_async()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        try:
            await self._stop_observe_async(exc_type)
        finally:
            await self._quit_async()

    def _quit_selenium(self) -> None:
        """Stop the selenium WebDriver if present."""
        if hasattr(self, "_webdriver") and self._webdriver is not None:
            LOG.info("stopping_selenium_session")
            try:
                self._webdriver.quit()
            except Exception as exc:  # noqa: BLE001 — selenium raises varied exception types
                LOG.error(
                    "error_stopping_selenium_session", error=str(exc), exc_type=type(exc).__name__
                )
            finally:
                # Out of the termination handlers' registry (#335).
                release_selenium_processes(self._webdriver)
            self._webdriver = None

    def quit(self) -> None:
        """Close the browser and clean up resources.

        Properly closes the browser driver and releases all associated resources.
        For nodriver backend, stops the backend. For selenium backend, quits the
        WebDriver. Safe to call multiple times.

        Raises:
            No exceptions raised; errors are logged internally.
        """
        backend_instance = getattr(self, "_backend_instance", None)
        backend_type = getattr(self, "_backend_type", "selenium")

        if backend_type == "nodriver" and backend_instance is not None:
            LOG.info("stopping_nodriver_session")
            try:
                backend_instance.stop()
            except (RuntimeError, OSError) as exc:
                LOG.error(
                    "error_stopping_nodriver_session", error=str(exc), exc_type=type(exc).__name__
                )
            self._backend_instance = None
        else:
            self._quit_selenium()

    async def _quit_async(self) -> None:
        """Async version of quit for use in ``__aexit__``.

        Uses the backend's async stop path to avoid nested ``asyncio.run()``
        errors when shutting down from within an existing event loop.
        """
        backend_instance = getattr(self, "_backend_instance", None)
        backend_type = getattr(self, "_backend_type", "selenium")

        if backend_type == "nodriver" and backend_instance is not None:
            LOG.info("stopping_nodriver_session")
            try:
                # Guard for potential non-NoDriverBackend implementations
                if hasattr(backend_instance, "stop_async"):
                    await backend_instance.stop_async()
                else:
                    backend_instance.stop()
            except (RuntimeError, OSError) as exc:
                LOG.error(
                    "error_stopping_nodriver_session", error=str(exc), exc_type=type(exc).__name__
                )
            self._backend_instance = None
        else:
            self._quit_selenium()

    def __getstate__(self) -> dict[str, Any]:
        """Get state for pickling.

        Serializes the session state, excluding non-picklable browser driver objects.
        For nodriver backend, only HTTP session state is preserved. For selenium
        backend, driver handles are cleared and HTTP session state is preserved
        along with browser configuration.

        Returns:
            State dictionary with serializable session data including cookies,
            headers, current URL, and backend configuration.
        """
        backend_type = getattr(self, "_backend_type", "selenium")

        if backend_type == "nodriver":
            # For nodriver, we only need minimal state (cookies from requests.Session).
            # requests.Session pickles via its __attrs__ whitelist, so we build
            # nodriver state manually.
            state: dict[str, Any] = {}
            state["_backend_type"] = backend_type
            state["_use_stealth"] = getattr(self, "_use_stealth", False)
            state["cookies"] = self.cookies if hasattr(self, "cookies") else {}
            state["headers"] = dict(self.headers) if hasattr(self, "headers") else {}
            state["session_name"] = getattr(self, "_session_name", "default")
            # The URL a login recorded, or none. Not the browser's first target:
            # nodriver's Tab.url is a copy that may predate the last navigation,
            # and the first target need not be a page (see
            # graftpunk.plugins.login_settle.page_url_nodriver). A pickle cannot
            # evaluate, so with no URL the cache takes the domain from the cookies.
            state["current_url"] = getattr(self, "current_url", "") or ""
            _save_session_riders(self, state)
            return state

        # Selenium/requestium path
        state = super().__getstate__()
        state["_driver"] = None
        state["_driver_initializer"] = self._driver_initializer
        state["webdriver_path"] = self.webdriver_path
        state["default_timeout"] = self.default_timeout
        state["webdriver_options"] = self.webdriver_options
        state["_last_requests_url"] = self._last_requests_url
        state["cookies"] = self.cookies
        state["headers"] = self.headers
        state["auth"] = self.auth
        state["proxies"] = self.proxies
        state["hooks"] = self.hooks
        state["params"] = self.params
        state["verify"] = self.verify
        try:
            state["current_url"] = self.driver.current_url
        except (BrowserError, selenium.common.exceptions.WebDriverException) as exc:
            state["current_url"] = ""
            LOG.warning("driver_current_url_unavailable_during_serialization", error=str(exc))
        state["session_name"] = self.session_name
        # Backend abstraction state
        state["_backend_type"] = backend_type
        state["_use_stealth"] = getattr(self, "_use_stealth", True)
        _save_session_riders(self, state)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore state from pickle.

        Reconstructs the session from a pickled state dictionary. For nodriver
        backend, only HTTP session state is restored (browser is not available).
        For selenium backend, WebDriver must be recreated after unpickling.

        Args:
            state: State dictionary containing serialized session data with keys
                like 'cookies', 'headers', '_backend_type', '_use_stealth',
                '_gp_header_roles', '_gp_cached_tokens', and other session
                configuration.

        Raises:
            BrowserError: If session restoration fails (typically for selenium
                backend when WebDriver creation is needed).
        """
        # Restore backend type first to determine how to restore
        self._backend_type = state.get("_backend_type", "selenium")
        self._use_stealth = state.get("_use_stealth", True)

        if self._backend_type == "nodriver":
            # For nodriver sessions, just restore as requests.Session
            # (browser is not serialized, only HTTP client state)
            import requests

            requests.Session.__init__(self)
            # Past the mixin, as in __init__; kept when the state has no cookies.
            self._give_new_jar_the_browser_cookie_policy()
            # Restore headers if present
            if "headers" in state and state["headers"]:
                self.headers.update(state["headers"])
            # Restore cookies if present
            if "cookies" in state and state["cookies"]:
                self.cookies = state["cookies"]
            # A loaded jar carries the standard library's class (how this
            # release pickles BrowserCookiePolicy) or HTTPie's (1.21.0 and
            # earlier); give it the browser policy.
            self._use_browser_cookie_policy()
            # Restore session name
            if "session_name" in state:
                self._session_name = state["session_name"]
            self._backend_instance = None  # No browser restored
            _restore_session_riders(self, state)
        else:
            # Selenium/requestium path
            # super() is BrowserCookiesMixin.__setstate__, which runs
            # requests.Session.__setstate__ and gives the restored jar the
            # browser cookie policy (#253).
            # We keep __dict__.update as a safety net to ensure our custom
            # attributes (_backend_type, _use_stealth, etc.) are restored,
            # in case a future requestium version overrides __setstate__.
            super().__setstate__(state)
            self.__dict__.update(state)
            _restore_session_riders(self, state)

            # Only transfer cookies to driver if we have one
            # (for API-only usage, _driver will be None)
            if getattr(self, "_driver", None) is not None:
                try:
                    self.transfer_session_cookies_to_driver()
                except selenium.common.exceptions.SessionNotCreatedException as exc:
                    LOG.error("failed_to_restore_session", error=str(exc))
                    raise BrowserError(
                        f"Failed to restore session: the browser could not be started ({exc.msg})."
                    ) from exc

    def save_httpie_session(
        self, session_name: str | None = None, output: Path | None = None
    ) -> Path:
        """Save session cookies to HTTPie format for CLI HTTP requests.

        Args:
            session_name: Optional session name. Uses self.session_name if not provided.
            output: File to write. Defaults to ``sessions/<session_name>.json``
                in the HTTPie config directory.

        Returns:
            Path to the saved HTTPie session file.
        """
        if session_name is None:
            session_name = self.session_name

        LOG.info("saving_httpie_session", name=session_name)

        # Imported here, under importing_httpie, so that HTTPie's process-wide
        # cookie policy never applies outside this call (#253).
        with importing_httpie():
            import httpie.context
            import httpie.sessions

        env = httpie.context.Environment()
        httpie_session_path = (
            output.expanduser().resolve()
            if output is not None
            else Path(env.config.directory) / "sessions" / f"{session_name}.json"
        )

        driver_url = ""
        # Only a WebDriver has a live current_url: nodriver's Browser has none (an
        # AttributeError here once its browser was up), and its tabs' Tab.url is a
        # copy that may be stale.
        if getattr(self, "_backend_type", "selenium") != "nodriver":
            try:
                driver_url = self.driver.current_url
            except (BrowserError, selenium.common.exceptions.WebDriverException) as exc:
                LOG.warning("driver_url_unavailable_for_httpie_session", error=str(exc))
        # __init__ sets current_url to "", so the driver's URL is the fallback for an
        # empty one, not only for a missing attribute.
        current_url = getattr(self, "current_url", "") or driver_url
        parsed = urlparse(current_url)
        current_hostname = f"{parsed.scheme}://{parsed.hostname}" if current_url else ""

        httpie_session = httpie.sessions.get_httpie_session(
            env=env,
            config_dir=env.config.directory,
            session_name=str(httpie_session_path),
            url=current_hostname,
            host=None,
        )

        # get_httpie_session has already read any existing file, so assigning
        # the jar here replaces that file's cookies with this session's.
        # Copies, so HTTPie's session never holds this session's Cookie objects;
        # each keeps its domain, path, Secure flag and expiry (#260). A cookie
        # set through a "user:password@" URL is stored with the credentials in
        # its domain, which the file must not hold.
        exported = requests.cookies.RequestsCookieJar()
        for cookie in self.cookies:
            copied = copy.copy(cookie)
            copied.domain = _without_userinfo(cookie.domain)
            _set_cookie_as_is(exported, copied)
        httpie_session.cookie_jar = exported
        httpie_session.post_process_data(httpie_session)
        httpie_session.save()

        LOG.info(
            "successfully_saved_httpie_session",
            name=session_name,
            path=str(httpie_session_path),
        )

        return httpie_session_path


# Known bot-detection / WAF tracking cookies that should NOT be injected
# into fresh browser sessions. These cookies carry stale bot-classification
# state from previous sessions — injecting them causes WAFs to immediately
# flag the browser, resulting in connection-level rejection (e.g., HTTP/2
# RST_STREAM / ERR_HTTP2_PROTOCOL_ERROR).
# See: https://github.com/stavxyz/graftpunk/issues/46
BOT_DETECTION_COOKIE_PREFIXES: tuple[str, ...] = (
    # Akamai Bot Manager — confirmed to cause ERR_HTTP2_PROTOCOL_ERROR
    # when stale cookies carry a "flagged" bot classification into a new
    # browser session.
    "bm_",
    "ak_bmsc",
    "_abck",
    # Uncomment as needed when plugins encounter these WAFs:
    # Cloudflare Bot Management
    # "__cf_bm",
    # "cf_clearance",
    # Imperva / Incapsula
    # "visid_incap",
    # "incap_ses_",
    # PerimeterX (now HUMAN Security)
    # "_px",
    # DataDome
    # "datadome",
)


async def inject_cookies_to_nodriver(
    tab: Any,
    cookies: "requests.cookies.RequestsCookieJar",
    *,
    skip_bot_cookies: bool = True,
) -> tuple[int, int]:
    """Inject cached session cookies into a nodriver browser tab via CDP.

    Counterpart to ``BrowserSession.transfer_nodriver_cookies_to_session()``
    — it loads cookies FROM a cached RequestsCookieJar INTO a nodriver browser.

    Can be called before any navigation. CookieParam includes the domain
    field, so CDP can set cookies on any domain without needing to be on
    that domain first.

    Bot-detection cookies (Akamai bm_*, ak_bmsc, _abck) are skipped by
    default to prevent WAFs from flagging the browser based on stale
    classification state from a previous session.

    Args:
        tab: nodriver Tab instance (the active browser tab).
        cookies: RequestsCookieJar from a cached session.
        skip_bot_cookies: If True (default), skip cookies matching
            BOT_DETECTION_COOKIE_PREFIXES.

    Returns:
        Tuple of (injected, skipped) — count of cookies sent to CDP and
        count of cookies skipped (bot-detection cookies, expired cookies,
        and cookies with no name or value).
    """
    import nodriver.cdp.network as cdp_net
    import nodriver.cdp.storage as cdp_storage

    # IMPORTANT: Do NOT use nodriver's browser.cookies.set_all() — it has a bug
    # where set_all() calls get_all() first, then overwrites the caller's
    # cookies parameter with existing browser cookies, effectively ignoring input.
    # Use the low-level CDP approach instead.
    cookie_params = []
    skipped = 0
    bot_skipped = 0
    for cookie in cookies:
        if cookie.value is None or cookie.name is None:
            LOG.debug(
                "inject_skipping_malformed_cookie",
                name=cookie.name,
                domain=_browser_cookie_domain(cookie)
                if isinstance(cookie, cookiejar.Cookie)
                else getattr(cookie, "domain", None),
            )
            skipped += 1
            continue
        # A browser holds no expired cookie, and the jar keeps one until it is
        # cleared, so the browser does not get it back.
        if cookie.is_expired():
            LOG.debug(
                "inject_skipping_expired_cookie",
                name=cookie.name,
                domain=_browser_cookie_domain(cookie),
            )
            skipped += 1
            continue
        # Cookie name matching is case-sensitive (intentional — Akamai bot
        # cookies are consistently lowercase across known deployments).
        if skip_bot_cookies and any(
            cookie.name.startswith(prefix) for prefix in BOT_DETECTION_COOKIE_PREFIXES
        ):
            LOG.debug(
                "inject_skipping_bot_cookie",
                name=cookie.name,
                domain=_browser_cookie_domain(cookie),
            )
            skipped += 1
            bot_skipped += 1
            continue
        # Without secure, http_only and expires, Chrome stores every injected
        # cookie as a non-Secure, script-readable session cookie (#261). A
        # domain without a leading dot is already host-only to CDP.
        cookie_params.append(
            cdp_net.CookieParam(
                name=cookie.name,
                value=cookie.value,
                domain=_browser_cookie_domain(cookie),
                path=cookie.path,
                secure=bool(cookie.secure),
                http_only=_is_http_only(cookie),
                expires=None if cookie.expires is None else cdp_net.TimeSinceEpoch(cookie.expires),
            )
        )
    if bot_skipped:
        LOG.info("inject_bot_cookies_skipped", count=bot_skipped)
    if skipped and not cookie_params:
        LOG.warning(
            "inject_all_cookies_filtered",
            skipped=skipped,
            hint="All cookies were filtered. Session may not work. "
            + " ".join(
                reason
                for reason, applies in (
                    ("Use skip_bot_cookies=False to disable bot-cookie filtering.", bot_skipped),
                    (
                        "Some were expired or had no name or value; log in again.",
                        skipped > bot_skipped,
                    ),
                )
                if applies
            ),
        )
    if cookie_params:
        await tab.send(cdp_storage.set_cookies(cookie_params))
    return len(cookie_params), skipped
