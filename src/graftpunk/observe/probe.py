"""Sending a logged-out probe plan: the only code of ``gp observe probe`` that
touches the network.

:func:`send` replays a :class:`~graftpunk.har.probe_select.ProbePlan` one request
at a time with a session that carries no cookie, credential, or environment
default, follows redirects by hand only while they stay in the plan's scope,
and stops sending once the site says it is rate limiting. :func:`finish` turns
the plan and its outcomes into the run's entries and file-level facts
(logged-out probe spec, 2026-11-27).
"""

from __future__ import annotations

import codecs
import http.cookiejar
import os
import time
from collections.abc import Callable, Sequence
from email.message import Message
from typing import Final
from urllib.parse import urljoin, urlsplit

import requests

from graftpunk.har.logged_out import (
    LoggedOutEntry,
    NotProbed,
    ProbeOutcome,
    ProbeResponse,
    RunFacts,
    entries_from,
    run_facts,
)
from graftpunk.har.naming import normalize_media_type
from graftpunk.har.paths import normal_host
from graftpunk.har.probe_select import ProbeItem, ProbePlan

__all__ = [
    "ACCEPT_ENCODING",
    "MAX_BODY_BYTES",
    "MAX_REDIRECTS",
    "TIMEOUT_SECONDS",
    "ProbeOutcome",
    "default_session",
    "finish",
    "send",
]

ACCEPT_ENCODING: Final = "gzip, deflate, br"
MAX_REDIRECTS: Final = 5
TIMEOUT_SECONDS: Final = 10
MAX_BODY_BYTES: Final = 256 * 1024

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_HTTP_SCHEMES = frozenset({"http", "https"})
_CHUNK_BYTES = 16 * 1024


def default_session() -> requests.Session:
    """A ``requests.Session`` that trusts no environment setting, sends no
    default header, and keeps no cookie. :func:`send` applies the same to a
    session from its factory."""
    return _harden(requests.Session())


def _harden(session: requests.Session) -> requests.Session:
    # trust_env off: no netrc credentials and no environment proxies merged
    # behind the probe's back; proxies are handed over per request instead.
    session.trust_env = False
    session.headers.clear()
    session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    return session


def _verify() -> str | bool:
    return os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True


def _charset(content_type: str) -> str:
    message = Message()
    message["Content-Type"] = content_type
    charset = message.get_content_charset()
    if charset:
        try:
            codecs.lookup(charset)
        except LookupError:
            return "utf-8"
        return charset
    return "utf-8"


def _read_capped(response: requests.Response) -> bytes:
    body = bytearray()
    for chunk in response.iter_content(_CHUNK_BYTES):
        body += chunk
        if len(body) >= MAX_BODY_BYTES:
            break
    return bytes(body[:MAX_BODY_BYTES])


def _offsite(target: str, plan: ProbePlan) -> str:
    """The host (or, with none, the scheme) of *target* when the chain may not
    go there, else an empty string."""
    parts = urlsplit(target)
    host = normal_host(parts.scheme, parts.netloc)
    if parts.scheme.lower() in _HTTP_SCHEMES and host and plan.in_scope(host):
        return ""
    return host or parts.scheme or target


def _fetch(session: requests.Session, plan: ProbePlan, item: ProbeItem) -> ProbeOutcome:
    """One item: the request and its in-scope redirects, the capped body, and
    the header names and proxy use of every hop."""
    url = item.url
    method = item.recording.method
    headers = {**dict(item.headers), "Accept-Encoding": ACCEPT_ENCODING}
    body = item.body.encode("utf-8") if item.body is not None else None
    names: dict[str, str] = {"host": "Host"}
    proxy_used = False
    # (status, absolute Location or "") of each hop received
    hops: list[tuple[int, str]] = []
    offsite_host = ""
    try:
        while True:
            proxies = requests.utils.get_environ_proxies(url)
            proxy_used = proxy_used or requests.utils.select_proxy(url, proxies) is not None
            response = session.request(
                method,
                url,
                headers=headers,
                data=body,
                proxies=proxies,
                verify=_verify(),
                timeout=TIMEOUT_SECONDS,
                allow_redirects=False,
                stream=True,
            )
            for name in list(response.request.headers):
                names.setdefault(name.lower(), name)
            status = response.status_code
            location = response.headers.get("Location", "")
            try:
                target = urljoin(url, location) if location else ""
                urlsplit(target)
            except ValueError:
                # A Location urlsplit cannot read, such as a broken IPv6 literal.
                response.close()
                return NotProbed("request_failed")
            hops.append((status, target))
            if status not in _REDIRECT_STATUSES or not target or len(hops) > MAX_REDIRECTS:
                break
            offsite_host = _offsite(target, plan)
            if offsite_host:
                break
            response.close()
            if status == 303 or (status in (301, 302) and method == "POST"):
                method, body = "GET", None
                headers.pop("Content-Type", None)
            url = target
        try:
            raw = _read_capped(response)
        finally:
            response.close()
    except requests.RequestException:
        return NotProbed("request_failed")
    content_type = response.headers.get("Content-Type", "")
    first_status, first_location = hops[0]
    return ProbeResponse(
        first_status=first_status,
        first_location=first_location,
        final_status=status,
        final_url=url,
        media_type=normalize_media_type(content_type),
        text=raw.decode(_charset(content_type), errors="replace"),
        body_length=len(raw),
        offsite_host=offsite_host,
        retry_after="Retry-After" in response.headers,
        headers_sent=tuple(names.values()),
        proxy_used=proxy_used,
    )


def _rate_limited(outcome: ProbeOutcome) -> bool:
    if not isinstance(outcome, ProbeResponse):
        return False
    return outcome.final_status == 429 or (outcome.final_status == 503 and outcome.retry_after)


def send(
    plan: ProbePlan,
    *,
    session_factory: Callable[[], requests.Session] | None = None,
    delay: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> list[ProbeOutcome]:
    """Send *plan*'s items in order, one at a time, *delay* seconds apart.

    Returns one outcome per item, in order. A request that fails is
    ``NotProbed("request_failed")`` and the run goes on; after a 429, or a 503
    with ``Retry-After``, every later item is ``NotProbed("rate_limited")``
    and is not sent.
    """
    session = _harden((session_factory or default_session)())
    outcomes: list[ProbeOutcome] = []
    stopped = False
    try:
        for item in plan.items:
            if stopped:
                outcomes.append(NotProbed("rate_limited"))
                continue
            if outcomes:
                sleep(delay)
            outcome = _fetch(session, plan, item)
            outcomes.append(outcome)
            stopped = _rate_limited(outcome)
    finally:
        session.close()
    return outcomes


def finish(
    plan: ProbePlan, outcomes: Sequence[ProbeOutcome]
) -> tuple[tuple[LoggedOutEntry, ...], RunFacts]:
    """The run's entries (the plan's skips, then each item against its outcome)
    and its file-level facts."""
    entries = entries_from(
        [(skip.recording, skip.reason) for skip in plan.skipped],
        list(zip((item.recording for item in plan.items), outcomes, strict=True)),
    )
    return entries, run_facts(outcomes)
