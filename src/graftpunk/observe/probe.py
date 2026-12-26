"""Sending a logged-out probe plan: the only code of ``gp observe probe`` that
touches the network.

:func:`send` replays a :class:`~graftpunk.har.probe_select.ProbePlan` one request
at a time with a session that carries no cookie, credential, or environment
default, follows redirects by hand only while they stay in the plan's scope and
name no action, and stops sending once the site says it is rate limiting, or may
have said so in an answer whose headers cannot be read.
:func:`finish` turns the plan and its outcomes into the run's entries and file-level
facts (logged-out probe spec, 2026-11-27).
"""

from __future__ import annotations

import codecs
import http.client
import http.cookiejar
import json
import os
import time
import zlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from typing import Any, Final
from urllib.parse import urljoin, urlsplit

import requests
from requests.cookies import RequestsCookieJar
from requests.hooks import default_hooks
from urllib3.exceptions import HTTPError, InvalidHeader, ReadTimeoutError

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
from graftpunk.har.naming import declared_media_type
from graftpunk.har.paths import (
    authority_problem,
    host_in_scope,
    idna_host,
    normal_host,
    scope_host,
    sent_host,
)
from graftpunk.har.probe_select import ProbeItem, ProbePlan
from graftpunk.har.probe_url import names_an_action
from graftpunk.logging import get_logger
from graftpunk.observe.storage import replacing

LOG = get_logger(__name__)

__all__ = [
    "ACCEPT_ENCODING",
    "BODY_SECONDS",
    "MAX_BODY_BYTES",
    "MAX_REDIRECTS",
    "TIMEOUT_SECONDS",
    "ProbeOutcome",
    "default_session",
    "finish",
    "send",
    "write_logged_out",
]

ACCEPT_ENCODING: Final = "gzip, deflate"
MAX_REDIRECTS: Final = 5
TIMEOUT_SECONDS: Final = 10
BODY_SECONDS: Final = 10
MAX_BODY_BYTES: Final = 256 * 1024

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_HTTP_SCHEMES = frozenset({"http", "https"})
_CHUNK_BYTES = 16 * 1024
# The zlib window arguments to try for each Content-Encoding the probe reads: servers
# send deflate both zlib-wrapped, as the RFC has it, and raw.
_GZIP = (16 + zlib.MAX_WBITS,)
_WINDOWS: dict[str, tuple[int, ...]] = {
    "gzip": _GZIP,
    "x-gzip": _GZIP,
    "deflate": (zlib.MAX_WBITS, -zlib.MAX_WBITS),
}
# What one request can fail with. requests lets some urllib3 errors through (a
# redirect to a host whose label is empty or too long) and the ValueError of a
# header that latin-1 cannot hold; its own RequestException is an OSError.
_REQUEST_ERRORS = (requests.RequestException, HTTPError, ValueError, OSError)
# What reading a body can fail with too: one that is not what its Content-Encoding says.
_BODY_ERRORS = (*_REQUEST_ERRORS, zlib.error)


def default_session() -> requests.Session:
    """A ``requests.Session`` that trusts no environment setting, sends no
    default header, and keeps no cookie. :func:`send` applies the same to a
    session from its factory, and drops whatever else that one carries (its cookies,
    ``auth``, ``params``, ``cert`` and ``hooks``)."""
    return _harden(requests.Session())


