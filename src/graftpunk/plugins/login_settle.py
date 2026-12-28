"""The post-submit wait of the declarative login engine.

After the last login step the page settles on its own schedule: a site that
finishes through an identity-provider redirect can take tens of seconds to mint
its cookies. This module owns the wait that follows, for both backends: the poll
for the configured success or failure signal, the rule one tick is decided by,
the document-readiness wait, and the grace window a login with no success signal
spends watching for its failure text.

``login_engine`` drives the wait through ``wait_for_login_outcome_nodriver`` and
``wait_for_login_outcome_selenium``, and reads the page's URL through
``page_url_nodriver`` (the page's ``location.href``, since nodriver's ``Tab.url``
is a copy that does not follow a navigation) and ``driver_url``, which never
raise. Everything else here is internal to the wait.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import fnmatch
import functools
import json
import time
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from graftpunk.cdp_wait import answer_by, answer_within
from graftpunk.exceptions import PluginError
from graftpunk.logging import get_logger

if TYPE_CHECKING:
    from graftpunk.plugins.cli_plugin import LoginConfig

LOG = get_logger(__name__)

_LOGIN_POLL_INTERVAL = 0.5  # seconds between post-submit checks for the login signal
# Seconds a login with no configured success signal watches for its failure signal.
# The engine slept this long before the poll existed, and a site that renders its
# error a second or two after the submit needs the window to say anything at all.
_NO_SIGNAL_GRACE = 3.0
# Page text that identifies a rate-limited response (HTTP 429 body) rather than
# a login outcome. Matched case-insensitively against the post-submit page.
_RATE_LIMIT_MARKERS = ("too many requests",)


@dataclasses.dataclass
class LoginVerdict:
    """What a login run under :func:`recording_login_verdict` ended on.

    The CLI prints the verdict as its last line, after whatever the browser and
    the capture logged on the way (#275), so the reason has to travel with it
    rather than sit in a warning that a truncated terminal may have dropped.

    Attributes:
        reason: Why the login did not complete, phrased to follow "Login did not
            complete for <site>: ". Empty when it completed, when it failed by
            raising (the exception is the reason), or when a hand-written login
            returned False without going through this module.
        url: The page the login ended on, or empty when it could not be read.
        url_live: False when *url* is nodriver's ``Tab.url`` copy, which may name a
            page from before the last navigation, because the page did not answer.
        advisories: Warnings about a login that goes on, for whoever ran it to show.
    """

    reason: str = ""
    url: str = ""
    url_live: bool = True
    advisories: list[str] = dataclasses.field(default_factory=list)


_VERDICT: ContextVar[LoginVerdict | None] = ContextVar("graftpunk_login_verdict", default=None)


@contextlib.contextmanager
def recording_login_verdict(verdict: LoginVerdict) -> Iterator[LoginVerdict]:
    """Collect the verdict of the login run inside the block into *verdict*.

    A coroutine run with ``asyncio.run`` inside the block sees the same
    :class:`LoginVerdict`, because its task copies the current context and the
    copy holds a reference to this object.
    """
    token = _VERDICT.set(verdict)
    try:
        yield verdict
    finally:
        _VERDICT.reset(token)


def note_login_failure(reason: str) -> None:
    """Record why the login did not complete, when a verdict is being collected."""
    verdict = _VERDICT.get()
    if verdict is not None:
        verdict.reason = reason


def note_login_advisory(text: str) -> bool:
    """Record a warning for whoever ran the login. False when no verdict is being
    collected, and so nothing was recorded."""
    verdict = _VERDICT.get()
    if verdict is None:
        return False
    verdict.advisories.append(text)
    return True


def note_login_url(read_url: Callable[[], str]) -> None:
    """Record the page the login ended on, when a verdict is being collected.

    Takes the read rather than the URL so a login nobody is collecting a verdict
    for (a direct call, a test) makes no extra request of the browser.
    """
    verdict = _VERDICT.get()
    if verdict is not None:
        verdict.url = read_url()


def _rate_limit_marker_in(page_text: str) -> bool:
    """Whether this page reads as a response from the site's rate limiter."""
    lowered = page_text.lower()
    return any(marker in lowered for marker in _RATE_LIMIT_MARKERS)


def _warn_no_login_validation(site_name: str) -> None:
    """Log a warning when no login validation is configured."""
    LOG.warning(
        "login_no_validation_configured",
        plugin=site_name,
        hint="Consider adding login_failure or login_success to validate login result",
    )


def _warn_rate_limited(site_name: str) -> None:
    """Log a warning when the page came from the site's rate limiter."""
    note_login_failure(
        "the site answered with its rate-limit page (Too Many Requests), which is "
        "not a credentials problem; wait before retrying"
    )
    LOG.warning(
        "login_rate_limited",
        plugin=site_name,
        hint=(
            "The site returned a 'Too Many Requests' page. This is not a "
            "credentials problem; wait before retrying."
        ),
    )


def _warn_failure_text(site_name: str, failure_text: str) -> None:
    """Log a warning when the configured failure text is on the page."""
    note_login_failure(f"the page shows the configured failure text '{failure_text}'")
    LOG.warning(
        "login_failure_text_detected",
        plugin=site_name,
        text=failure_text,
        hint=(
            "The configured failure text is on the page. Sites show it for "
            "wrong credentials, but also for an empty or malformed submission."
        ),
    )


def failure_text_on_page(page_text: str, failure_text: str) -> bool:
    """Whether the configured failure text *failure_text* is on the page: a
    case-insensitive substring of *page_text*, the raw serialized document (inline
    scripts, templates, and escaped characters as written). The one rule every
    failure check uses, and the one the recorder's failure-text suggestions are
    checked by (:mod:`graftpunk.observe.failure_text`). An empty one never is."""
    return failure_text_on_lowered_page(page_text.lower(), failure_text)


def failure_text_on_lowered_page(lowered_page: str, failure_text: str) -> bool:
    """:func:`failure_text_on_page` for a page already lower-cased (*lowered_page*),
    so a caller checking many texts against one page lower-cases it once."""
    return bool(failure_text) and failure_text.lower() in lowered_page


def _check_login_result(*, page_text: str, failure_text: str, site_name: str) -> bool:
    """Rule on the last page a login with no success signal was able to read.

    The two grace-window watchers are the only callers, and a login on that path
    has no success signal by definition, so the page text and the configured
    failure text are everything there is to go on. The element-versus-marker rule
    belongs to ``_login_tick_verdict``, which the signal poll decides its ticks
    with.

    Args:
        page_text: Current page text/source content.
        failure_text: Text to search for indicating failure (empty = skip).
        site_name: Plugin name (for logging).

    Returns:
        True if login appears successful, False if it failed.
    """
    # A rate-limited response is a page from the site's limiter, not a verdict on
    # the credentials, and nothing on this path speaks for the login, so the
    # marker rules.
    if _rate_limit_marker_in(page_text):
        _warn_rate_limited(site_name)
        return False

    if failure_text_on_page(page_text, failure_text):
        _warn_failure_text(site_name, failure_text)
        return False

    if not failure_text:
        _warn_no_login_validation(site_name)

    return True


# One poll tick's reading of the page, before the deadline is consulted. A failing
# tick names its reason, so the loop that ends on it can log that reason and no
# failure the wait returns is left unexplained (tidy round, 2026-09-13). The four
# values are a closed set, named once here, so a typo in one of them is a type
# error rather than a tick that silently never matches.
_TickVerdict = Literal["pending", "success", "failure_text", "rate_limited"]
_TICK_PENDING: Final[_TickVerdict] = "pending"
_TICK_SUCCESS: Final[_TickVerdict] = "success"
_TICK_FAILURE_TEXT: Final[_TickVerdict] = "failure_text"
_TICK_RATE_LIMITED: Final[_TickVerdict] = "rate_limited"
_TICK_FAILURES: Final = (_TICK_FAILURE_TEXT, _TICK_RATE_LIMITED)


def _success_signal_configured(login_config: LoginConfig) -> bool:
    """Whether there is a post-submit success signal to wait for at all."""
    return bool(login_config.success or login_config.success_url)


def _url_signal_holds(*, url: str, pre_submit_url: str, success_url: str) -> bool:
    """Whether the URL half of the success signal holds for this reading of the page.

    A URL signal means a navigation happened, so it counts only once the URL differs
    from *pre_submit_url*, the one read just before the last submit: a glob loose
    enough to match the login page itself (``*example.com*``) would otherwise report
    success on the first tick and cache a pre-login session.

    An empty *pre_submit_url* is not a baseline but the absence of one (the read came
    back empty, which nodriver does mid-navigation), and every readable URL differs
    from it, which handed the same loose glob the same false success. With no known
    baseline the URL signal cannot be confirmed at all, so it never holds; the wait
    says so in its debug trail and in the timeout warning. The nodriver login passes
    an empty baseline too when the page did not answer its URL read
    (``page_url_nodriver``), since ``Tab.url``'s copy may name an earlier page.

    An empty *url* is no reading of the page at all: the nodriver tick passes one
    for a URL that is only ``Tab.url``'s copy (see ``_decide_login_tick``), and a
    glob of ``*`` would otherwise match it.
    """
    return (
        bool(url)
        and bool(pre_submit_url)
        and url != pre_submit_url
        and fnmatch.fnmatchcase(url, success_url)
    )


def _missing_login_signals(
    *,
    url: str,
    pre_submit_url: str,
    success_found: bool | None,
    success_selector: str,
    success_url: str,
) -> list[str]:
    """The configured success signals that do not hold for this reading of the page.

    Empty when every configured signal holds, so ``not _missing_login_signals(...)``
    is the success test and the same list names what never appeared in the timeout
    warning.
    """
    missing: list[str] = []
    if success_selector and success_found is not True:
        missing.append(f"success element '{success_selector}'")
    if success_url and not _url_signal_holds(
        url=url, pre_submit_url=pre_submit_url, success_url=success_url
    ):
        missing.append(f"success URL pattern '{success_url}'")
    return missing


def _page_text_decides(
    *, failure_text: str, url: str, pre_submit_url: str, success_url: str, last_tick: bool
) -> bool:
    """Whether this tick's verdict can turn on the page text.

    The page text is the whole document and the expensive part of a tick, and only
    two rules read it: the configured failure text, and the rate-limit marker,
    which vetoes a URL signal on the tick it starts to hold (a limiter answering
    the post-submit redirect serves its 429 body at the landing URL itself). A tick
    with no failure text to look for, on a URL that has not arrived, is decided by
    the success element alone, so it leaves the document where it is.

    The deadline tick reads the page whatever the configuration says. A login whose
    only signal is a ``success`` selector otherwise never fetched a document at all,
    so a site answering the submit with its rate-limit page burned the whole timeout
    and the warning pointed at the selector instead of the limiter.
    That costs one extra document read per failed wait and none per successful one.
    """
    if failure_text or last_tick:
        return True
    return bool(success_url) and _url_signal_holds(
        url=url, pre_submit_url=pre_submit_url, success_url=success_url
    )


def _page_text_decides_for_url(
    url: str, *, failure_text: str, pre_submit_url: str, success_url: str, last_tick: bool
) -> bool:
    """:func:`_page_text_decides` for a *url* the nodriver tick reads itself."""
    return _page_text_decides(
        failure_text=failure_text,
        url=url,
        pre_submit_url=pre_submit_url,
        success_url=success_url,
        last_tick=last_tick,
    )


def _always_page_text(_url: str) -> bool:
    return True


def _login_tick_verdict(
    *,
    page_text: str,
    url: str,
    pre_submit_url: str,
    failure_text: str,
    success_selector: str,
    success_url: str,
    success_found: bool | None,
) -> _TickVerdict:
    """Decide one post-submit poll tick from what the page shows right now.

    Pure, and the single rule both backends poll with: the configured failure text
    ends the wait, a rate-limit page ends it too, every configured success signal
    holding ends it successfully, and anything else is still pending.

    Only a *found success element* vetoes the rate-limit marker: page_text is raw
    HTML, and an inlined i18n bundle or error catalogue on a real post-login page
    can carry the marker text. A URL glob carries no such weight, because a
    limiter answering the post-submit redirect serves its 429 body at the landing
    URL itself; letting the glob veto the marker there captured cookies off the
    limiter's page and cached a dead session.

    Returns:
        ``_TICK_SUCCESS``, ``_TICK_PENDING``, or the reason the tick failed:
        ``_TICK_FAILURE_TEXT`` or ``_TICK_RATE_LIMITED``.
    """
    signal_holds = bool(success_selector or success_url) and not _missing_login_signals(
        url=url,
        pre_submit_url=pre_submit_url,
        success_found=success_found,
        success_selector=success_selector,
        success_url=success_url,
    )
    if failure_text_on_page(page_text, failure_text):
        return _TICK_FAILURE_TEXT
    if success_found is not True and _rate_limit_marker_in(page_text):
        return _TICK_RATE_LIMITED
    return _TICK_SUCCESS if signal_holds else _TICK_PENDING


def _warn_login_tick_failure(*, verdict: _TickVerdict, site_name: str, failure_text: str) -> None:
    """Log the warning that names why this tick ended the wait.

    Every failure the wait returns carries one, so a login reported as failed is
    never left unexplained (tidy round, 2026-09-13).
    """
    if verdict == _TICK_RATE_LIMITED:
        _warn_rate_limited(site_name)
    elif verdict == _TICK_FAILURE_TEXT:
        _warn_failure_text(site_name, failure_text)


def _warn_login_signal_timeout(
    *,
    login_config: LoginConfig,
    site_name: str,
    url: str,
    pre_submit_url: str,
    success_found: bool | None,
    last_error: str,
    page_read: bool,
    url_live: bool = True,
) -> None:
    """Warn that the configured success signal never appeared before the deadline.

    The one place both backends report a timeout from, so the message cannot drift
    between them.

    Nothing can be missing here and the wait still time out: a tick that errored
    after the URL had moved leaves the window holding that URL beside an element
    probe from an earlier tick, so every configured signal reads as holding on a
    page no single tick ever saw whole. The deciding tick is the one that failed,
    and the warning says that and carries *last_error* rather than logging an empty
    ``missing``.

    *url_live* False says *url* is nodriver's ``Tab.url`` copy, not the page's
    answer: it is reported, as ``url_source="tab_url_copy"``, but it is not taken
    as the URL signal holding, as the poll does not take it either.
    """
    missing = _missing_login_signals(
        url=url if url_live else "",
        pre_submit_url=pre_submit_url,
        success_found=success_found,
        success_selector=login_config.success,
        success_url=login_config.success_url,
    )
    fields: dict[str, str] = {}
    if missing:
        missing_text = " and ".join(missing)
        hint = (
            "The page never showed the configured login success signal. Raise "
            "LoginConfig.timeout when the site redirects slowly, or correct the "
            "signal to match the page the login actually lands on."
        )
        if not page_read:
            # The browser answered with a URL but never handed back a document,
            # so the element was never probed: say so, or the warning blames a
            # signal nothing ever looked at.
            fields["error"] = last_error
            hint += (
                " No page could be read during the wait, so the success element "
                "was never looked for; the last read error is attached."
            )
    else:
        missing_text = "nothing: the deciding tick could not be read"
        fields["error"] = last_error
        hint = (
            "Every configured signal holds on what the wait last read, but the "
            "tick that would have decided it could not be read, so the login was "
            "never confirmed. Raise LoginConfig.timeout to allow more ticks, and "
            "run with --observe=full to capture what the browser was doing."
        )
    timeout = f"{login_config.timeout:g}s"
    if missing:
        reason = f"{missing_text} did not appear within {timeout}"
        if not page_read:
            reason += f", and no page could be read during the wait ({last_error})"
    else:
        reason = (
            f"the login was never confirmed within {timeout}: the tick that would have "
            f"decided it could not be read ({last_error})"
        )
    note_login_failure(reason)
    if login_config.success_url and not pre_submit_url:
        hint += (
            " The URL before submit could not be read, so a URL signal cannot "
            "be confirmed; use a `success` selector for this site."
        )
    LOG.warning(
        "login_signal_timeout",
        plugin=site_name,
        missing=missing_text,
        url=url,
        timeout=timeout,
        hint=hint,
        url_source=_url_source(url_live),
        **fields,
    )


def _url_source(url_live: bool) -> str:
    """Where a reported URL came from: ``page`` (the browser's answer) or
    ``tab_url_copy`` (nodriver's ``Tab.url``, which may be stale)."""
    return "page" if url_live else "tab_url_copy"


def _debug_unknown_baseline(
    *, login_config: LoginConfig, site_name: str, pre_submit_url: str, backend: str
) -> None:
    """Note in the debug trail that a configured ``success_url`` cannot be confirmed.

    The baseline is the URL read just before the submit, and nodriver leaves a
    tab's URL unreadable mid-navigation. Without it the URL signal never holds, so
    a login configured only that way waits out its whole timeout; an author reading
    the trail should find the reason at the start of the wait, not infer it.
    """
    if not login_config.success_url or pre_submit_url:
        return
    LOG.debug(
        "login_pre_submit_url_unknown",
        plugin=site_name,
        backend=backend,
        success_url=login_config.success_url,
        hint=(
            "The URL before submit could not be read, so a URL signal cannot be "
            "confirmed; use a `success` selector for this site."
        ),
    )


def _debug_rate_limit_marker(*, site_name: str, url: str, backend: str) -> None:
    """Note a rate-limit marker on a page that did not end the tick.

    A found success element vetoes the marker (see ``_login_tick_verdict``), so a
    page carrying both leaves the poll waiting for whatever signal is still missing
    and, often enough, timing out on it. The timeout warning names that signal and
    says nothing about the limiter, so the trail says it here instead. Logged once
    per wait, on the first tick that shows it (tidy round, 2026-09-13).
    """
    LOG.debug(
        "login_rate_limit_marker_seen",
        plugin=site_name,
        backend=backend,
        url=url,
        hint=(
            "The page carries a 'Too Many Requests' marker, and the configured "
            "success element is on it, so the wait went on. A login that times out "
            "from here may be rate limited rather than misconfigured."
        ),
    )


def _debug_ignored_timings(*, login_config: LoginConfig, site_name: str, backend: str) -> None:
    """Note that a login with no success signal waits for no signal and never settles.

    There is nothing to wait for after the last step on that path, so the wait is
    the grace window and ``settle`` goes unread; ``timeout`` caps each step's
    readiness wait there and, on nodriver, how long a page read still in flight when
    the window ends may take to answer, counted from the submit, while no read has
    answered. An author who raised ``timeout`` and saw the login give up at the same
    moment as before needs the trail to say why.
    """
    defaults = {f.name: f.default for f in dataclasses.fields(login_config)}
    set_by_plugin = {
        name: getattr(login_config, name)
        for name in ("timeout", "settle")
        if getattr(login_config, name) != defaults[name]
    }
    if not set_by_plugin:
        return
    LOG.debug(
        "login_no_signal_ignores_timing",
        plugin=site_name,
        backend=backend,
        grace=f"{_NO_SIGNAL_GRACE:g}s",
        hint=(
            "This login configures no success signal, so it watches for its failure "
            "text across the grace window; timeout caps each step's readiness wait "
            "and, on nodriver, how long a page read still in flight when the window "
            "ends may take to answer, counted from the submit, while no read has "
            "answered, and settle is unused. Set "
            "success or success_url to have the engine wait for a signal."
        ),
        **{name: f"{value:g}s" for name, value in set_by_plugin.items()},
    )


def _is_deadline_tick(remaining: float) -> bool:
    """Whether the tick that follows a sleep of *remaining* is the last one of the wait.

    Each sleep is clamped to what is left of the budget, so a tick entered with one
    poll interval or less to go lands at the deadline and nothing follows it. Both
    loops ask this once, before the sleep, and use the answer both to read the page
    on that tick (see ``_page_text_decides``) and to stop after it, so the tick that
    reads the page is exactly the tick the wait ends on.
    """
    return remaining <= _LOGIN_POLL_INTERVAL


def _poll_sleep_seconds(remaining: float) -> float:
    """One poll interval, or what is left of the budget when that is less.

    Sleeping a whole interval past the deadline would make a ``timeout`` smaller
    than the interval cost the interval instead.
    """
    return min(_LOGIN_POLL_INTERVAL, max(0.0, remaining))


def _hard_end(deadline: float) -> float:
    """The moment the nodriver post-submit wait is over, whatever the browser does:
    one poll interval past *deadline*.

    The deadline tick starts at the deadline and is there to read the page, so a
    timeout can name a rate-limit page; the interval is its time to do that. Every
    nodriver read of the poll, the grace window and the readiness wait is abandoned
    at this one absolute moment, never at a budget measured from when the read
    started, so a wait made of several slow reads still ends here.
    """
    return deadline + _LOGIN_POLL_INTERVAL


def tab_url(tab: Any) -> str:
    """nodriver's ``Tab.url``, or an empty string when it cannot be read. It is a copy
    of the target's info that may be stale (see :func:`page_url_nodriver`), so it is
    only that function's fallback."""
    try:
        url = tab.url
    except Exception as exc:  # broad by design: the URL is one input to the poll, not the login
        LOG.debug("login_url_read_failed", error=str(exc), backend="nodriver")
        return ""
    return url if isinstance(url, str) else ""


# The most a URL read outside the poll (the URL before the submit, the page the
# login ended on) waits for the page's answer before it settles for ``Tab.url``.
PAGE_URL_READ_WAIT_S = 5.0

# The page's own URL. The comment names the read for the tests' scripted tab.
_PAGE_URL_JS = "/* graftpunk:href */ location.href"


class PageUrl(NamedTuple):
    """A nodriver tab's URL and where it came from: ``live`` when the page answered
    ``location.href``, False when it is ``Tab.url``'s copy, which may be stale."""

    url: str
    live: bool


async def page_url_nodriver(tab: Any, *, within: float | None = PAGE_URL_READ_WAIT_S) -> PageUrl:
    """The URL of the page *tab* shows now, read from the page (``location.href``,
    one ``Runtime.evaluate``), or ``Tab.url`` when that read fails, answers anything
    but a non-empty string, or has not answered *within* seconds (it is then
    abandoned, never cancelled, :mod:`graftpunk.cdp_wait`). *within* None leaves the
    bound to a caller that already bounds the whole read (the poll's tick).

    nodriver 0.50.6's ``Tab.url`` is ``Tab.target.url``, a copy of the target's info
    that only ``Browser.update_targets`` and ``Connection.attach`` replace (nodriver
    calls them from ``Browser.get``, ``Tab.get``, ``Tab.sleep`` and ``Tab.select``'s
    retry); the ``Target.targetInfoChanged`` handler that would follow a navigation
    is registered only on an auto-attached connection, which nodriver's browser and
    tabs are not. So after a submit the copy keeps the URL from before it, for as
    long as the login flow reads it (#392). Every URL the nodriver login reads after
    a navigation comes from here.
    """
    try:
        read = tab.evaluate(_PAGE_URL_JS, return_by_value=True)
        answer = await (read if within is None else answer_within(read, within))
    except Exception as exc:  # broad by design: Tab.url is the fallback, see the docstring
        LOG.debug(
            "login_page_url_read_failed",
            error=str(exc),
            exc_type=type(exc).__name__,
            backend="nodriver",
        )
        return PageUrl(tab_url(tab), False)
    if isinstance(answer, str) and answer:
        return PageUrl(answer, True)
    LOG.debug(
        "login_page_url_read_failed",
        error="the page did not answer a URL",
        exc_type=type(answer).__name__,
        backend="nodriver",
    )
    return PageUrl(tab_url(tab), False)


async def note_login_url_nodriver(tab: Any) -> None:
    """:func:`note_login_url` for a nodriver tab, with the URL from
    :func:`page_url_nodriver`. Makes no request when no verdict is being collected."""
    verdict = _VERDICT.get()
    if verdict is not None:
        page = await page_url_nodriver(tab)
        verdict.url, verdict.url_live = page.url, page.live


def driver_url(driver: Any) -> str:
    """The selenium driver's current URL, or an empty string when it cannot be read."""
    try:
        url = driver.current_url
    except Exception as exc:  # broad by design: the URL is one input to the poll, not the login
        LOG.debug("login_url_read_failed", error=str(exc), backend="selenium")
        return ""
    return url if isinstance(url, str) else ""


def _warn_success_before_submit(*, login_config: LoginConfig, site_name: str, backend: str) -> None:
    """Warn that the ``success`` element is on the page before the login submits. With
    ``success_url`` set too, the URL must also move off the submit's page, so the
    element alone cannot pass the login early, and the hint says so instead; a found
    element still keeps a rate-limit page served at a new URL from being read as
    one (:func:`_login_tick_verdict`)."""
    selector = login_config.success
    if login_config.success_url:
        hint = (
            f"LoginConfig.success '{selector}' is already on the page before the login "
            "submits. success_url is set too, so the login still waits for the URL to "
            "change and the element alone cannot pass it early, but a found element can "
            "still hide a failure page shown at a new URL (a rate-limit page, say). "
            "Choose one that appears only after login."
        )
    else:
        hint = (
            f"LoginConfig.success '{selector}' is already on the page before the login "
            "submits, so the login may report success before it happens, even with "
            "wrong credentials. Choose an element that appears only after login."
        )
    LOG.warning(
        "login_success_present_before_submit",
        plugin=site_name,
        selector=selector,
        backend=backend,
        hint=hint,
    )


def _invalid_success_selector(selector: str) -> PluginError:
    """The error that ends a login whose ``success`` selector the browser rejects.

    Such a selector fails the same way on every tick, so waiting cannot help: the
    wait would spend its whole budget and then blame the page or the signal.
    """
    return PluginError(
        f"LoginConfig.success is not a valid CSS selector: '{selector}'. "
        "The browser rejected it, so no page can ever match it. Correct the "
        "selector in the plugin's login configuration."
    )


def _selector_rejected_js(selector: str) -> str:
    """A page expression that is true only when the browser rejects *selector* as
    malformed: ``querySelector`` throws a ``SyntaxError`` DOMException for a
    selector it cannot parse (DOM Standard, "scope-match a selectors string"),
    whatever document it runs against, so a page mid-navigation cannot make a
    valid selector look rejected. The comment names the check for the tests'
    scripted tab."""
    return (
        "/* graftpunk:selector-check */ (() => { try { document.querySelector("
        f"{json.dumps(selector)}); return false; }} catch (e) {{ return e instanceof "
        'DOMException && e.name === "SyntaxError"; } })()'
    )


async def _selector_rejected_nodriver(tab: Any, selector: str) -> bool:
    """Whether the tab's browser rejects *selector* as malformed.

    Asked only after ``Tab.query_selector`` raised: nodriver 0.48.1 re-raises the
    CDP ``ProtocolException`` for a malformed selector with the same generic
    message and code as a node that went invalid mid-navigation, so the exception
    alone cannot tell the two apart. An evaluate that fails or answers anything
    but ``true`` leaves the tick to be read as unreadable, as before.
    """
    try:
        answer = await tab.evaluate(_selector_rejected_js(selector), return_by_value=True)
    except Exception:  # broad by design: the check only adds a verdict, never removes one
        return False
    return answer is True


def _success_probe_js(selector: str) -> str:
    """A page expression answering whether *selector* matches in the top document:
    true, or false for no match and for a selector the page rejects. The comment
    names the probe for the tests' scripted tab."""
    return (
        "/* graftpunk:success-probe */ (() => { try { return document.querySelector("
        f"{json.dumps(selector)}) !== null; }} catch (e) {{ return false; }} }})()"
    )


async def success_shown_before_submit_nodriver(
    tab: Any,  # nodriver.Tab
    *,
    login_config: LoginConfig,
    site_name: str,
) -> bool:
    """Probe the plugin's ``success`` once just before a submit, and warn when it is
    already there: a ``success`` element on the login page passes the wait's first
    tick before the login happens, and nothing else would say so (#268).

    A warning only, never a failure, so a plugin that logs in today still does. The
    probe is a ``Runtime.evaluate``, not ``Tab.query_selector``: nodriver's
    query_selector sends ``DOM.disable`` when its query fails (read in nodriver
    0.48.1 and 0.50.6, ``Tab.query_selector``), which the probe must not do just
    before the click. A probe that cannot be answered (a selector the page rejects,
    a page mid-load, the evaluate's ExceptionDetails) reads as not found. True when
    it warned."""
    if not login_config.success:
        return False
    try:
        answer = await tab.evaluate(_success_probe_js(login_config.success), return_by_value=True)
    except Exception as exc:  # broad by design: the probe is advisory, the login goes on
        LOG.debug(
            "login_success_probe_failed", plugin=site_name, error=str(exc), backend="nodriver"
        )
        return False
    if answer is not True:
        return False
    _warn_success_before_submit(login_config=login_config, site_name=site_name, backend="nodriver")
    return True


def success_shown_before_submit_selenium(
    driver: Any,  # selenium WebDriver
    *,
    login_config: LoginConfig,
    site_name: str,
) -> bool:
    """The selenium twin of :func:`success_shown_before_submit_nodriver`. A selector
    the browser rejects is not raised here: the wait after the submit raises it as it
    always did."""
    if not login_config.success:
        return False
    from selenium.common.exceptions import NoSuchElementException

    try:
        driver.find_element("css selector", login_config.success)
    except NoSuchElementException:
        return False
    except Exception as exc:  # broad by design: the probe is advisory, the login goes on
        LOG.debug(
            "login_success_probe_failed", plugin=site_name, error=str(exc), backend="selenium"
        )
        return False
    _warn_success_before_submit(login_config=login_config, site_name=site_name, backend="selenium")
    return True


class _TickReading(NamedTuple):
    """One poll tick: what the page said, where it was, what was found.

    ``error`` is empty on a tick that was read. A tick that could not be read
    carries the error text instead, with no page text, so a caller can both keep
    waiting and say afterwards why it never saw a page.

    ``page_text`` is also empty on a tick that was read but did not need the
    document (see ``_page_text_decides``); that tick has no error, and the rules
    that read page text are exactly the ones that were not going to decide it.
    ``page_asked`` tells the two apart, so a caller can say whether a page text of
    ``""`` is a page it read or a page it never asked for.
    """

    page_text: str
    url: str
    success_found: bool | None
    error: str = ""
    page_asked: bool = False
    # The type names of the exceptions an unreadable tick's reads raised, in the
    # order raised; empty on a tick that was read.
    error_types: tuple[str, ...] = ()
    # Whether *url* is the browser's answer. False for a nodriver URL that is
    # ``Tab.url``'s copy (see ``page_url_nodriver``), which a browser that has gone
    # away still gives.
    url_live: bool = True


class _ReadWindow:
    """What a wait has read so far: the last tick it got an answer from, or why it got none.

    Both waits rule on the last reading they got, so a tick that fails after a good
    one must not replace that reading with nothing, and a window that got nothing at
    all has to be told apart from a window whose pages were all clean: the first has
    confirmed nothing about the login, and the empty page text it leaves behind would
    read as "the failure text is not on the page". The signal poll follows the same
    rule.

    ``page_read`` means a tick asked for the document and got it, which is what makes
    ``page_text`` worth ruling on. ``answered`` is the wider question the poll asks at
    its deadline: did the browser hand back anything at all? A tick that wanted only
    the URL (a ``success_url`` with no failure text to look for) raises no error when
    the browser is gone, because the URL read answers an unreachable tab with an empty
    string or, on nodriver, ``Tab.url``'s stale copy, so "no error" is not proof of
    life; a URL the browser answered (``url_live``), an element probe, or a document
    is (tidy round, 2026-09-13). Such a URL counts even on a tick that went on to fail, so
    a browser that answers where it is while its documents fail is reported as a
    missing signal and not as a dead browser.
    """

    def __init__(self) -> None:
        self.answered = False
        self.page_read = False
        self.page_text = ""
        # Set by the first tick that fails. A wait reports it only when no tick
        # answered, and every wait reads the document on its last tick, so by then
        # some tick has either answered or failed and set this.
        self.error = ""
        self.url = ""
        # Whether ``url`` is the browser's answer rather than ``Tab.url``'s copy.
        self.url_live = True
        self.success_found: bool | None = None
        # How many ticks could not be read, and the distinct exception type names
        # their reads raised, first seen first: what the unreadable-page warning
        # tells a caller who sees warnings only.
        self.failed_ticks = 0
        self.error_types: list[str] = []

    def record(self, reading: _TickReading) -> None:
        """Fold one tick's reading into the window."""
        self.url = reading.url
        self.url_live = reading.url_live
        if reading.url and reading.url_live:
            # A URL is the browser answering, whatever the rest of the tick did. A
            # tick that read one and then failed its document has told the wait the
            # browser is there, which is the question `answered` asks, so the wait
            # reports the signal it never saw rather than blaming the browser.
            self.answered = True
        if reading.error:
            self.error = reading.error
            self.failed_ticks += 1
            for name in reading.error_types:
                if name not in self.error_types:
                    self.error_types.append(name)
            return
        if reading.page_asked:
            self.page_read = True
            self.page_text = reading.page_text
        self.success_found = reading.success_found
        if (
            (reading.url and reading.url_live)
            or reading.page_asked
            or reading.success_found is not None
        ):
            self.answered = True


class _TickDecision(NamedTuple):
    """What one tick's reading means to the loop that took it.

    ``verdict`` ends the wait unless it is ``_TICK_PENDING``. ``note_marker`` asks
    for the one debug event a pending tick can owe (see ``_debug_rate_limit_marker``),
    and is False once the loop has already logged it.
    """

    verdict: _TickVerdict
    note_marker: bool


def _decide_login_tick(
    *,
    reading: _TickReading,
    window: _ReadWindow,
    login_config: LoginConfig,
    failure_text: str,
    pre_submit_url: str,
    marker_noted: bool,
) -> _TickDecision:
    """Fold one tick into *window* and rule on it: the step both poll loops share.

    The backends differ in how they sleep and how they read a tick, and in nothing
    else. Everything between the read and the loop's own returns lives here, so a
    rule cannot land on one backend and not the other. The only
    effect is the reading folded into *window*; the verdict is decided from the
    reading alone.

    A tick that could not be read decides nothing and is pending: the poll is the
    retry for the mid-navigation window this wait exists for. Nor does a URL the
    browser did not answer (``url_live`` False: ``Tab.url``'s copy, which may name a
    page from before the submit): the verdict gets an empty URL, so the URL signal
    cannot hold on it, while the window keeps it for the warnings.
    """
    window.record(reading)
    if reading.error:
        return _TickDecision(_TICK_PENDING, False)
    verdict = _login_tick_verdict(
        page_text=reading.page_text,
        url=reading.url if reading.url_live else "",
        pre_submit_url=pre_submit_url,
        failure_text=failure_text,
        success_selector=login_config.success,
        success_url=login_config.success_url,
        success_found=reading.success_found,
    )
    note_marker = (
        verdict == _TICK_PENDING and not marker_noted and _rate_limit_marker_in(reading.page_text)
    )
    return _TickDecision(verdict, note_marker)


async def _read_login_tick_nodriver(
    tab: Any,  # nodriver.Tab
    *,
    success_selector: str,
    want_page_text: Callable[[str], bool],
    site_name: str,
) -> _TickReading:
    """One tick's reading of the tab, or a reading carrying the error instead.

    The tick reads the page's URL, the success element's presence and, when the
    page text decides this tick at any URL (*want_page_text* of no URL: failure text
    to look for, or the deadline tick), the document, all in one
    ``Runtime.evaluate`` (:func:`_read_page_by_evaluate`), so a browser slow to
    answer costs the tick one round trip, not one per read (#395). Otherwise the
    URL the page answered is asked whether the document decides the tick, and only
    a URL that does (a ``success_url`` that has started to hold) costs a second
    evaluate for it, so the document is not serialized on every tick of a login
    that never reads it.

    A failed read is the window this poll exists for: the tick is unreadable, not
    failed, so the caller treats it as pending and keeps waiting. A closed browser
    reaches here as something other than a ProtocolException (a websockets error, a
    connection error), and catching only the protocol error let that one out of
    ``login()`` while the selenium twin failed cleanly, so every read failure is
    treated the same way and named by ``exc_type`` in the trail.

    A ``success`` selector the browser rejects as malformed is the exception, as it
    is on selenium: it ends the login there and then with a ``PluginError`` naming
    it.

    When an evaluate fails or answers anything but its record, the tick reads the
    page through nodriver's own calls instead (:func:`_read_login_tick_by_node_ids`),
    and only a tick both ways fail is unreadable.
    """
    eager = want_page_text("")
    try:
        page = await _read_page_by_evaluate(tab, success_selector=success_selector, with_html=eager)
        asked = eager or want_page_text(page.href)
        if asked and not eager:
            # The record of one read: the URL that wanted the document comes again
            # with it, and decides with it.
            page = await _read_page_by_evaluate(
                tab, success_selector=success_selector, with_html=True
            )
            asked = want_page_text(page.href)
    except PluginError:
        raise
    except Exception as exc:  # broad by design: an unreadable tick is pending, see above
        evaluate_error = exc
    else:
        return _TickReading(page.html if asked else "", page.href, page.found, page_asked=asked)
    return await _read_login_tick_by_node_ids(
        tab,
        success_selector=success_selector,
        want_page_text=want_page_text,
        site_name=site_name,
        evaluate_error=evaluate_error,
    )


async def _read_login_tick_by_node_ids(
    tab: Any,  # nodriver.Tab
    *,
    success_selector: str,
    want_page_text: Callable[[str], bool],
    site_name: str,
    evaluate_error: Exception,
) -> _TickReading:
    """The tick's reading through nodriver's own calls, for a tab whose one-evaluate
    read failed with *evaluate_error*: the URL (:func:`page_url_nodriver`), then the
    document and the success element when they can decide the tick.

    nodriver's two document reads carry a node id from one CDP call to the next
    (``get_content`` is ``DOM.getDocument`` then ``DOM.getOuterHTML`` by backend
    node id, ``query_selector`` is ``DOM.getDocument`` then ``DOM.querySelector`` by
    node id, nodriver 0.50.6). In #392 ``get_content`` failed with "No node found
    for given backend id" on every tick; why is unverified. So this path is the
    second choice, kept for a page that answers its DOM but not the evaluate's
    record. When the element query raises, the page is asked whether it rejects the
    selector (``_selector_rejected_nodriver``), and a rejected selector ends the
    login with a ``PluginError``.
    """
    page_url = await page_url_nodriver(tab, within=None)
    url = page_url.url
    # Only the page's own URL may decide anything, this choice included.
    asked = want_page_text(url if page_url.live else "")
    try:
        page_text = await tab.get_content() if asked else ""
        success_found: bool | None = None
        if success_selector:
            # query_selector returns immediately, found or not: the poll is the
            # retry, and a probe that slept inside nodriver would stretch the cadence.
            try:
                element = await tab.query_selector(success_selector)
            except Exception as exc:  # broad by design: classified below, else re-raised
                if await _selector_rejected_nodriver(tab, success_selector):
                    raise _invalid_success_selector(success_selector) from exc
                raise
            success_found = element is not None
    except PluginError:
        raise
    except Exception as exc:  # broad by design: an unreadable tick is pending
        error_types = tuple(dict.fromkeys((type(evaluate_error).__name__, type(exc).__name__)))
        LOG.debug(
            "login_tick_read_failed",
            plugin=site_name,
            error=str(exc),
            exc_type=type(exc).__name__,
            evaluate_error=str(evaluate_error),
            evaluate_exc_type=type(evaluate_error).__name__,
            backend="nodriver",
        )
        return _TickReading(
            "",
            url,
            None,
            error=str(exc),
            page_asked=asked,
            error_types=error_types,
            url_live=page_url.live,
        )
    LOG.debug(
        "login_tick_read_by_node_ids",
        plugin=site_name,
        error=str(evaluate_error),
        exc_type=type(evaluate_error).__name__,
        backend="nodriver",
    )
    return _TickReading(page_text, url, success_found, page_asked=asked, url_live=page_url.live)


class PageReadAnswerError(Exception):
    """The page answered :func:`_page_read_js` with something other than its JSON
    record (an ``ExceptionDetails``, nodriver's RemoteObject, a malformed string)."""


class _PageRead(NamedTuple):
    """What one ``Runtime.evaluate`` of the current document answered."""

    html: str
    href: str
    found: bool | None


def _page_read_js(success_selector: str, *, with_html: bool = True) -> str:
    """A page expression reading the current top document without node ids: a JSON
    string of ``html`` (the serialized document, or empty without *with_html*),
    ``href`` (its ``location.href``),
    ``found`` (whether *success_selector* matches, or null with no selector) and
    ``rejected`` (whether the browser rejects the selector as malformed, the check
    :func:`_selector_rejected_js` makes).

    A JSON string because nodriver's ``Tab.evaluate`` hands back a falsy value as
    the RemoteObject instead of the value (read in nodriver 0.50.6), and a string
    that is a JSON record is never falsy. The selector reaches the page as a JSON
    string literal. The comment names the read for the tests' scripted tab.
    """
    return (
        "/* graftpunk:page-read */ (() => { let found = null; let rejected = false; "
        f"const selector = {json.dumps(success_selector)}; "
        "if (selector) { try { found = document.querySelector(selector) !== null; } "
        'catch (e) { if (e instanceof DOMException && e.name === "SyntaxError") '
        "{ rejected = true; } else { throw e; } } } "
        f"const html = {json.dumps(with_html)} && document.documentElement "
        "? document.documentElement.outerHTML : ''; "
        "return JSON.stringify({html: html, href: location.href, found: found, "
        "rejected: rejected}); })()"
    )


async def _read_page_by_evaluate(
    tab: Any,  # nodriver.Tab
    *,
    success_selector: str,
    with_html: bool = True,
) -> _PageRead:
    """The page text (empty without *with_html*), the page's URL and the success
    element's presence, read from the current document in one ``Runtime.evaluate``,
    which carries no node id.

    Raises ``PluginError`` for a selector the browser rejects, as the node-id read
    does, and :class:`PageReadAnswerError` for an answer that is not the record.
    The caller bounds the read (``_read_login_tick_nodriver_by``).
    """
    answer = await tab.evaluate(
        _page_read_js(success_selector, with_html=with_html), return_by_value=True
    )
    if not isinstance(answer, str):
        raise PageReadAnswerError(f"the page read answered {type(answer).__name__}")
    try:
        record = json.loads(answer)
    except ValueError:
        raise PageReadAnswerError("the page read answered a string that is not JSON") from None
    if not isinstance(record, dict):
        raise PageReadAnswerError(f"the page read answered JSON {type(record).__name__}")
    html = record.get("html")
    href = record.get("href")
    found = record.get("found")
    rejected = record.get("rejected")
    if rejected is True and success_selector:
        raise _invalid_success_selector(success_selector)
    if (
        not isinstance(rejected, bool)
        or not isinstance(html, str)
        or not isinstance(href, str)
        or not href
        or (bool(success_selector) and not isinstance(found, bool))
    ):
        raise PageReadAnswerError("the page read answered a record of the wrong shape")
    return _PageRead(html, href, found if success_selector else None)


# Why a read abandoned at the wait's end (``_hard_end``) left its tick unreadable.
_ABANDONED_AT_HARD_END = (
    "the browser did not answer before the login wait's end, one poll "
    "interval past its timeout, so the read was abandoned"
)
# The same for the no-success-signal wait, which has no poll timeout: its reads
# end half a second past its grace window, or, while no read has answered, at
# LoginConfig.timeout (see ``_watch_for_failure_nodriver``).
_ABANDONED_AT_GRACE_END = (
    "the browser did not answer before the login wait's end, half a second past "
    "its three second window, so the read was abandoned"
)
_ABANDONED_AT_TIMEOUT = (
    "the browser did not answer before the login wait's end, the login's timeout "
    "counted from the submit, so the read was abandoned"
)


async def _read_login_tick_nodriver_by(
    tab: Any,  # nodriver.Tab
    *,
    end: float,
    success_selector: str,
    want_page_text: Callable[[str], bool],
    site_name: str,
    abandoned_error: str = _ABANDONED_AT_HARD_END,
) -> _TickReading:
    """:func:`_read_login_tick_nodriver`, abandoned without being cancelled at
    *end* (see ``_hard_end`` and :func:`graftpunk.cdp_wait.answer_by`). A read that
    is abandoned is an unreadable tick carrying *abandoned_error*, whose URL is
    ``Tab.url``'s, which may be stale (:func:`page_url_nodriver`)."""
    try:
        return await answer_by(
            _read_login_tick_nodriver(
                tab,
                success_selector=success_selector,
                want_page_text=want_page_text,
                site_name=site_name,
            ),
            end=end,
        )
    except TimeoutError:
        error = abandoned_error
        LOG.debug(
            "login_tick_read_failed",
            plugin=site_name,
            error=error,
            exc_type="TimeoutError",
            backend="nodriver",
        )
        url = tab_url(tab)
        return _TickReading(
            "",
            url,
            None,
            error=error,
            page_asked=want_page_text(""),
            error_types=("TimeoutError",),
            url_live=False,
        )


def _read_login_tick_selenium(
    driver: Any,  # selenium WebDriver
    *,
    url: str,
    success_selector: str,
    want_page_text: bool,
    site_name: str,
) -> _TickReading:
    """The selenium twin of :func:`_read_login_tick_nodriver`.

    A missing element is NoSuchElementException and reads as "not yet"; any other
    failure is a read taken while the browser was navigating or after it went away,
    so the tick is unreadable rather than failed. That includes errors that are not
    a WebDriverException: with chromedriver gone, selenium 4.40.0 raises urllib3's
    MaxRetryError from ``page_source``, which used to escape ``login()``.

    A selector the browser rejects as malformed is the exception to that: it is an
    InvalidSelectorException on every tick, so the wait would spend its whole budget
    and end by blaming the browser for a page it read perfectly well. The selector
    cannot become valid, so it ends the login there and then.
    """
    from selenium.common.exceptions import InvalidSelectorException, NoSuchElementException

    try:
        page_text = driver.page_source if want_page_text else ""
        success_found: bool | None = None
        if success_selector:
            try:
                driver.find_element("css selector", success_selector)
                success_found = True
            except NoSuchElementException:
                success_found = False
    except InvalidSelectorException as exc:
        raise _invalid_success_selector(success_selector) from exc
    except Exception as exc:  # broad by design: an unreadable tick is pending, see above
        LOG.debug(
            "login_tick_read_failed",
            plugin=site_name,
            error=str(exc),
            exc_type=type(exc).__name__,
            backend="selenium",
        )
        return _TickReading(
            "",
            url,
            None,
            error=str(exc),
            page_asked=want_page_text,
            error_types=(type(exc).__name__,),
        )
    return _TickReading(page_text, url, success_found, page_asked=want_page_text)


def _warn_login_page_unreadable(
    *,
    site_name: str,
    error: str,
    url: str,
    failed_ticks: int | None = None,
    error_types: Sequence[str] = (),
    url_live: bool = True,
) -> None:
    """Warn that no tick of the wait ever got an answer out of the browser.

    A login whose page could not be read even once has not been confirmed by
    anything, and the empty page text it leaves behind reads as "no failure text
    on the page", which is not a success (tidy round, 2026-09-13). Both the signal
    poll and the grace window end this way, so the reason is the same one either
    of them reports.

    A downstream contract pins this function's name, the event name, the first four
    fields and the hint. *failed_ticks* and *error_types* (the distinct exception
    type names the reads raised) are added after them, and only when
    *failed_ticks* is given, so a call with the original arguments logs exactly
    what it always did; so is ``url_source`` (see :func:`_url_source`), from
    *url_live*. They carry counts and type names, never exception text or
    page content.
    """
    note_login_failure(f"the page could not be read after the submit ({error})")
    fields: dict[str, Any] = {}
    if failed_ticks is not None:
        fields["failed_ticks"] = failed_ticks
        fields["error_types"] = ", ".join(error_types)
        fields["url_source"] = _url_source(url_live)
    LOG.warning(
        "login_page_unreadable",
        plugin=site_name,
        error=error,
        url=url,
        hint=(
            "The page could not be read at any point after the submit, so the "
            "login cannot be confirmed. The browser may have closed or navigated "
            "away; run with --observe=full to capture what happened."
        ),
        **fields,
    )


async def _wait_for_login_signal_nodriver(
    *,
    tab: Any,  # nodriver.Tab
    login_config: LoginConfig,
    failure_text: str,
    site_name: str,
    deadline: float,
    pre_submit_url: str,
) -> bool:
    """Poll the tab until the login signal, the failure signal, or *deadline*.

    Sites that finish their login through an identity-provider redirect mint their
    cookies tens of seconds after the submit, so the engine waits for the signal it
    is configured to look for rather than for a fixed delay.

    The first tick comes one interval in, not immediately: a success element that
    was already on the login page would otherwise be read on a page the submit has
    not yet replaced. *pre_submit_url* is the URL read just before the last submit,
    and a URL signal counts only once the page has moved off it.

    A poll the browser never answered, whether because every tick raised or because
    a URL-only tick got nothing back, is reported as an unreadable page rather than
    as a missing signal: the signal was never looked at, so naming it would send an
    author after the wrong thing.

    Returns:
        True when every configured success signal holds, False on a failure signal,
        on a window nothing answered, or when the deadline passes (all are logged).
    """
    loop = asyncio.get_running_loop()
    success_selector = login_config.success
    success_url = login_config.success_url
    last = _ReadWindow()
    marker_noted = False
    end = _hard_end(deadline)
    while True:
        remaining = deadline - loop.time()
        last_tick = _is_deadline_tick(remaining)
        await asyncio.sleep(_poll_sleep_seconds(remaining))
        # A tick that wakes at or past the deadline (a late wake-up on a busy loop,
        # or a slow read on the tick before) is the deadline tick: it reads the page,
        # and nothing follows it.
        last_tick = last_tick or deadline - loop.time() <= 0
        reading = await _read_login_tick_nodriver_by(
            tab,
            end=end,
            success_selector=success_selector,
            want_page_text=functools.partial(
                _page_text_decides_for_url,
                failure_text=failure_text,
                pre_submit_url=pre_submit_url,
                success_url=success_url,
                last_tick=last_tick,
            ),
            site_name=site_name,
        )
        decision = _decide_login_tick(
            reading=reading,
            window=last,
            login_config=login_config,
            failure_text=failure_text,
            pre_submit_url=pre_submit_url,
            marker_noted=marker_noted,
        )
        if decision.verdict == _TICK_SUCCESS:
            return True
        if decision.verdict in _TICK_FAILURES:
            _warn_login_tick_failure(
                verdict=decision.verdict, site_name=site_name, failure_text=failure_text
            )
            return False
        if decision.note_marker:
            _debug_rate_limit_marker(site_name=site_name, url=reading.url, backend="nodriver")
            marker_noted = True
        # A read abandoned at the end was the last one the wait had time for; one
        # started now could not answer and would only add a second command in
        # flight on the tab.
        if last_tick or loop.time() >= end:
            break

    if not last.answered:
        _warn_login_page_unreadable(
            site_name=site_name,
            error=last.error,
            url=last.url,
            failed_ticks=last.failed_ticks,
            error_types=last.error_types,
            url_live=last.url_live,
        )
        return False
    _warn_login_signal_timeout(
        login_config=login_config,
        site_name=site_name,
        url=last.url,
        pre_submit_url=pre_submit_url,
        success_found=last.success_found,
        last_error=last.error,
        page_read=last.page_read,
        url_live=last.url_live,
    )
    return False


def _wait_for_login_signal_selenium(
    *,
    driver: Any,  # selenium WebDriver
    login_config: LoginConfig,
    failure_text: str,
    site_name: str,
    deadline: float,
    pre_submit_url: str,
) -> bool:
    """The selenium twin of :func:`_wait_for_login_signal_nodriver`.

    One difference: a read here is a blocking WebDriver call, which cannot be cut
    off at the deadline the way the nodriver twin abandons its reads
    (``_hard_end``). Abandoning one would leave it in flight ahead of the
    engine's next command to the same driver, so a slow read still runs to
    completion, and a wait whose reads are slow ends that much past ``timeout``.
    """
    success_selector = login_config.success
    success_url = login_config.success_url
    last = _ReadWindow()
    marker_noted = False
    while True:
        remaining = deadline - time.monotonic()
        last_tick = _is_deadline_tick(remaining)
        time.sleep(_poll_sleep_seconds(remaining))
        url = driver_url(driver)
        reading = _read_login_tick_selenium(
            driver,
            url=url,
            success_selector=success_selector,
            want_page_text=_page_text_decides(
                failure_text=failure_text,
                url=url,
                pre_submit_url=pre_submit_url,
                success_url=success_url,
                last_tick=last_tick,
            ),
            site_name=site_name,
        )
        decision = _decide_login_tick(
            reading=reading,
            window=last,
            login_config=login_config,
            failure_text=failure_text,
            pre_submit_url=pre_submit_url,
            marker_noted=marker_noted,
        )
        if decision.verdict == _TICK_SUCCESS:
            return True
        if decision.verdict in _TICK_FAILURES:
            _warn_login_tick_failure(
                verdict=decision.verdict, site_name=site_name, failure_text=failure_text
            )
            return False
        if decision.note_marker:
            _debug_rate_limit_marker(site_name=site_name, url=reading.url, backend="selenium")
            marker_noted = True
        if last_tick:
            break

    if not last.answered:
        _warn_login_page_unreadable(
            site_name=site_name,
            error=last.error,
            url=last.url,
            failed_ticks=last.failed_ticks,
            error_types=last.error_types,
            url_live=last.url_live,
        )
        return False
    _warn_login_signal_timeout(
        login_config=login_config,
        site_name=site_name,
        url=last.url,
        pre_submit_url=pre_submit_url,
        success_found=last.success_found,
        last_error=last.error,
        page_read=last.page_read,
        url_live=last.url_live,
    )
    return False


async def _watch_for_failure_nodriver(
    *,
    tab: Any,  # nodriver.Tab
    failure_text: str,
    site_name: str,
    deadline: float,
    answer_end: float | None = None,
) -> bool:
    """Watch a login with no success signal for its failure signal, then rule on it.

    There is nothing to wait *for* here, so the engine spends the window it always
    spent (the retired fixed post-submit delay) watching for the one signal such a
    plugin does have: the ``failure`` text, and the rate-limit page. It ends early
    the moment either shows, and the verdict and its warnings are the single check
    this path has always taken.

    No read starts after *deadline*. While no read has answered the page, a read is
    waited for until *answer_end* (the submit plus ``LoginConfig.timeout``; with
    None, or anything sooner, ``_hard_end(deadline)``), so a browser that is alive
    but slow to answer is judged on the page it shows, as it was before 1.42.6
    (#395). Once a read has answered, the wait has a page to rule on, and a later
    read is bounded at ``_hard_end(deadline)`` as before. A read is abandoned at its
    bound, never cancelled.

    A window in which no tick could be read at all ends in failure: the page said
    nothing, and an empty page text passed to the verdict would read as "the
    failure text is not on the page", which is not a confirmation of anything.

    Returns:
        True when the login stands, False when the page said otherwise or was
        never readable.
    """
    loop = asyncio.get_running_loop()
    last = _ReadWindow()
    grace_end = _hard_end(deadline)
    unanswered_end, unanswered_error = grace_end, _ABANDONED_AT_GRACE_END
    if answer_end is not None and answer_end > grace_end:
        unanswered_end, unanswered_error = answer_end, _ABANDONED_AT_TIMEOUT
    while True:
        await asyncio.sleep(_poll_sleep_seconds(deadline - loop.time()))
        answered = last.page_read
        reading = await _read_login_tick_nodriver_by(
            tab,
            end=grace_end if answered else unanswered_end,
            success_selector="",
            # The page text is this window's only signal, so it is read every tick.
            want_page_text=_always_page_text,
            site_name=site_name,
            abandoned_error=_ABANDONED_AT_GRACE_END if answered else unanswered_error,
        )
        last.record(reading)
        if not reading.error and _failure_showing(
            page_text=reading.page_text, failure_text=failure_text
        ):
            break
        if loop.time() >= deadline:
            break
    if not last.page_read:
        _warn_login_page_unreadable(
            site_name=site_name,
            error=last.error,
            url=last.url,
            failed_ticks=last.failed_ticks,
            error_types=last.error_types,
            url_live=last.url_live,
        )
        return False
    return _check_login_result(
        page_text=last.page_text, failure_text=failure_text, site_name=site_name
    )


def _watch_for_failure_selenium(
    *,
    driver: Any,  # selenium WebDriver
    failure_text: str,
    site_name: str,
    deadline: float,
) -> bool:
    """The selenium twin of :func:`_watch_for_failure_nodriver`."""
    last = _ReadWindow()
    while True:
        time.sleep(_poll_sleep_seconds(deadline - time.monotonic()))
        reading = _read_login_tick_selenium(
            driver,
            url=driver_url(driver),
            success_selector="",
            # The page text is this window's only signal, so it is read every tick.
            want_page_text=True,
            site_name=site_name,
        )
        last.record(reading)
        if not reading.error and _failure_showing(
            page_text=reading.page_text, failure_text=failure_text
        ):
            break
        if time.monotonic() >= deadline:
            break
    if not last.page_read:
        _warn_login_page_unreadable(
            site_name=site_name,
            error=last.error,
            url=last.url,
            failed_ticks=last.failed_ticks,
            error_types=last.error_types,
            url_live=last.url_live,
        )
        return False
    return _check_login_result(
        page_text=last.page_text, failure_text=failure_text, site_name=site_name
    )


def _failure_showing(*, page_text: str, failure_text: str) -> bool:
    """Whether this reading of the page already says the login failed.

    The same rule ``_login_tick_verdict`` applies, asked of a page with no success
    signal to weigh it against.
    """
    return (
        _login_tick_verdict(
            page_text=page_text,
            url="",
            pre_submit_url="",
            failure_text=failure_text,
            success_selector="",
            success_url="",
            success_found=None,
        )
        in _TICK_FAILURES
    )


async def _await_document_ready_nodriver(tab: Any, *, deadline: float, site_name: str) -> None:
    """Wait until the tab reports ``document.readyState == "complete"``, or *deadline*.

    Best-effort: the success signal can appear on a document still fetching the
    response that carries the session cookie, and cookies captured a moment later
    are the point of the wait. A readyState that cannot be read (a protocol error
    mid-redirect, a backend that does not evaluate, a read still unanswered at the
    wait's end) is not a login failure, so it ends the wait rather than the login.

    A signal found at or past the deadline gets no readiness wait at all, and a read
    started before it is abandoned at the same end the poll keeps (``_hard_end``).
    """
    loop = asyncio.get_running_loop()
    if loop.time() >= deadline:
        return
    end = _hard_end(deadline)
    while True:
        try:
            state = await answer_by(tab.evaluate("document.readyState"), end=end)
        except Exception as exc:  # broad by design: readiness is best-effort, see the docstring
            LOG.debug(
                "login_document_ready_unavailable",
                plugin=site_name,
                error=str(exc),
                exc_type=type(exc).__name__,
                backend="nodriver",
            )
            return
        if not isinstance(state, str):
            LOG.debug(
                "login_document_ready_unreadable",
                plugin=site_name,
                state_type=type(state).__name__,
                backend="nodriver",
            )
            return
        if state == "complete":
            return
        if loop.time() >= deadline:
            LOG.debug(
                "login_document_ready_timeout",
                plugin=site_name,
                state=state,
                backend="nodriver",
            )
            return
        await asyncio.sleep(_poll_sleep_seconds(deadline - loop.time()))


def _await_document_ready_selenium(driver: Any, *, deadline: float, site_name: str) -> None:
    """The selenium twin of :func:`_await_document_ready_nodriver`."""
    while True:
        try:
            state = driver.execute_script("return document.readyState")
        except Exception as exc:  # broad by design: best-effort, see the nodriver twin
            LOG.debug(
                "login_document_ready_unavailable",
                plugin=site_name,
                error=str(exc),
                exc_type=type(exc).__name__,
                backend="selenium",
            )
            return
        if not isinstance(state, str):
            LOG.debug(
                "login_document_ready_unreadable",
                plugin=site_name,
                state_type=type(state).__name__,
                backend="selenium",
            )
            return
        if state == "complete":
            return
        if time.monotonic() >= deadline:
            LOG.debug(
                "login_document_ready_timeout",
                plugin=site_name,
                state=state,
                backend="selenium",
            )
            return
        time.sleep(_poll_sleep_seconds(deadline - time.monotonic()))


async def wait_for_login_outcome_nodriver(
    *,
    tab: Any,  # nodriver.Tab
    login_config: LoginConfig,
    failure_text: str,
    site_name: str,
    pre_submit_url: str,
) -> bool:
    """The whole post-submit wait for the nodriver backend.

    With a success signal configured: poll for it until ``login_config.timeout``,
    then wait for the document to finish loading and pause for
    ``login_config.settle`` before the caller captures cookies. With none: watch
    for the failure signal across the grace window and rule on what the page says.

    Returns:
        True when the login stands, False when it does not (the reason is logged).
    """
    if not _success_signal_configured(login_config):
        _debug_ignored_timings(login_config=login_config, site_name=site_name, backend="nodriver")
        submitted = asyncio.get_running_loop().time()
        return await _watch_for_failure_nodriver(
            tab=tab,
            failure_text=failure_text,
            site_name=site_name,
            deadline=submitted + _NO_SIGNAL_GRACE,
            answer_end=submitted + login_config.timeout,
        )
    _debug_unknown_baseline(
        login_config=login_config,
        site_name=site_name,
        pre_submit_url=pre_submit_url,
        backend="nodriver",
    )
    deadline = asyncio.get_running_loop().time() + login_config.timeout
    if not await _wait_for_login_signal_nodriver(
        tab=tab,
        login_config=login_config,
        failure_text=failure_text,
        site_name=site_name,
        deadline=deadline,
        pre_submit_url=pre_submit_url,
    ):
        return False
    await _await_document_ready_nodriver(tab, deadline=deadline, site_name=site_name)
    await asyncio.sleep(login_config.settle)
    return True


def wait_for_login_outcome_selenium(
    *,
    driver: Any,  # selenium WebDriver
    login_config: LoginConfig,
    failure_text: str,
    site_name: str,
    pre_submit_url: str,
) -> bool:
    """The selenium twin of :func:`wait_for_login_outcome_nodriver`."""
    if not _success_signal_configured(login_config):
        _debug_ignored_timings(login_config=login_config, site_name=site_name, backend="selenium")
        return _watch_for_failure_selenium(
            driver=driver,
            failure_text=failure_text,
            site_name=site_name,
            deadline=time.monotonic() + _NO_SIGNAL_GRACE,
        )
    _debug_unknown_baseline(
        login_config=login_config,
        site_name=site_name,
        pre_submit_url=pre_submit_url,
        backend="selenium",
    )
    deadline = time.monotonic() + login_config.timeout
    if not _wait_for_login_signal_selenium(
        driver=driver,
        login_config=login_config,
        failure_text=failure_text,
        site_name=site_name,
        deadline=deadline,
        pre_submit_url=pre_submit_url,
    ):
        return False
    _await_document_ready_selenium(driver, deadline=deadline, site_name=site_name)
    time.sleep(login_config.settle)
    return True
