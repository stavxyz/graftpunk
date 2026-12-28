"""Declarative login engine for plugins.

Generates login() methods from declarative configuration (CSS selectors,
success/failure indicators). Handles browser lifecycle, cookie transfer,
and session caching automatically.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.parse
from typing import TYPE_CHECKING, Any, NamedTuple

from graftpunk import console as gp_console
from graftpunk.cdp_wait import answer_by, answer_within
from graftpunk.exceptions import PluginError
from graftpunk.logging import get_logger
from graftpunk.observe.run import Redaction
from graftpunk.plugins.cli_plugin import cache_login_session

# Kept so imports of the names these had here (1.45.0 and earlier) still work.
# A patch on this module reaches only what login_engine itself calls
# (_start_login_capture, _store_header_roles); _start_login_capture now calls
# login_capture.header_only_capture and logs through login_capture.LOG.
from graftpunk.plugins.login_bot_check import (
    bot_check_named_nodriver,
    bot_check_named_selenium,
)
from graftpunk.plugins.login_capture import (
    emulate_focus,
)
from graftpunk.plugins.login_capture import (
    header_only_capture as _header_only_capture,  # noqa: F401
)
from graftpunk.plugins.login_capture import (
    start_login_capture as _start_login_capture,
)
from graftpunk.plugins.login_capture import (
    store_header_roles as _store_header_roles,
)
from graftpunk.plugins.login_ready import (
    NetworkActivity,
    TargetProbe,
    await_page_ready_nodriver,
    await_page_ready_selenium,
    choose_target,
    field_value_js,
    parse_target_probe,
    target_js,
    warn_ambiguous_selector,
)
from graftpunk.plugins.login_settle import (
    driver_url,
    note_login_advisory,
    note_login_url,
    note_login_url_nodriver,
    page_url_nodriver,
    success_shown_before_submit_nodriver,
    success_shown_before_submit_selenium,
    wait_for_login_outcome_nodriver,
    wait_for_login_outcome_selenium,
)

if TYPE_CHECKING:
    from graftpunk.plugins.cli_plugin import SitePlugin

# NOTE: `BrowserSession` is imported lazily inside the two login bodies below,
# NOT at module scope. This module is on the CLI's eager import path
# (cli/main.py -> cli/plugin_commands.py -> login_run.py -> here), so a
# module-level `from graftpunk import BrowserSession` pulls in the whole browser
# stack and makes EVERY `gp` invocation, even `gp --version`, fail on
# graftpunk-lite without its [browser] extra. See test_cli_import_stays_browser_free.

LOG = get_logger(__name__)

_ELEMENT_WAIT_TIMEOUT = 30  # seconds to wait for element during page transitions
_ELEMENT_RETRY_INTERVAL = 1.0  # seconds between retry attempts
_LOGIN_NAV_TIMEOUT = 60  # seconds: the login page may redirect through SSO and IdP chains
_FIELD_SETTLE_DELAY = 0.4  # seconds between send_keys and value read-back (see _fill_field)
_PUBLIC_WAIT_INTERVAL = 0.5  # seconds between looks in wait_for_element
_FIELD_FILL_ATTEMPTS = 3  # select+type attempts before giving up on a field


def _resolve_url(base_url: str, url: str) -> str:
    """Resolve a configured plugin URL against ``base_url``.

    A ``LoginConfig.url`` or a token page URL may be either a path appended to
    ``base_url`` (the common same-host case) or an **absolute** URL, used as-is,
    when the target host differs from the API ``base_url`` (e.g. a login form on
    ``www.example.com`` while the API ``base_url`` is ``api.example.com``). An
    empty string yields ``base_url`` itself.

    Args:
        base_url: The plugin's API base URL (no trailing slash).
        url: A path (``/login``), an absolute URL (``https://host/login``), or
            an empty string.

    Returns:
        The absolute URL to navigate to.
    """
    # Absolute when it carries a scheme (http/https, any case: urlsplit
    # lower-cases the scheme). Otherwise treat it as a path onto base_url.
    return url if urllib.parse.urlsplit(url).scheme else f"{base_url}{url}"


# TODO: Replace Any type annotations with proper nodriver.Tab / nodriver.Element
# types once the upstream SyntaxError in nodriver's CDP codegen is fixed for
# Python 3.14. The bug is in auto-generated CDP domain modules that use invalid
# syntax. Track: https://github.com/niceno/nodriver; when fixed, add
# nodriver.Tab and nodriver.Element to the TYPE_CHECKING import block above.
async def _select_with_retry(
    tab: Any,  # nodriver.Tab; not imported because of the upstream SyntaxError in CDP codegen
    selector: str,
    *,
    timeout: float | None = None,
    interval: float | None = None,
) -> Any:  # nodriver.Element | None
    """Wait for a CSS selector, retrying through page transitions.

    nodriver's tab.select() handles the case where an element doesn't exist
    yet (returns None, retries internally). But during cross-origin redirects
    or page transitions, the document node itself becomes invalid, causing a
    ProtocolException that bypasses select()'s retry loop.

    This wrapper catches ProtocolException and retries the entire select()
    call, giving the browser time to complete redirects and render the form.

    Args:
        tab: nodriver tab instance.
        selector: CSS selector string.
        timeout: Total seconds to wait before giving up (must be positive).
            Defaults to the current value of ``_ELEMENT_WAIT_TIMEOUT``
            (resolved at call time, not definition time, so monkeypatching
            the module constant takes effect).
        interval: Seconds between retry attempts (must be positive).
            Defaults to the current value of ``_ELEMENT_RETRY_INTERVAL``
            (resolved at call time for the same reason).

    Returns:
        The matched element, or None if not found within timeout.

    Raises:
        ValueError: If timeout or interval are not positive.
        ProtocolException: If timeout expires and last failure was a protocol error.
    """
    if timeout is None:
        timeout = _ELEMENT_WAIT_TIMEOUT
    if interval is None:
        interval = _ELEMENT_RETRY_INTERVAL
    if timeout <= 0:
        raise ValueError(f"timeout must be positive, got {timeout}")
    if interval <= 0:
        raise ValueError(f"interval must be positive, got {interval}")
    from nodriver.core.connection import ProtocolException

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last_exc: ProtocolException | None = None

    while loop.time() < deadline:
        remaining = deadline - loop.time()
        try:
            # Cap each attempt at 5s so a single tab.select() call doesn't
            # consume the full remaining budget inside nodriver's own retry loop.
            per_attempt = min(5.0, remaining)
            element = await tab.select(selector, timeout=per_attempt)
            if element is not None:
                if last_exc is not None:
                    LOG.info(
                        "login_element_retry_recovered",
                        selector=selector,
                    )
                return element
            LOG.debug(
                "login_element_select_returned_none",
                selector=selector,
                remaining=f"{remaining:.1f}s",
            )
        except ProtocolException as exc:
            if last_exc is None:
                LOG.info(
                    "login_element_retry_started",
                    selector=selector,
                    timeout=f"{timeout:.1f}s",
                    hint="Page may be redirecting; retrying element selection",
                )
            last_exc = exc
            LOG.debug(
                "login_element_retry",
                selector=selector,
                error=str(exc),
                remaining=f"{remaining:.1f}s",
            )
        await asyncio.sleep(interval)

    if last_exc is not None:
        raise last_exc
    LOG.debug("login_element_not_found", selector=selector, timeout=f"{timeout:.1f}s")
    return None


def _wait_ran_out(message: str) -> PluginError:
    """The error for a wait that ended because its time was up."""
    error = PluginError(message)
    error._timed_out = True
    return error


async def _wait_for_element(
    tab: Any,
    selector: str,
    error_context: str,
) -> None:
    """Wait for an element to appear or raise PluginError with context.

    Args:
        tab: nodriver tab instance.
        selector: CSS selector to wait for.
        error_context: Prefix for error message (e.g., "Step 1" or "Login page").

    Raises:
        PluginError: If element not found or protocol error during wait.
    """
    from nodriver.core.connection import ProtocolException

    error_msg = (
        f"{error_context}: Timed out waiting for '{selector}' to appear. "
        "The page may not have loaded or redirected as expected."
    )
    try:
        element = await _select_with_retry(tab, selector)
    except ProtocolException as exc:
        raise _wait_ran_out(error_msg) from exc
    if element is None:
        raise _wait_ran_out(error_msg)


async def wait_for_element(tab: Any, selector: str, *, timeout: float = 30.0) -> Any:
    """Wait until *selector* matches in a plugin's own ``login()``, and return the match.

    nodriver's ``tab.select`` can raise when the page navigates while it looks, as a
    page does after a sign-in, and returns None when nothing appears. This looks again
    after an error, and raises when nothing appears in time.

    Args:
        tab: The nodriver tab :meth:`SitePlugin.browser_session` yields.
        selector: A CSS selector. The first match in the page is returned, visible or not.
        timeout: Seconds to wait, whether or not the browser answers; more than 0.

    Raises:
        PluginError: Nothing matched in time. When the last look failed (a selector
            Chrome cannot parse, a closed browser), the message ends with its error.
        ValueError: *timeout* is not more than 0.
    """
    if timeout <= 0:
        raise ValueError(f"timeout must be more than 0, got {timeout}")
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        failure: Exception | None = None
        try:
            element = await answer_by(tab.query_selector(selector), end=end)
            if element is not None:
                return element
        except Exception as exc:  # broad by design: a navigation raises here, look again
            failure = exc
        remaining = end - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(_PUBLIC_WAIT_INTERVAL, remaining))
    message = f"Nothing matched '{selector}' within {timeout:g}s."
    if isinstance(failure, TimeoutError):
        message += " The browser had not answered the last look."
    elif failure is not None:
        message += f" The last look failed: {failure}"
    raise _wait_ran_out(message) from failure


class _Target(NamedTuple):
    """The element a step acts on, and its position among the selector's matches.

    The fill, the clear check, the read-back and the click all use this one
    element: the read-back finds it again by ``index`` in the live document, so it
    reads the field that was typed into even when a hidden copy comes first.
    """

    element: Any  # nodriver.Element, or a selenium WebElement
    index: int
    warned: bool  # whether the ambiguity warning has been logged for this selector


async def _baseline_url_nodriver(tab: Any) -> str:
    """The URL a ``success_url`` must move off: the page's own answer, or empty when
    the page did not answer, since ``Tab.url``'s copy may name an earlier page
    (``page_url_nodriver``). An empty baseline is the unknown one, on which the URL
    signal never holds (``_url_signal_holds``)."""
    page = await page_url_nodriver(tab)
    return page.url if page.live else ""


async def _probe_target_nodriver(tab: Any, selector: str) -> TargetProbe | None:
    """The page's account of *selector*'s matches, or None when it cannot be read."""
    try:
        raw = await tab.evaluate(target_js(selector), return_by_value=True)
    except Exception as exc:  # broad by design: the probe is best-effort, see _select_target
        LOG.debug("login_target_probe_failed", selector=selector, error=str(exc))
        return None
    return parse_target_probe(raw)


async def _query_match_nodriver(tab: Any, selector: str, index: int) -> Any:
    """Match *index* of *selector*, or None when the page changed under the query.

    A page transition invalidates the document node and nodriver's
    ``query_selector_all`` raises, which is the case ``_select_with_retry``
    absorbs for the first match; here the caller probes again.
    """
    try:
        matches = await tab.query_selector_all(selector)
    except Exception as exc:  # broad by design: a transition mid-query is retried
        LOG.debug("login_target_query_failed", selector=selector, error=str(exc))
        return None
    return matches[index] if index < len(matches) else None


async def _select_target(
    tab: Any,  # nodriver.Tab
    selector: str,
    *,
    context: str,
    site_name: str = "",
    warned: bool = False,
    wait_advice: str = "give the step a wait_for naming the state that shows it",
) -> _Target | None:
    """The element a fill or a click acts on, or None when *selector* never matched.

    ``_select_with_retry`` waits for the selector to match at all, and returns
    the first match in document order. The target probe then asks the page which
    match a user could act on (see ``login_ready.choose_target``): with several
    matches it is the first visible one, and the choice is logged with the count
    unless *warned* says it already was. A probe that cannot be read leaves the
    first match, as before. After a retry the match is looked up again, since a
    handle taken before the wait may be detached by then.

    Raises:
        PluginError: Every match stayed hidden, or the chosen one stayed disabled,
            for ``_ELEMENT_WAIT_TIMEOUT`` seconds, or the page could not be searched
            in that time. Only the last is marked as a wait that ran out: for the
            others the plugin's selector or step has to change.
    """
    from nodriver.core.connection import ProtocolException

    try:
        element = await _select_with_retry(tab, selector)
    except ProtocolException as exc:
        raise _wait_ran_out(f"{context}: not found using selector '{selector}': {exc}") from exc
    if element is None:
        return None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ELEMENT_WAIT_TIMEOUT
    first_pass = True
    while True:
        probe = await _probe_target_nodriver(tab, selector)
        if probe is None:
            return _Target(element, 0, warned)
        choice = choose_target(probe)
        if choice.index is not None:
            if probe.count > 1 and not warned:
                warn_ambiguous_selector(
                    selector=selector,
                    probe=probe,
                    chosen=choice.index,
                    context=context,
                    site_name=site_name,
                )
                warned = True
            if choice.index == 0 and first_pass:
                return _Target(element, 0, warned)
            chosen = await _query_match_nodriver(tab, selector, choice.index)
            if chosen is not None:
                return _Target(chosen, choice.index, warned)
        first_pass = False
        if loop.time() >= deadline:
            raise PluginError(
                f"{context}: selector '{selector}' {choice.problem or 'changed while it was read'} "
                f"after {_ELEMENT_WAIT_TIMEOUT:g}s. Narrow the selector to the one element a "
                f"user would act on, or {wait_advice}."
            )
        await asyncio.sleep(_ELEMENT_RETRY_INTERVAL)


async def _read_field_value(tab: Any, selector: str, index: int = 0) -> str | None:
    """Read an input's current value from the live DOM: match *index* of *selector*.

    Deliberately re-queries the document rather than using the element handle
    that was typed into: if the page swapped the form, the handle points at a
    detached node whose value is meaningless. The index is the one the target
    probe chose, so a hidden copy ahead of the field is not what gets read.

    The page-side expression always returns a JSON string, so nodriver's
    ``evaluate(return_by_value=True)`` quirk (a falsy value comes back as the
    RemoteObject itself) never applies.

    Returns:
        The value as a string. ``""`` when the selector matches nothing at that
        index in the live document (the field is not there to hold a value).
        ``None`` only when the read itself failed (evaluate raised, JS threw,
        unparseable result) -- "cannot verify", which callers must not confuse
        with "empty".
    """
    try:
        result = await tab.evaluate(field_value_js(selector, index), return_by_value=True)
    except Exception as exc:  # broad by design: verification is best-effort
        LOG.debug("login_field_readback_failed", selector=selector, error=str(exc))
        return None
    if not isinstance(result, str):
        # nodriver returns ExceptionDetails when the JS throws.
        LOG.debug(
            "login_field_readback_unparseable",
            selector=selector,
            result_type=type(result).__name__,
            detail=getattr(result, "text", None),
        )
        return None
    try:
        data = json.loads(result)
    except ValueError:
        LOG.debug("login_field_readback_unparseable", selector=selector, result_type="str")
        return None
    if not isinstance(data, dict) or not data.get("found"):
        LOG.debug("login_field_selector_vanished", selector=selector)
        return ""
    value = data.get("value")
    return value if isinstance(value, str) else None


async def _clear_field(element: Any, tab: Any, selector: str, index: int = 0) -> None:
    """Empty the field and make sure it stayed empty.

    Keystrokes from a previous attempt can flush after the renderer lag that
    the settle delay exists for; if the read-back of the same match is
    non-empty right after clearing, clear once more so nothing is doubled
    (issue #148 measured that doubled text is a worse failure than an empty
    field).
    """
    await element.clear_input()
    current = await _read_field_value(tab, selector, index)
    if current:
        LOG.debug("login_field_clear_repeated", selector=selector)
        await element.clear_input()


async def _mismatch_hint(tab: Any, selector: str, index: int) -> str:
    """Why the read-back may have missed the typed value, for the mismatch warning.

    The read-back finds the field by its position among the selector's matches.
    When the selector now picks a different match than the one typed into, the
    read-back looked at another element, and the hint says only that: the probe
    cannot tell whether a copy was added or removed ahead of the field or a
    match's visibility or disabled state changed. The retry is the same either
    way: the next attempt selects the field again.
    """
    probe = await _probe_target_nodriver(tab, selector)
    chosen = choose_target(probe).index if probe is not None else None
    if chosen is not None and chosen != index:
        return (
            f"The selector now picks match {chosen + 1}, not match {index + 1}, which "
            "was typed into and read back; re-selecting"
        )
    return "Typed into a detached node (page re-rendered the form?); re-selecting"


async def _fill_field(
    tab: Any,
    selector: str,
    value: str,
    *,
    field_name: str,
    step_idx: int | None = None,
    site_name: str = "",
) -> None:
    """Type ``value`` into the field at ``selector``, verifying it landed.

    *step_idx* is the declarative login's step; None is a plugin's own call
    (:func:`fill_field`), whose errors must not point at a step it does not have.
    Logs say whether the field held nothing or something else, never how long
    either value is: for a password that would put its length in the log.

    Server-rendered sites that re-render the login form shortly after load
    (jQuery/select2 and friends) turn field filling into a race: the handle
    from ``_select_with_retry`` can be detached by the time ``send_keys`` runs,
    the key events dispatch fine, and the characters go nowhere (issue #148).

    Each attempt re-selects the element, clears it, types, waits
    ``_FIELD_SETTLE_DELAY`` (Input.dispatchKeyEvent is acknowledged before the
    renderer updates the value, so an immediate read sees an empty field even
    on success), then reads the value back from the live DOM by selector.
    Interacting with a detached handle can also raise (click/clear resolve the
    backend node); that counts as a failed attempt, not a terminal error.

    Outcomes after ``_FIELD_FILL_ATTEMPTS``:

    - value read back equals ``value``: done.
    - read-back is non-empty but different: the site normalises input
      (lowercasing, masks, autocomplete). Warn and proceed; the browser's own
      validation still guards a genuinely empty required field.
    - read-back is empty (or the selector no longer matches anything): the
      typed value never reached the live element. Raise.
    - read-back impossible: the single fill stands (best-effort verification).

    Raises:
        PluginError: If the field cannot be found, or never accepts the value.
    """
    if step_idx is None:
        label = context = f"Field '{field_name}'"
        not_found_advice = "Check the selector against the live page."
        wait_advice = "wait for the state that shows it first (wait_for_element)"
        not_accepted_advice = "Wait for the form to settle first, or use a more specific selector."
    else:
        label = f"Step {step_idx}: Login field '{field_name}'"
        context = f"Step {step_idx}: login field '{field_name}'"
        not_found_advice = "Check your plugin's login step configuration."
        wait_advice = "give the step a wait_for naming the state that shows it"
        not_accepted_advice = "Try a step-level wait_for on the form, or a more specific selector."
    last_actual: str | None = None
    warned = False
    for attempt in range(1, _FIELD_FILL_ATTEMPTS + 1):
        target = await _select_target(
            tab,
            selector,
            context=context,
            site_name=site_name,
            warned=warned,
            wait_advice=wait_advice,
        )
        if target is None:
            raise _wait_ran_out(
                f"{label} not found using selector '{selector}'. {not_found_advice}"
            )
        element, index, warned = target
        try:
            await element.click()
            await _clear_field(element, tab, selector, index)
            await element.send_keys(value)
        except Exception as exc:
            if attempt == _FIELD_FILL_ATTEMPTS:
                raise
            LOG.warning(
                "login_field_interaction_failed",
                field=field_name,
                selector=selector,
                attempt=attempt,
                error=str(exc),
                exc_type=type(exc).__name__,
                hint="Element handle may be detached (page re-rendered the form?); re-selecting",
            )
            continue
        if not value:
            return

        await asyncio.sleep(_FIELD_SETTLE_DELAY)
        actual = await _read_field_value(tab, selector, index)
        if actual is None:
            LOG.debug("login_field_unverifiable", field=field_name, selector=selector)
            return
        if actual == value:
            if attempt > 1:
                LOG.info(
                    "login_field_fill_recovered",
                    field=field_name,
                    selector=selector,
                    attempt=attempt,
                )
            return
        last_actual = actual
        LOG.warning(
            "login_field_value_mismatch",
            field=field_name,
            selector=selector,
            attempt=attempt,
            held="something else" if actual else "nothing",
            hint=await _mismatch_hint(tab, selector, index),
        )

    if last_actual:
        LOG.warning(
            "login_field_value_normalized",
            field=field_name,
            selector=selector,
            hint=(
                "The field holds a non-empty value that differs from what was typed; "
                "the site appears to normalise input. Proceeding with the fill."
            ),
        )
        return

    raise PluginError(
        f"{label} (selector '{selector}') "
        f"did not accept input after {_FIELD_FILL_ATTEMPTS} attempts. "
        "The page appears to replace the form after load; the typed value never "
        f"reached the live element. {not_accepted_advice}"
    )


async def fill_field(tab: Any, selector: str, value: str, *, name: str = "") -> None:
    """Fill one field of a page from a plugin's own ``login()``, as gp's logins do.

    Finds the field a user could act on, clears it, types *value*, waits for the
    page to take the keys, and reads the field back. When the field holds nothing,
    or something else, it finds the field again and retypes, three attempts in all.

    Three fills are accepted without the value being confirmed: a field that ends up
    holding something else, with a warning, since a site may reformat what is typed;
    a field that cannot be read back; and an empty *value*, which only clears the
    field.

    For the nodriver tab :meth:`SitePlugin.browser_session` yields. Do not use it on
    a field whose page moves on by itself once the field is full (some one-time-code
    boxes): the read-back would find the field gone and look for it again.

    Args:
        tab: The nodriver tab.
        selector: A CSS selector for the field.
        value: The text to type. It is never logged, and neither is its length.
        name: What errors and logs call the field. Defaults to *selector*.

    Raises:
        PluginError: The field was not found, stayed disabled, or matched only hidden
            elements when there were several; it could not be typed into; or it was
            empty after the last attempt. Each attempt waits up to 30 seconds for the
            field to appear and as long again for it to become usable. A browser that
            does not answer, as while a page's ``alert()`` is open, is waited for with
            no limit.
    """
    field_name = name or selector
    try:
        await _fill_field(tab, selector, value, field_name=field_name)
    except PluginError:
        raise
    except Exception as exc:  # broad by design: one error type for a plugin to handle
        raise PluginError(
            f"Field '{field_name}' (selector '{selector}') could not be filled: {exc}"
        ) from exc


def _build_token_cache(
    token_config: Any,
    token_results: dict[str, str],
) -> dict[str, Any]:
    """Build CachedToken dict from extracted token values.

    Args:
        token_config: Token extraction configuration with .tokens list.
        token_results: Mapping of token names to extracted values.

    Returns:
        Dict mapping token names to CachedToken instances.
    """
    from graftpunk.tokens import CachedToken

    tcache: dict[str, CachedToken] = {}
    for t in token_config.tokens:
        if t.name in token_results:
            tcache[t.name] = CachedToken(
                name=t.name,
                value=token_results[t.name],
                extracted_at=time.time(),
                ttl=t.cache_duration,
            )
    return tcache


async def _extract_and_cache_tokens_nodriver(
    plugin: SitePlugin,
    session: Any,
    tab: Any,
    base_url: str,
) -> None:
    """Extract and cache tokens for nodriver backend during login.

    Args:
        plugin: Plugin instance with optional token_config.
        session: Browser session to cache tokens on.
        tab: Active nodriver tab to extract from.
        base_url: Plugin base URL.
    """
    token_config = getattr(plugin, "token_config", None)
    if token_config is None:
        return

    from graftpunk import tokens as gp_tokens

    page_tokens = [t for t in token_config.tokens if t.source == "page"]
    token_results: dict[str, str] = {}
    notes: dict[str, str] = {}
    if page_tokens:
        try:
            token_results = await gp_tokens.extract_tokens_from_tab(tab, page_tokens, base_url)
        except Exception as exc:  # broad by design: best-effort, the login already succeeded
            LOG.warning(
                "login_token_extraction_failed",
                plugin=plugin.site_name,
                error=str(exc),
                exc_type=type(exc).__name__,
            )
            notes.update({t.name: f"the read raised {type(exc).__name__}" for t in page_tokens})

    _read_cookie_tokens(session, token_config, token_results, notes)
    tcache = _build_token_cache(token_config, token_results)
    if tcache:
        setattr(session, gp_tokens._CACHE_ATTR, tcache)
        LOG.info("login_tokens_extracted", count=len(tcache))
    _warn_missing_login_tokens(plugin, token_config, token_results, notes)


def _read_cookie_tokens(
    session: Any, token_config: Any, token_results: dict[str, str], notes: dict[str, str]
) -> None:
    """Read each cookie token from *session*'s jar into *token_results*. A name
    the jar holds on several domains with one value is that value; with several
    values it is not read, and *notes* says why."""
    from requests.cookies import CookieConflictError

    for t in token_config.tokens:
        if t.source != "cookie" or not t.cookie_name:
            continue
        try:
            val = session.cookies.get(t.cookie_name)
        except CookieConflictError:
            values = {c.value for c in session.cookies if c.name == t.cookie_name}
            if len(values) == 1:
                val = values.pop()
            else:
                domains = {c.domain for c in session.cookies if c.name == t.cookie_name}
                notes[t.name] = f"set on {len(domains)} domains with different values"
                continue
        if val:
            token_results[t.name] = val


def _extract_and_cache_tokens_selenium(
    plugin: SitePlugin,
    session: Any,
    base_url: str,
) -> None:
    """Extract and cache tokens for selenium backend during login.

    Args:
        plugin: Plugin instance with optional token_config.
        session: Browser session with driver to extract from.
        base_url: Plugin base URL.
    """
    token_config = getattr(plugin, "token_config", None)
    if token_config is None:
        return

    from graftpunk.tokens import _CACHE_ATTR, _poll_page_tokens_sync

    token_results: dict[str, str] = {}
    notes: dict[str, str] = {}
    for t in token_config.tokens:
        if t.source != "page":
            continue
        url = _resolve_url(base_url, t.page_url)
        try:
            session.driver.get(url)
            token_results.update(
                _poll_page_tokens_sync(lambda: session.driver.page_source, [t], url, "login_token")
            )
        except Exception as exc:  # broad by design: best-effort token extraction
            LOG.warning("login_token_extraction_failed", token=t.name, error=str(exc))
            notes[t.name] = f"the read raised {type(exc).__name__}"

    _read_cookie_tokens(session, token_config, token_results, notes)
    tcache = _build_token_cache(token_config, token_results)
    if tcache:
        setattr(session, _CACHE_ATTR, tcache)
        LOG.info("login_tokens_extracted", count=len(tcache))
    _warn_missing_login_tokens(plugin, token_config, token_results, notes)


def _warn_missing_login_tokens(
    plugin: SitePlugin,
    token_config: Any,
    token_results: dict[str, str],
    notes: dict[str, str],
) -> None:
    """Say which tokens the login read none of, as an advisory of the login's
    verdict and as ``login_tokens_missing``, with why where it is known (*notes*). It runs
    after the read and before the session is saved; the login still succeeds,
    and a command reads a missing token again before it runs. A
    ``response_header`` token is never read at login, so it is not reported."""
    missing = [
        t
        for t in token_config.tokens
        if t.source in ("page", "cookie") and t.name not in token_results
    ]
    if not missing:
        return
    LOG.warning(
        "login_tokens_missing",
        plugin=plugin.site_name,
        tokens=[t.name for t in missing],
        reasons={t.name: notes[t.name] for t in missing if t.name in notes},
    )

    def describe(t: Any) -> str:
        where = f"cookie {t.cookie_name}" if t.source == "cookie" else f"page {t.page_url}"
        note = notes.get(t.name)
        return f"{t.name} ({where}: {note})" if note else f"{t.name} ({where})"

    note_login_advisory(
        f"The login succeeded but did not read token(s) {', '.join(map(describe, missing))}. "
        "Each command reads a missing token again before it runs (over HTTP, then in a "
        "browser for a page token whose extraction allows it). For a page that "
        "renders its token late, raise Token.wait; for a site that refuses a headless "
        "browser, set TokenConfig(headless=False)."
    )


def generate_login_method(plugin: SitePlugin) -> Any:
    """Generate a login method from declarative plugin attributes.

    Returns an async function for nodriver backend, sync for selenium.

    Args:
        plugin: Plugin instance with declarative login attributes.

    Returns:
        Callable login method (async or sync depending on backend).
    """
    # TODO: Both _generate_nodriver_login and _generate_selenium_login contain
    # identical "no login configuration" guards (checking plugin.login_config is
    # None). Extract this check here in generate_login_method() so the guard
    # runs once at generation time rather than at every login() call. This also
    # removes duplication between the two generators.
    backend = getattr(plugin, "backend", "selenium")

    login = (
        _generate_nodriver_login(plugin)
        if backend == "nodriver"
        else _generate_selenium_login(plugin)
    )
    # Lets the CLI tell a generated login from a plugin's hand-written one
    # (help text, which options to offer) without inspecting docstrings.
    login._gp_generated_login = True
    return login


def _generate_nodriver_login(plugin: SitePlugin) -> Any:
    """Generate async login method for nodriver backend."""

    async def login(
        credentials: dict[str, str],
        *,
        headless: bool | None = None,
        observe_mode: str = "off",
        session_name: str | None = None,
        account_identifier: str | None = None,
    ) -> bool:
        """Log in with a nodriver browser.

        Args:
            credentials: Field name -> value.
            headless: Override ``LoginConfig.headless`` for this call; None
                means use the config value.
            observe_mode: "off" or "full". "full" records an observe run
                (screenshot, page source, HAR with bodies, console) under the
                plugin's session name, whether or not the login succeeds.
            session_name: The operating session name to cache under; None
                falls back to ``plugin.session_name``. The CLI passes the
                account-qualified name it computed (``base@label``).
            account_identifier: The unslugified login identifier to record in
                the cached session's metadata; None records nothing.
        """
        if plugin.login_config is None:
            raise PluginError(
                f"Plugin '{plugin.site_name}' has no login configuration. "
                "Add a LoginConfig to your plugin definition."
            )
        base_url = plugin.base_url.rstrip("/")
        login_url = plugin.login_config.url
        login_target = _resolve_url(base_url, login_url)
        failure_text = plugin.login_config.failure
        run_headless = plugin.login_config.headless if headless is None else headless

        from graftpunk import BrowserSession  # lazy: graftpunk-lite may lack it

        # A headless browser answers JavaScript dialogs from its start, before this
        # first navigation, so one the login page opens while loading is answered
        # too (#320, NoDriverBackend).
        async with BrowserSession(backend="nodriver", headless=run_headless) as session:
            try:
                # Not asyncio.timeout: the browser stays open until the session exits,
                # which may use its connection (graftpunk.cdp_wait: why that matters).
                tab = await answer_within(session.driver.get(login_target), _LOGIN_NAV_TIMEOUT)
            except TimeoutError:
                LOG.error(
                    "login_page_navigation_timeout",
                    plugin=plugin.site_name,
                    url=login_target,
                    timeout=_LOGIN_NAV_TIMEOUT,
                )
                raise PluginError(
                    f"Timed out loading login page ({_LOGIN_NAV_TIMEOUT}s). "
                    f"The site may be unreachable or blocked by a WAF. "
                    f"URL: {login_target}"
                ) from None

            await emulate_focus(tab, plugin.site_name)

            # Header capture for role extraction; a full observe run when requested.
            _header_capture, observe_storage = _start_login_capture(
                plugin,
                "nodriver",
                session.driver,
                observe_mode,
                get_tab=lambda: tab,
                session_name=session_name,
                headless=run_headless,
            )
            await _header_capture.start_capture_async()
            # After the capture: its start enables the Network domain these events need.
            network = NetworkActivity()
            try:
                async with bot_check_named_nodriver(plugin, tab):
                    return await _run_nodriver_steps(
                        plugin=plugin,
                        session=session,
                        tab=tab,
                        credentials=credentials,
                        login_target=login_target,
                        failure_text=failure_text,
                        base_url=base_url,
                        header_capture=_header_capture,
                        session_name=session_name,
                        account_identifier=account_identifier,
                        network=network if network.attach(tab) else None,
                    )
            finally:
                await note_login_url_nodriver(tab)
                if observe_storage is not None:
                    from graftpunk.observe.run import save_observe_run

                    # Never let a storage problem replace the login outcome
                    # (or the PluginError being unwound) with a disk error.
                    try:
                        await save_observe_run(
                            observe_storage,
                            _header_capture,
                            "login",
                            console=gp_console.err_console,
                            redact=Redaction.from_credentials(credentials),
                        )
                    except Exception as exc:  # broad by design: diagnostics are best-effort
                        LOG.error(
                            "login_observe_save_failed",
                            plugin=plugin.site_name,
                            run_dir=str(observe_storage.run_dir),
                            error=str(exc),
                            exc_type=type(exc).__name__,
                        )

    return login


async def _run_nodriver_steps(
    *,
    plugin: SitePlugin,
    session: Any,
    tab: Any,
    credentials: dict[str, str],
    login_target: str,
    failure_text: str,
    base_url: str,
    header_capture: Any,
    session_name: str | None = None,
    account_identifier: str | None = None,
    network: NetworkActivity | None = None,
) -> bool:
    """Execute the configured login steps on an open tab and cache on success.

    *session_name* and *account_identifier* are the operating identity the CLI
    computed; both default to None, which caches under ``plugin.session_name``
    with no recorded identifier. *network* feeds the readiness wait the page's
    requests in flight; None leaves it the DOM probe alone.
    """
    assert plugin.login_config is not None  # noqa: S101 (checked by caller)
    # Top-level wait_for: wait for a specific element before any steps
    # (e.g., a form that appears after a redirect completes)
    if plugin.login_config.wait_for:
        await _wait_for_element(tab, plugin.login_config.wait_for, "Login page")

    # The URL the last submit was clicked from: a success_url signal counts only
    # once the page has moved off it (see _missing_login_signals). The flag tells
    # "no submit was clicked", where the URL at the start of the wait is the right
    # baseline, from "the read at click time came back empty", where re-reading
    # after the steps would take the post-login URL as the baseline and no later
    # URL could ever differ from it.
    pre_submit_url = ""
    submit_clicked = False
    warned_success = False
    # Execute each step in sequence: wait_for -> fill fields -> submit -> delay
    for step_idx, step in enumerate(plugin.login_config.steps, start=1):
        # Step-level wait_for: wait for element before this step
        if step.wait_for:
            await _wait_for_element(tab, step.wait_for, f"Step {step_idx}")
        elif not (step_idx == 1 and plugin.login_config.wait_for):
            # No marker named for this step: wait for the page to load and go quiet,
            # so a click does not land before the script that handles it (#275).
            await await_page_ready_nodriver(
                tab,
                budget=plugin.login_config.timeout,
                step=step_idx,
                site_name=plugin.site_name,
                network=network,
            )

        # Fill fields, verifying each value landed (see _fill_field)
        for field_name, selector in step.fields.items():
            value = credentials.get(field_name, "")
            try:
                await _fill_field(
                    tab,
                    selector,
                    value,
                    field_name=field_name,
                    step_idx=step_idx,
                    site_name=plugin.site_name,
                )
            except PluginError:
                raise
            except Exception as exc:
                raise PluginError(
                    f"Step {step_idx}: Failed to fill login field '{field_name}' "
                    f"(selector: '{selector}'): {exc}"
                ) from exc

        # Click submit if specified for this step
        if step.submit:
            try:
                submit = await _select_target(
                    tab, step.submit, context=f"Step {step_idx}: submit", site_name=plugin.site_name
                )
                if submit is None:
                    raise _wait_ran_out(
                        f"Step {step_idx}: Submit button not found "
                        f"using selector '{step.submit}'. "
                        "Check your plugin's login step configuration."
                    )
                # Once per login: a success element already on the page would pass
                # the wait before the login happens.
                warned_success = warned_success or await success_shown_before_submit_nodriver(
                    tab, login_config=plugin.login_config, site_name=plugin.site_name
                )
                pre_submit_url = await _baseline_url_nodriver(tab)
                submit_clicked = True
                await submit.element.click()
            except PluginError:
                raise
            except Exception as exc:
                raise PluginError(
                    f"Step {step_idx}: Failed to click submit button "
                    f"(selector: '{step.submit}'): {exc}"
                ) from exc

        # Step-level delay after submit
        if step.delay > 0:
            await asyncio.sleep(step.delay)

    login_config = plugin.login_config
    if not submit_clicked:
        pre_submit_url = await _baseline_url_nodriver(tab)
    # The page settles on its own schedule after the last step: login_settle owns
    # the wait, whichever signals this plugin configured.
    if not await wait_for_login_outcome_nodriver(
        tab=tab,
        login_config=login_config,
        failure_text=failure_text,
        site_name=plugin.site_name,
        pre_submit_url=pre_submit_url,
    ):
        return False

    # Capture current URL before caching: the session's recorded domain comes from
    # it. Only the page's own answer is used; Tab.url's copy may name a page from
    # before the submit (an identity provider's), so an unanswered read leaves the
    # login URL.
    page = await page_url_nodriver(tab)
    session.current_url = page.url if page.live else login_target

    # Extract header roles from captured network requests
    _store_header_roles(session, header_capture, base_url)

    # Transfer cookies and cache
    await session.transfer_nodriver_cookies_to_session()

    # Extract tokens using the already-open browser (avoids separate launch)
    try:
        await _extract_and_cache_tokens_nodriver(plugin, session, tab, base_url)
    except Exception as exc:  # broad by design: best-effort, login already succeeded
        LOG.warning(
            "login_token_extraction_failed",
            plugin=plugin.site_name,
            error=str(exc),
        )

    cache_login_session(plugin, session, name=session_name, identifier=account_identifier)
    return True


def _generate_selenium_login(plugin: SitePlugin) -> Any:
    """Generate sync login method for selenium backend."""

    def login(
        credentials: dict[str, str],
        *,
        headless: bool | None = None,
        observe_mode: str = "off",
        session_name: str | None = None,
        account_identifier: str | None = None,
    ) -> bool:
        """Log in with a selenium browser.

        Args:
            credentials: Field name -> value.
            headless: Override ``LoginConfig.headless`` for this call; None
                means use the config value.
            observe_mode: "off" or "full". "full" makes the BrowserSession
                record an observe run (HAR, console, error screenshot) under
                the plugin's session name.
            session_name: The operating session name to cache under; None
                falls back to ``plugin.session_name``. The CLI passes the
                account-qualified name it computed (``base@label``).
            account_identifier: The unslugified login identifier to record in
                the cached session's metadata; None records nothing.
        """
        if plugin.login_config is None:
            raise PluginError(
                f"Plugin '{plugin.site_name}' has no login configuration. "
                "Add a LoginConfig to your plugin definition."
            )
        base_url = plugin.base_url.rstrip("/")
        login_url = plugin.login_config.url
        login_target = _resolve_url(base_url, login_url)
        failure_text = plugin.login_config.failure
        run_headless = plugin.login_config.headless if headless is None else headless

        from graftpunk import BrowserSession  # lazy: graftpunk-lite may lack it

        # BrowserSession owns observe for selenium (its capture drains Chrome's
        # performance log, which is single-consumer), so hand it the mode and
        # the session name the run should be filed under. The header-role
        # capture reads that log too, with observe off as well.
        browser_session = BrowserSession(
            backend="selenium",
            headless=run_headless,
            observe_mode=observe_mode,
            performance_log=True,
        )
        # The driver is up from here on, and a Ctrl+C no longer reaches its
        # chromedriver and Chrome (#335): until the with block owns them,
        # anything that leaves this function quits them.
        try:
            # The operating name the CLI computed, so the write-back and any
            # observe run land under this account's session (#151).
            browser_session.session_name = session_name or plugin.session_name
            # The observe HAR carries the login POST; scrub the credentials.
            browser_session.observe_redact = Redaction.from_credentials(credentials)
        except BaseException:
            browser_session.quit()
            raise
        with browser_session as session:
            # Header capture for role extraction: reuse the session's observe
            # capture when it has one, else start a lightweight one.
            _header_capture = session.capture if observe_mode != "off" else None
            if _header_capture is None:
                from graftpunk.observe.capture import create_capture_backend

                _header_capture = create_capture_backend(
                    "selenium", session.driver, record_request_bodies=False, record_console=False
                )
                _header_capture.start_capture()

            session.driver.get(login_target)

            # Top-level wait_for is not supported for selenium
            if plugin.login_config.wait_for:
                raise PluginError(
                    f"Plugin '{plugin.site_name}' uses wait_for, which requires "
                    "the nodriver backend. Set backend='nodriver' or remove wait_for."
                )

            try:
                with bot_check_named_selenium(plugin, session.driver):
                    return _run_selenium_steps(
                        plugin=plugin,
                        session=session,
                        credentials=credentials,
                        login_target=login_target,
                        failure_text=failure_text,
                        base_url=base_url,
                        header_capture=_header_capture,
                        session_name=session_name,
                        account_identifier=account_identifier,
                    )
            finally:
                note_login_url(lambda: driver_url(session.driver))

    return login


def _query_match_selenium(driver: Any, selector: str, index: int) -> Any:
    """The selenium twin of :func:`_query_match_nodriver`."""
    try:
        matches = driver.find_elements("css selector", selector)
    except Exception as exc:  # broad by design: a transition mid-query is retried
        LOG.debug("login_target_query_failed", selector=selector, error=str(exc))
        return None
    return matches[index] if index < len(matches) else None


def _find_target_selenium(
    driver: Any, selector: str, *, context: str, site_name: str, warned: bool = False
) -> _Target:
    """The selenium twin of :func:`_select_target`.

    ``find_element`` raises when nothing matches, as it always did here; the
    probe then picks among the matches the same way.
    """
    element = driver.find_element("css selector", selector)
    deadline = time.monotonic() + _ELEMENT_WAIT_TIMEOUT
    first_pass = True
    while True:
        try:
            raw = driver.execute_script("return " + target_js(selector))
        except Exception as exc:  # broad by design: the probe is best-effort
            LOG.debug("login_target_probe_failed", selector=selector, error=str(exc))
            return _Target(element, 0, warned)
        probe = parse_target_probe(raw)
        if probe is None:
            return _Target(element, 0, warned)
        choice = choose_target(probe)
        if choice.index is not None:
            if probe.count > 1 and not warned:
                warn_ambiguous_selector(
                    selector=selector,
                    probe=probe,
                    chosen=choice.index,
                    context=context,
                    site_name=site_name,
                )
                warned = True
            if choice.index == 0 and first_pass:
                return _Target(element, 0, warned)
            chosen = _query_match_selenium(driver, selector, choice.index)
            if chosen is not None:
                return _Target(chosen, choice.index, warned)
        first_pass = False
        if time.monotonic() >= deadline:
            raise PluginError(
                f"{context}: selector '{selector}' {choice.problem or 'changed while it was read'} "
                f"after {_ELEMENT_WAIT_TIMEOUT:g}s. Narrow the selector to the one element a "
                "user would act on."
            )
        time.sleep(_ELEMENT_RETRY_INTERVAL)


def _run_selenium_steps(
    *,
    plugin: SitePlugin,
    session: Any,
    credentials: dict[str, str],
    login_target: str,
    failure_text: str,
    base_url: str,
    header_capture: Any,
    session_name: str | None,
    account_identifier: str | None,
) -> bool:
    """The selenium twin of :func:`_run_nodriver_steps`."""
    assert plugin.login_config is not None  # noqa: S101 (checked by caller)
    # Imported per call, not when the login is generated: generation runs as the
    # plugin registers, and graftpunk-lite has no selenium.
    import selenium.common.exceptions

    # The URL the last submit was clicked from, and whether one was clicked
    # at all: the nodriver path above carries the same pair, for the same
    # reason (see the comment there).
    pre_submit_url = ""
    submit_clicked = False
    warned_success = False
    # Execute each step in sequence
    for step_idx, step in enumerate(plugin.login_config.steps, start=1):
        # Step-level wait_for is not supported for selenium
        if step.wait_for:
            raise PluginError(
                f"Step {step_idx}: step.wait_for is not supported for selenium. "
                "Use nodriver for per-step wait_for."
            )
        # The page loaded and quiet before the step acts on it (#275).
        await_page_ready_selenium(
            session.driver,
            budget=plugin.login_config.timeout,
            step=step_idx,
            site_name=plugin.site_name,
        )

        # Fill fields (click before send_keys to prevent keystroke loss)
        for field_name, selector in step.fields.items():
            value = credentials.get(field_name, "")
            try:
                element = _find_target_selenium(
                    session.driver,
                    selector,
                    context=f"Step {step_idx}: login field '{field_name}'",
                    site_name=plugin.site_name,
                ).element
                element.click()
                element.send_keys(value)
            except PluginError:
                raise
            except selenium.common.exceptions.WebDriverException as exc:
                raise PluginError(
                    f"Step {step_idx}: Failed to fill login field '{field_name}' "
                    f"(selector: '{selector}'): {exc}"
                ) from exc

        # Click submit if specified for this step
        if step.submit:
            try:
                submit_el = _find_target_selenium(
                    session.driver,
                    step.submit,
                    context=f"Step {step_idx}: submit",
                    site_name=plugin.site_name,
                ).element
                # Once per login, as in the nodriver body.
                warned_success = warned_success or success_shown_before_submit_selenium(
                    session.driver, login_config=plugin.login_config, site_name=plugin.site_name
                )
                pre_submit_url = driver_url(session.driver)
                submit_clicked = True
                submit_el.click()
            except PluginError:
                raise
            except selenium.common.exceptions.WebDriverException as exc:
                raise PluginError(
                    f"Step {step_idx}: Failed to click submit button "
                    f"(selector: '{step.submit}'): {exc}"
                ) from exc

        # Step-level delay after submit
        if step.delay > 0:
            time.sleep(step.delay)

    # The page settles on its own schedule after the last step: login_settle
    # owns the wait, whichever signals this plugin configured.
    if not wait_for_login_outcome_selenium(
        driver=session.driver,
        login_config=plugin.login_config,
        failure_text=failure_text,
        site_name=plugin.site_name,
        pre_submit_url=pre_submit_url if submit_clicked else driver_url(session.driver),
    ):
        return False

    # Capture current URL before caching (used for domain display)
    try:
        session.current_url = session.driver.current_url
    except Exception as exc:  # broad by design: the URL is display metadata, not the login
        LOG.debug("login_url_capture_failed", error=str(exc), backend="selenium")
        session.current_url = login_target

    # Stop capture to parse perf log, then extract roles
    header_capture.stop_capture()
    _store_header_roles(session, header_capture, base_url)

    # Cache session
    session.transfer_driver_cookies_to_session()

    # Extract tokens using the already-open browser (avoids separate launch)
    try:
        _extract_and_cache_tokens_selenium(plugin, session, base_url)
    except Exception as exc:  # broad by design: best-effort, login already succeeded
        LOG.warning(
            "login_token_extraction_failed",
            plugin=plugin.site_name,
            error=str(exc),
        )

    cache_login_session(plugin, session, name=session_name, identifier=account_identifier)
    return True
