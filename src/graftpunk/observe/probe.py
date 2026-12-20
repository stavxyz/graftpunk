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
import json
import os
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from typing import Final
from urllib.parse import urljoin, urlsplit

import requests

from graftpunk.har.logged_out import (
    LOGGED_OUT_FILE,
    LoggedOutEntry,
    NotProbed,
    NotProbedReason,
    ProbeOutcome,
    ProbeResponse,
    RunFacts,
    entries_from,
    run_facts,
    to_json,
)
from graftpunk.har.naming import normalize_media_type
from graftpunk.har.paths import authority_problem, normal_host, sent_host
from graftpunk.har.probe_select import ProbeItem, ProbePlan
from graftpunk.observe.storage import write_private_file

__all__ = [
    "ACCEPT_ENCODING",
    "MAX_BODY_BYTES",
    "MAX_REDIRECTS",
    "TIMEOUT_SECONDS",
    "ProbeOutcome",
    "default_session",
    "finish",
    "send",
    "write_logged_out",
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
    # Even with allow_redirects=False, Session.send runs one resolve_redirects
    # step on a 3xx: it buffers the whole body with no cap and parses Location
    # itself. With no redirect target it does neither, so _fetch is the only
    # reader of Location and _read_capped the only reader of a body.
    session.get_redirect_target = lambda response: None  # ty: ignore[invalid-assignment]
    return session


def _verify() -> str | bool:
    return os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True


def _charset(content_type: str) -> str:
    """The text encoding *content_type* names, or UTF-8 when it names none, an
    unknown one, or a bytes-to-bytes codec such as ``base64``."""
    message = Message()
    message["Content-Type"] = content_type
    charset = message.get_content_charset()
    if not charset:
        return "utf-8"
    try:
        info = codecs.lookup(charset)
    except LookupError:
        return "utf-8"
    return charset if getattr(info, "_is_text_encoding", False) else "utf-8"


def _decode(raw: bytes, content_type: str) -> str:
    try:
        return raw.decode(_charset(content_type), errors="replace")
    except (LookupError, UnicodeError):
        return raw.decode("utf-8", errors="replace")


def _read_capped(response: requests.Response) -> bytes:
    body = bytearray()
    for chunk in response.iter_content(_CHUNK_BYTES):
        body += chunk
        if len(body) >= MAX_BODY_BYTES:
            break
    return bytes(body[:MAX_BODY_BYTES])


def _sendable(target: str, plan: ProbePlan) -> tuple[str, str, NotProbedReason | None]:
    """*target* as it would be requested, then, when the probe may not send it,
    the host it names (or, with none, its scheme) and why; else ``""`` and None.
    The one test for an item's own URL and every redirect hop.

    ``off_scope_host``: another scheme, a host out of the plan's scope, or a host
    requests would connect to that is not the one ``urlsplit`` reads
    (:func:`~graftpunk.har.paths.authority_problem`, which ``select`` applies
    too). ``secret_value``: a username or password in the URL, which requests
    would send as ``Authorization``.

    Raises:
        ValueError: *target* cannot be read as a URL.
        requests.RequestException: requests cannot prepare it.
    """
    parts = urlsplit(target)
    scheme = parts.scheme.lower()
    split_host = normal_host(scheme, parts.netloc)
    if scheme not in _HTTP_SCHEMES:
        return target, split_host or scheme or target, "off_scope_host"
    problem = authority_problem(target)
    prepared = requests.Request("GET", target).prepare().url or ""
    # Judged again on the prepared URL, the one that is sent.
    host = sent_host(prepared)
    if problem == "host_mismatch" or host != split_host or not plan.in_scope(host):
        return prepared, host or split_host or scheme, "off_scope_host"
    if problem == "userinfo":
        return prepared, host, "secret_value"
    return prepared, "", None


def _fetch(
    session: requests.Session,
    plan: ProbePlan,
    item: ProbeItem,
    *,
    delay: float,
    sleep: Callable[[float], None],
    first: bool,
) -> ProbeOutcome:
    """One item: the request and its in-scope redirects, the capped body, and
    the header names and proxy use of every hop. Every request but the run's
    *first* waits *delay* seconds, redirect hops included."""
    try:
        url, _, refused = _sendable(item.url, plan)
    except (ValueError, requests.RequestException):
        return NotProbed("request_failed")
    if refused is not None:
        return NotProbed(refused)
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
            if hops or not first:
                sleep(delay)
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
            # hops counts the responses before this one, so at MAX_REDIRECTS this
            # is request MAX_REDIRECTS + 1: the chain ends here, Location unread.
            if status not in _REDIRECT_STATUSES or not location or len(hops) >= MAX_REDIRECTS:
                hops.append((status, ""))
                break
            try:
                target, refused_host, refused = _sendable(urljoin(url, location), plan)
            except (ValueError, requests.RequestException):
                response.close()
                return NotProbed("request_failed")
            hops.append((status, target))
            if refused is not None:
                offsite_host = refused_host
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
        text=_decode(raw, content_type),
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
            outcome = _fetch(session, plan, item, delay=delay, sleep=sleep, first=not outcomes)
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


def write_logged_out(
    run_dir: Path,
    entries: Sequence[LoggedOutEntry],
    facts: RunFacts,
    *,
    now: datetime | None = None,
) -> Path:
    """Write the run's ``logged-out.json`` (0600) and return its path."""
    path = run_dir / LOGGED_OUT_FILE
    document = to_json(entries, facts, probed_at=now or datetime.now(UTC))
    write_private_file(path, json.dumps(document, indent=2, sort_keys=True) + "\n")
    return path