def _harden(session: requests.Session) -> requests.Session:
    # trust_env off: no netrc credentials and no environment proxies merged
    # behind the probe's back; proxies are handed over per request instead.
    session.trust_env = False
    session.headers.clear()
    # A new jar, so the factory's own cookies are neither sent nor cleared for others.
    session.cookies = RequestsCookieJar(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    session.auth = None
    session.params = {}
    session.cert = None
    session.hooks = default_hooks()
    # Even with allow_redirects=False, Session.send runs one resolve_redirects
    # step on a 3xx: it buffers the whole body with no cap and parses Location
    # itself. With no redirect target it does neither, so _fetch is the only
    # reader of Location and _read_capped the only reader of a body.
    session.get_redirect_target = lambda response: None  # ty: ignore[invalid-assignment]
    return session


def _verify() -> str | bool:
    return os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True


def _charset(content_type: str) -> str:
    """The text encoding *content_type* names, or UTF-8 when it names none, one that
    cannot be read, an unknown one, or a bytes-to-bytes codec such as ``base64``."""
    message = Message()
    message["Content-Type"] = content_type
    try:
        charset = message.get_content_charset()
    except Exception:
        # The email parser fails on some malformed parameters with errors of many
        # types (a TypeError for a charset that is both encoded and continued).
        return "utf-8"
    if not charset:
        return "utf-8"
    try:
        info = codecs.lookup(charset)
    except (LookupError, ValueError):
        return "utf-8"
    return charset if getattr(info, "_is_text_encoding", False) else "utf-8"


def _decode(raw: bytes, content_type: str) -> str:
    try:
        return raw.decode(_charset(content_type), errors="replace")
    except (LookupError, UnicodeError):
        return raw.decode("utf-8", errors="replace")


def _read_some(raw: Any, amount: int) -> bytes:
    """At most *amount* bytes as sent, returning as soon as some have arrived."""
    if hasattr(raw, "read1"):
        return raw.read1(amount, decode_content=False)
    # urllib3 before 2.2 has no read1, and a larger read waits until it is full.
    return raw.read(1, decode_content=False)


def _read_wire(raw: Any, seconds: float) -> tuple[bytes, bool]:
    """The body as sent, up to ``MAX_BODY_BYTES`` or *seconds* of reading, and
    whether it was cut there."""
    deadline = time.monotonic() + seconds
    wire = bytearray()
    while len(wire) < MAX_BODY_BYTES:
        if time.monotonic() >= deadline:
            return bytes(wire), True
        try:
            chunk = _read_some(raw, min(_CHUNK_BYTES, MAX_BODY_BYTES - len(wire)))
        except ReadTimeoutError:
            # A stream that went quiet: what arrived is the answer.
            return bytes(wire), True
        if not chunk:
            return bytes(wire), False
        wire += chunk
    return bytes(wire), raw.length_remaining != 0


def _inflate(wire: bytes, window: int) -> tuple[bytes, bool]:
    """*wire* decompressed, every member of a gzip, to at most ``MAX_BODY_BYTES``, and
    whether that is less than all of it: there was more, or the stream has no end. zlib
    stops at the length it is given, so a small body cannot expand past the cap.

    Raises:
        zlib.error: *wire* is not a stream of *window*'s kind, or is broken.
    """
    body = b""
    ended = False
    while wire and len(body) <= MAX_BODY_BYTES:
        stream = zlib.decompressobj(window)
        try:
            body += stream.decompress(wire, MAX_BODY_BYTES + 1 - len(body))
        except zlib.error:
            if not ended:
                raise
            break  # bytes after the last member that start no other one
        ended = stream.eof
        # Only gzip may hold several streams, one after the other.
        wire = stream.unused_data if window in _GZIP else b""
    return body[:MAX_BODY_BYTES], not ended or len(body) > MAX_BODY_BYTES


def _decompressed(wire: bytes, encoding: str, *, cut: bool) -> tuple[bytes, bool]:
    """*wire* decoded by *encoding*, a key of ``_WINDOWS``, up to ``MAX_BODY_BYTES``,
    and whether the body was cut: *cut* already, or less than all of it was decoded.

    Raises:
        zlib.error: *wire* is whole and is not what *encoding* says.
    """
    if not wire:
        return b"", cut
    error: zlib.error | None = None
    for window in _WINDOWS[encoding]:
        try:
            body, partial = _inflate(wire, window)
        except zlib.error as exc:
            error = exc
            continue
        return body, cut or partial
    if error is not None and not cut:
        raise error
    return b"", True


def _read_capped(response: requests.Response, seconds: float) -> tuple[bytes, bool]:
    """The decoded body, and whether the probe ended it early: at
    ``MAX_BODY_BYTES`` (as sent, or decoded) or after *seconds* of reading. A body
    under an encoding the probe did not ask for, or under more than one, is not read:
    it is empty and cut.

    The deadline is checked between reads of the body's bytes as sent, so the last
    read can overrun it by one socket timeout (``TIMEOUT_SECONDS``). It bounds nothing
    else: a server that keeps sending a byte within each socket timeout can hold the
    probe for as long as it likes in the response headers, in repeated
    ``100 Continue`` answers, or in a chunk-size line. Ctrl+C ends such a run."""
    header = response.headers.get("Content-Encoding", "")
    layers = [name for part in header.split(",") if (name := part.strip().lower())]
    layers = [name for name in layers if name != "identity"]
    if len(layers) > 1 or any(name not in _WINDOWS for name in layers):
        return b"", True
    wire, cut = _read_wire(response.raw, seconds)
    return _decompressed(wire, layers[0], cut=cut) if layers else (wire, cut)


def _location(response: requests.Response) -> str:
    """The ``Location`` header, with raw UTF-8 bytes read as UTF-8, as requests
    reads them (http.client decodes every header as latin-1)."""
    location = response.headers.get("Location", "")
    try:
        return location.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return location


def _port_is_usable(url: str) -> bool:
    try:
        return urlsplit(url).port != 0
    except ValueError:
        return False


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
        ValueError: *target* cannot be read as a URL, or it names the site's own
            host with a port nothing can listen on (0, or over 65535).
        requests.RequestException: requests cannot prepare it.
    """
    parts = urlsplit(target)
    scheme = parts.scheme.lower()
    split_host = normal_host(scheme, parts.netloc)
    if scheme not in _HTTP_SCHEMES:
        return target, split_host or scheme or target, "off_scope_host"
    if not _port_is_usable(target) and host_in_scope(
        scope_host(split_host), scope_host(plan.scope_root)
    ):
        raise ValueError("unusable port")
    problem = authority_problem(target)
    prepared = requests.Request("GET", target).prepare().url or ""
    # Judged again on the prepared URL, the one that is sent.
    host = sent_host(prepared)
    if problem == "host_mismatch" or host != idna_host(split_host) or not plan.in_scope(host):
        return prepared, host or split_host or scheme, "off_scope_host"
    if problem == "userinfo":
        return prepared, host, "secret_value"
    return prepared, "", None


def _is_followed(url: str, target: str) -> bool:
    """Whether a redirect from *url* to *target*, both as sent, is requested: not one
    that names an action, which ``select`` would have skipped as a recorded URL, nor one
    that leaves https for http."""
    here, there = urlsplit(url), urlsplit(target)
    downgrade = here.scheme == "https" and there.scheme == "http"
    return not downgrade and not names_an_action(there.path, there.query)


def _fetch(
    session: requests.Session,
    plan: ProbePlan,
    item: ProbeItem,
    *,
    delay: float,
    sleep: Callable[[float], None],
    first: bool,
    body_seconds: float,
) -> ProbeOutcome:
    """One item: the request and the redirects of it that are followed, the capped
    body, and the header names and proxy use of every hop. Every request but the
    run's *first* waits *delay* seconds, redirect hops included. A body that cannot
    be read is empty and cut: the status alone can end the run.

    Raises:
        ValueError, OSError, HTTPError: The request, or a redirect of it, was
            not answered with a status and headers (``_REQUEST_ERRORS``).
    """
    url, _, refused = _sendable(item.url, plan)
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
    unfollowed = False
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
        location = _location(response)
        # hops counts the responses before this one, so at MAX_REDIRECTS this
        # is request MAX_REDIRECTS + 1: the chain ends here, Location unread.
        if status not in _REDIRECT_STATUSES or not location or len(hops) >= MAX_REDIRECTS:
            unfollowed = status in _REDIRECT_STATUSES and bool(location)
            hops.append((status, ""))
            break
        try:
            target, refused_host, refused = _sendable(urljoin(url, location), plan)
        except _REQUEST_ERRORS:
            response.close()
            raise
        hops.append((status, target))
        if refused is not None:
            offsite_host = refused_host
            break
        if not _is_followed(url, target):
            unfollowed = True
            break
        response.close()
        if status == 303 or (status in (301, 302) and method == "POST"):
            method, body = "GET", None
            headers.pop("Content-Type", None)
        url = target
    try:
        raw, cut = _read_capped(response, body_seconds)
    except _BODY_ERRORS:
        raw, cut = b"", True
    finally:
        response.close()
    content_type = response.headers.get("Content-Type", "")
    first_status, first_location = hops[0]
    return ProbeResponse(
        first_status=first_status,
        first_location=first_location,
        final_status=status,
        final_url=url,
        media_type=declared_media_type(content_type),
        text=_decode(raw, content_type),
        body_length=len(raw),
        offsite_host=offsite_host,
        retry_after="Retry-After" in response.headers,
        headers_sent=tuple(names.values()),
        proxy_used=proxy_used,
        cut=cut,
        final_location=hops[-1][1],
        redirects=len(hops) - 1,
        unfollowed=unfollowed,
    )


def _lost_the_status(error: BaseException) -> bool:
    """True when *error* is a refusal of the site's own response headers: a
    ``Content-Length`` of two lengths, more headers than http.client takes, or one too
    long. The status that came with them is lost, and may have been a 429."""
    cause: BaseException | None = error
    while cause is not None:
        # http.client has no class of its own for too many headers.
        if isinstance(cause, InvalidHeader | http.client.LineTooLong) or (
            type(cause) is http.client.HTTPException
        ):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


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
    body_seconds: float = BODY_SECONDS,
    on_request: Callable[[int, ProbeItem], None] | None = None,
) -> list[ProbeOutcome]:
    """Send *plan*'s items in order, one at a time, *delay* seconds apart.

    Returns one outcome per item, in order. A request that fails before it is
    answered is ``NotProbed("request_failed")`` with its error's type, and the run
    goes on; after a 429, or a 503
    with ``Retry-After``, every later item is ``NotProbed("rate_limited")``
    and is not sent. After an answer whose headers cannot be read, which may have been
    one of those, every later item is ``NotProbed("unreadable_answer")`` and is not
    sent. A body still arriving after *body_seconds* is cut there
    (``ProbeResponse.cut``); a server that drips its response headers is not
    (:func:`_read_capped`). *on_request* is called with each item and its number,
    from 1, before it is sent.
    """
    session = _harden((session_factory or default_session)())
    outcomes: list[ProbeOutcome] = []
    stopped: NotProbedReason | None = None
    try:
        for number, item in enumerate(plan.items, start=1):
            if stopped is not None:
                outcomes.append(NotProbed(stopped))
                continue
            if on_request is not None:
                on_request(number, item)
            try:
                outcome = _fetch(
                    session,
                    plan,
                    item,
                    delay=delay,
                    sleep=sleep,
                    first=not outcomes,
                    body_seconds=body_seconds,
                )
            except _REQUEST_ERRORS as exc:
                error = type(exc).__name__
                LOG.info("probe_request_failed", endpoint=item.recording.endpoint_key, error=error)
                outcome = NotProbed("request_failed", error)
                if _lost_the_status(exc):
                    stopped = "unreadable_answer"
            outcomes.append(outcome)
            if _rate_limited(outcome):
                stopped = "rate_limited"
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
    """Write the run's ``logged-out.json`` (0600) and return its path. A write that
    fails or is interrupted leaves an earlier file as it was."""
    path = run_dir / LOGGED_OUT_FILE
    document = to_json(entries, facts, probed_at=now or datetime.now(UTC))
    text = json.dumps(document, indent=2, sort_keys=True) + "\n"
    with replacing(path) as handle:
        handle.write(text.encode("utf-8"))
    return path
