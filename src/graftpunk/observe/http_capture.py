"""Observe capture for HTTP made with ``requests``: plugin commands and ``gp http``.

A plugin command runs on a ``requests`` session, with no browser to record
from, so ``gp --observe=full`` records that session's traffic. While the
capture runs, the session's ``send`` and each mounted adapter's ``send`` are
wrapped: the adapters note each response, each redirect hop included, with
when its request was sent, whether it went through ``Session.request``,
``Session.send`` or carried its own ``hooks=``; the session call records them
once requests is done with them. Nothing here reads a response body, so a
request does what it does with observe off. The entries are built by the
browser captures' own builder and bodies follow their rules
(:func:`graftpunk.observe.capture._process_response_body`).

Entries are spooled to a file in the run directory as they are recorded, so a
long command holds at most one call's responses in memory for the recorder;
bodies too large or not text for the HAR are written to ``bodies/`` at once.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import requests
import requests.adapters

from graftpunk.graftpunk_session import GraftpunkSession
from graftpunk.logging import get_logger
from graftpunk.observe.capture import (
    MAX_RESPONSE_BODY_SIZE,
    _build_har_entry,
    _keep_post_data,
    _PostBody,
    _process_response_body,
    _response_summary,
)

if TYPE_CHECKING:
    from graftpunk.observe.run import Redaction

LOG = get_logger(__name__)

#: The spool's name in the run directory; it is removed once the HAR is written.
SPOOL_NAME = "network.har.spool"


def _request_body(body: Any) -> _PostBody | None:
    """The prepared request's body as bytes and text, or None for a streamed one."""
    if isinstance(body, str):
        return _PostBody(body.encode("utf-8", errors="surrogatepass"), body)
    if isinstance(body, bytes | bytearray):
        raw = bytes(body)
        try:
            return _PostBody(raw, raw.decode("utf-8"))
        except UnicodeDecodeError:
            return _PostBody(raw, None)
    return None


def _response_headers(response: requests.Response) -> dict[str, str]:
    """The response headers, every ``Set-Cookie`` line kept.

    ``response.headers`` joins repeated headers with ``", "``, which runs the
    cookies together; the raw urllib3 headers still hold each line. They are
    joined with newlines, as Chrome hands the browser captures several
    ``Set-Cookie`` headers, so the HAR's ``response.cookies`` parse the same.
    """
    headers = dict(response.headers)
    raw_headers = getattr(response.raw, "headers", None)
    getlist = getattr(raw_headers, "getlist", None)
    if getlist is None:
        return headers
    for name in list(headers):
        if name.lower() == "set-cookie":
            lines = getlist(name)
            if lines:
                headers[name] = "\n".join(lines)
    return headers


def _loggable_url(url: str | None, redact: Redaction | Iterable[str]) -> str | None:
    """*url* scrubbed of *redact*, for a log line."""
    if not url:
        return url
    from graftpunk.observe.run import redact_text

    return redact_text(url, redact, in_url=True)


def _has_empty_body(response: requests.Response) -> bool:
    """True when the response says it has no body (``Content-Length: 0``)."""
    return response.headers.get("Content-Length", "").strip() == "0"


def har_entry_for_response(
    response: requests.Response,
    request_id: str,
    *,
    started: float,
    elapsed: float,
    max_body_size: int = MAX_RESPONSE_BODY_SIZE,
    bodies_dir: Path | None = None,
    body_unread: str | None = None,
    redact: Redaction | Iterable[str] = (),
) -> dict[str, Any]:
    """One HAR 1.2 entry for *response* and the request that produced it.

    Built the way the browser captures build theirs, so the digest, ``gp
    observe`` and ``gp plugin new`` read it the same. *started* is when the
    request was sent (seconds since the epoch) and *elapsed* how long it took,
    in seconds.

    The request body is kept like a browser capture's: UTF-8 within
    *max_body_size* in the HAR, otherwise in *bodies_dir* as
    ``<request_id>.request<ext>``. The response body follows
    :func:`graftpunk.observe.capture._process_response_body`: text within
    *max_body_size* goes into the HAR, decoded with its declared charset, else
    as UTF-8 (no charset is guessed); any other body, one that does not
    decode included, goes to *bodies_dir* as raw bytes; without one it is left
    out and marked. The body is the one requests read (``Response._content``);
    this never reads a body. With *body_unread* set, requests left the body
    unread, and the entry says why with ``_bodyNotCaptured`` and
    ``_bodyNotCapturedReason``, except a streamed response with no body to
    miss (a redirect hop or ``Content-Length: 0``). A URL this logs is scrubbed
    of *redact*.
    """
    request = response.request
    request_headers: Mapping[str, str] = request.headers if request is not None else {}
    data: dict[str, Any] = {
        "url": (request.url if request is not None else None) or response.url,
        "method": (request.method if request is not None else None) or "GET",
        "headers": dict(request_headers),
        "timestamp": started,
    }
    if request is not None and request.body is not None:
        body = _request_body(request.body)
        if body is None:
            data["_post_data_unavailable"] = True
            LOG.warning(
                "post_data_unavailable",
                request_id=request_id,
                method=data["method"],
                url=_loggable_url(data["url"], redact),
                error="streamed request body",
                hint="A request body sent from a file or generator is not recorded",
            )
        else:
            _keep_post_data(
                data,
                body,
                max_body_size=max_body_size,
                bodies_dir=bodies_dir,
                request_id=request_id,
            )

    content_type = response.headers.get("Content-Type", "")
    summary = _response_summary(
        response.status_code or 0,
        response.reason,
        _response_headers(response),
        content_type.split(";")[0].strip(),
    )
    location = response.headers.get("Location")
    if response.is_redirect and location:
        summary["redirectURL"] = urllib.parse.urljoin(response.url or "", location)
    if body_unread is None:
        # The body as requests read it; this never reads it itself.
        content = response.__dict__.get("_content")
        _process_response_body(
            summary,
            content if isinstance(content, bytes) else b"",
            False,
            request_id,
            content_type,
            max_body_size,
            bodies_dir,
        )
    elif body_unread != "streamed" or not (response.is_redirect or _has_empty_body(response)):
        # A streamed redirect hop or empty response has no body to have missed.
        summary["_bodyNotCaptured"] = body_unread
    data["response"] = summary

    entry = _build_har_entry(data)
    entry["time"] = elapsed * 1000
    return entry


def har_entry_for_failed_request(
    request: requests.PreparedRequest,
    request_id: str,
    *,
    started: float,
    elapsed: float,
    error: BaseException,
    max_body_size: int = MAX_RESPONSE_BODY_SIZE,
    bodies_dir: Path | None = None,
    redact: Redaction | Iterable[str] = (),
) -> dict[str, Any]:
    """One HAR 1.2 entry for a request that got no response (a refused connection).

    The request is kept as :func:`har_entry_for_response` keeps it; the
    response has status 0, as a browser HAR gives a failed request, and
    ``response._error`` holds the error's type and message.
    """
    response = requests.Response()
    response.request = request
    response.url = request.url or ""
    response.status_code = 0
    entry = har_entry_for_response(
        response,
        request_id,
        started=started,
        elapsed=elapsed,
        max_body_size=max_body_size,
        bodies_dir=bodies_dir,
        body_unread="no_response",
        redact=redact,
    )
    entry["response"]["_error"] = f"{type(error).__name__}: {error}"
    return entry


class _Noted(NamedTuple):
    """One response an adapter returned, or one request that got none."""

    started: float
    duration: float | None
    response: requests.Response | None = None
    request: requests.PreparedRequest | None = None
    error: BaseException | None = None


class _RecordingAdapterSend:
    """Stands in for one adapter's ``send`` while a capture runs.

    It notes each response the adapter returns, with when its request was
    sent and how long the adapter took, and reads nothing: the body is read
    where requests reads it, so a request does exactly what it does with
    observe off. It is an instance attribute of the adapter, never pickled
    with it: ``HTTPAdapter.__getstate__`` keeps only the adapter's settings.
    """

    def __init__(self, capture: HttpCaptureBackend, original: Any) -> None:
        self.capture = capture
        self.original = original

    def __call__(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> Any:
        started = time.time()
        try:
            response = self.original(request, *args, **kwargs)
        except Exception as exc:
            self.capture._seen(_Noted(started, time.time() - started, None, request, exc))
            raise
        self.capture._seen(_Noted(started, time.time() - started, response))
        return response


# Neither returns the instance dict, which would hold the wrapper.
_WRAPPABLE_SESSION_STATES = (requests.Session.__getstate__, GraftpunkSession.__getstate__)


class _RecordingSessionSend:
    """Stands in for the session's ``send`` while a capture runs.

    requests follows redirects by calling ``self.send`` again, so one outer
    call holds every hop of a request. When the outer call ends, requests has
    read every body it reads (each hop's in ``resolve_redirects``, the last one
    unless streamed), and the hops the adapters noted are recorded then, with
    the bodies as requests left them. Whether the call returned or raised, what
    it returns or raises is the original's. It is an instance attribute,
    outside ``requests.Session.__attrs__`` and what ``GraftpunkSession`` adds to
    them, so it is never pickled.
    """

    def __init__(self, capture: HttpCaptureBackend, original: Any) -> None:
        self.capture = capture
        self.original = original

    def __call__(self, request: requests.PreparedRequest, **kwargs: Any) -> Any:
        local = self.capture._local
        outer = getattr(local, "depth", 0) == 0
        if outer:
            local.seen = []
            local.started = time.time()
        local.depth = getattr(local, "depth", 0) + 1
        result: requests.Response | None = None
        error: BaseException | None = None
        try:
            result = self.original(request, **kwargs)
            return result
        except BaseException as exc:
            error = exc
            raise
        finally:
            local.depth -= 1
            if outer and not isinstance(error, Exception) and error is not None:
                # KeyboardInterrupt, SystemExit: propagate untouched, no I/O.
                local.seen = None
            elif outer:
                seen, local.seen = local.seen, None
                # Session.send streams by the session's default when not told.
                stream = bool(kwargs.get("stream", self.capture._session.stream))
                self.capture._finish_call(seen, local.started, result, error, stream)


def _response_whose_read_raised(error: BaseException | None) -> requests.Response | None:
    """The response whose body read raised *error*, or None when no read did.

    requests reads a body in ``Response.iter_content``'s inner ``generate``,
    so the response is that frame's ``self`` in the error's traceback. A
    hook's own error (a ``ValueError``, a ``ConnectionError`` from a side call
    on another session) has no such frame, and blames no body. A read starts
    no other request, so a traceback holds at most one such frame.
    """
    if not isinstance(error, Exception):
        return None
    tb = error.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        if code.co_name == "generate" and code.co_filename == requests.models.__file__:
            candidate = tb.tb_frame.f_locals.get("self")
            if isinstance(candidate, requests.Response):
                return candidate
        tb = tb.tb_next
    return None


def _read_by_requests(response: requests.Response) -> bool:
    """Whether requests read *response*'s body (``Response.content`` succeeded)."""
    return response.__dict__.get("_content", False) is not False


class HttpCaptureBackend:
    """Capture backend recording a ``requests`` session's traffic.

    ``start_capture`` wraps the session's ``send`` and the ``send`` of every
    adapter mounted on it (see :class:`_RecordingSessionSend` and
    :class:`_RecordingAdapterSend`); ``stop_capture`` puts them back. Each
    response is recorded once requests is done with the call that produced it,
    so recording reads no body requests would not read and changes no outcome,
    hook or cookie. A session or adapter with a pickled state that is neither
    ``requests``' nor ``GraftpunkSession``'s is not wrapped, since its wrapper
    could be pickled with it; neither is an adapter mounted after the capture starts. A request
    through such an adapter is still recorded from the response the session
    returns, timed from the call's start in chain order, but one that raises
    is not, and a warning says so. Recording never raises into the request: a
    response it cannot record is logged and skipped. A response that arrives
    after ``stop_capture`` is dropped.

    With *spool_path*, each entry is appended to that file as JSON when it is
    recorded, scrubbed of *redact* first, and :meth:`iter_har_entries` reads
    them back one at a time; without it they are kept in memory. There is no
    browser, so screenshots, page source and console logs are always empty.
    """

    def __init__(
        self,
        session: requests.Session,
        max_body_size: int = MAX_RESPONSE_BODY_SIZE,
        bodies_dir: Path | None = None,
        spool_path: Path | None = None,
        redact: Redaction | Iterable[str] = (),
    ) -> None:
        from graftpunk.observe.run import as_redaction

        self._session = session
        self._max_body_size = max_body_size
        self._bodies_dir = bodies_dir
        self._spool_path = spool_path
        self._redact = as_redaction(redact)
        self._entries: list[dict[str, Any]] = []
        self._count = 0
        self._lock = threading.Lock()
        self._local = threading.local()
        self._stopped = False
        self._warned_unwrapped = False
        self._wrapped: list[Any] = []

    def _loggable(self, url: str | None) -> str | None:
        """*url* scrubbed of the run's secrets, for a log line."""
        return _loggable_url(url, self._redact)

    def _next_id(self) -> str:
        with self._lock:
            self._count += 1
            return f"http-{self._count}"

    def _seen(self, noted: _Noted) -> None:
        """Note what an adapter returned (or raised), for its session call to record."""
        seen = getattr(self._local, "seen", None)
        if seen is not None:
            seen.append(noted)
            return
        # An adapter used without the session's send: nothing will read the
        # body on requests' behalf here, and the recorder reads none itself.
        if noted.response is not None:
            self.record(
                noted.response, noted.started, noted.duration or 0.0, body_unread="not_read"
            )
        elif noted.request is not None and noted.error is not None:
            self.record_failure(noted.request, noted.started, noted.duration or 0.0, noted.error)

    def _finish_call(
        self,
        seen: list[_Noted],
        call_started: float,
        result: requests.Response | None,
        error: BaseException | None,
        stream: bool,
    ) -> None:
        """Record every request of one session call, as requests left it."""
        try:
            self._record_call(seen, call_started, result, error, stream)
        except Exception as exc:  # noqa: BLE001 - recording must never break the request
            LOG.error("http_capture_record_failed", error=str(exc), exc_type=type(exc).__name__)

    def _record_call(
        self,
        seen: list[_Noted],
        call_started: float,
        result: requests.Response | None,
        error: BaseException | None,
        stream: bool,
    ) -> None:
        noted = {id(n.response) for n in seen if n.response is not None}
        if result is not None:
            # Responses no wrapped adapter noted (a late-mounted adapter): timed
            # in chain order from the call's start, each after the one before.
            next_start = call_started
            for response in [*result.history, result]:
                elapsed = response.elapsed.total_seconds()
                if id(response) in noted:
                    match = next(n for n in seen if n.response is response)
                    next_start = match.started + (match.duration or elapsed)
                    continue
                self._warn_unwrapped()
                seen.append(_Noted(next_start, elapsed, response))
                next_start += elapsed
        seen.sort(key=lambda n: n.started)
        failed_read = _response_whose_read_raised(error)
        for index, item in enumerate(seen):
            if item.response is None:
                if item.request is not None and item.error is not None:
                    self.record_failure(
                        item.request, item.started, item.duration or 0.0, item.error
                    )
                continue
            response = item.response
            reason = self._unread_reason(
                response,
                stream=stream,
                error=error,
                read_raised=response is failed_read,
                followed=index < len(seen) - 1,
            )
            self.record(
                response,
                item.started,
                item.duration if item.duration is not None else response.elapsed.total_seconds(),
                body_unread=reason,
            )

    @staticmethod
    def _unread_reason(
        response: requests.Response,
        *,
        stream: bool,
        error: BaseException | None,
        read_raised: bool,
        followed: bool,
    ) -> str | None:
        """Why *response*'s body is not in hand, or None when requests read it.

        The recorder reads no body: it records what requests read and says why
        the rest is missing. *followed* is true when the call sent something
        after this response; *read_raised* is true when reading this body
        raised the call's *error* (:func:`_response_whose_read_raised`).

        - ``streamed``: the caller asked for a stream, so the body is the
          caller's to read.
        - ``read_failed``: a redirect hop requests moved past, so it tried to
          read the hop's body, failed, and tolerated it.
        - ``read_failed: <error>``: reading this body raised the call's error
          (a broken, undecodable or timed-out body).
        - ``not_read: <error>``: the call raised something else before requests
          read this body (a response hook raised, or another body's read). The
          caller can still read it from the response, which a
          ``raise_for_status`` error carries as ``exc.response``.
        - ``not_read``: nothing read it (a 401 a hook replaced).
        """
        if _read_by_requests(response):
            return None
        if stream:
            return "streamed"
        if response.is_redirect and followed:
            return "read_failed"
        if read_raised and error is not None:
            return f"read_failed: {type(error).__name__}"
        if error is not None:
            return f"not_read: {type(error).__name__}"
        return "not_read"

    def _warn_unwrapped(self) -> None:
        if self._warned_unwrapped:
            return
        self._warned_unwrapped = True
        LOG.warning(
            "http_capture_adapter_not_recorded",
            hint=(
                "A request went through an adapter the capture did not wrap (mounted "
                "after it started, or with its own pickled state); it is recorded from "
                "the response, and a request through it that raises is not recorded"
            ),
        )

    def record_failure(
        self,
        request: requests.PreparedRequest,
        started: float,
        elapsed: float,
        error: BaseException,
    ) -> None:
        """Add one entry for a request that got no response; log and skip on failure."""
        if self._stopped:
            LOG.debug("http_capture_response_after_stop", url=self._loggable(request.url))
            return
        request_id = self._next_id()
        try:
            self._keep(
                har_entry_for_failed_request(
                    request,
                    request_id,
                    started=started,
                    elapsed=elapsed,
                    error=error,
                    max_body_size=self._max_body_size,
                    bodies_dir=self._bodies_dir,
                    redact=self._redact,
                )
            )
        except Exception as exc:  # noqa: BLE001 - recording must never break the request
            LOG.error(
                "http_capture_record_failed",
                request_id=request_id,
                url=self._loggable(request.url),
                error=str(exc),
                exc_type=type(exc).__name__,
            )

    def record(
        self,
        response: requests.Response,
        started: float,
        elapsed: float,
        *,
        body_unread: str | None = None,
    ) -> None:
        """Add one entry for *response*; log and skip it if it cannot be built."""
        if self._stopped:
            LOG.debug(
                "http_capture_response_after_stop",
                url=self._loggable(getattr(response, "url", None)),
            )
            return
        request_id = self._next_id()
        try:
            entry = har_entry_for_response(
                response,
                request_id,
                started=started,
                elapsed=elapsed,
                max_body_size=self._max_body_size,
                bodies_dir=self._bodies_dir,
                body_unread=body_unread,
                redact=self._redact,
            )
            self._keep(entry)
        except Exception as exc:  # noqa: BLE001 - recording must never break the request
            LOG.error(
                "http_capture_record_failed",
                request_id=request_id,
                url=self._loggable(getattr(response, "url", None)),
                error=str(exc),
                exc_type=type(exc).__name__,
            )

    def _keep(self, entry: dict[str, Any]) -> None:
        if self._redact:
            from graftpunk.observe.run import redact_har_entries, redact_request_body_files

            # The body file first: it is on disk already, whether or not the entry is kept.
            if self._bodies_dir is not None:
                redact_request_body_files([entry], self._redact, self._bodies_dir.parent)
            (entry,) = redact_har_entries([entry], self._redact)
        with self._lock:
            # Checked under the lock stop_capture takes: once the run is being
            # written, a late response must not recreate the spool.
            if self._stopped:
                LOG.debug("http_capture_response_after_stop", url=entry["request"]["url"])
                return
            if self._spool_path is None:
                self._entries.append(entry)
                return
            from graftpunk.observe.storage import write_private_file

            write_private_file(self._spool_path, json.dumps(entry) + "\n", append=True)

    def start_capture(self) -> None:
        """Begin recording every request the session sends. One that raises puts
        back each ``send`` it had wrapped, so nothing is recorded after it."""
        try:
            self._wrap_sends()
        except BaseException:
            self.stop_capture()
            raise
        LOG.debug("http_capture_started", wrapped=len(self._wrapped))

    def _wrap_sends(self) -> None:
        with self._lock:
            self._stopped = False
        session_send = self._session.__dict__.get("send")
        if isinstance(session_send, _RecordingSessionSend):
            pass
        elif type(self._session).__getstate__ not in _WRAPPABLE_SESSION_STATES:
            # Its pickled state may hold its instance dict, and with it the
            # wrapper and this capture's thread-local state.
            LOG.warning(
                "http_capture_session_not_recorded",
                session=type(self._session).__name__,
                hint="It has a pickled state of its own, so its send is not wrapped",
            )
        else:
            self._session.__dict__["send"] = _RecordingSessionSend(self, self._session.send)
            self._wrapped.append(self._session)
        for prefix, adapter in self._session.adapters.items():
            if isinstance(adapter.__dict__.get("send"), _RecordingAdapterSend):
                continue
            if type(adapter).__getstate__ is not requests.adapters.HTTPAdapter.__getstate__:
                LOG.warning(
                    "http_capture_adapter_not_recorded",
                    prefix=prefix,
                    adapter=type(adapter).__name__,
                    hint="Its pickled state is not HTTPAdapter's, so it is not wrapped",
                )
                continue
            adapter.send = _RecordingAdapterSend(self, adapter.send)
            self._wrapped.append(adapter)

    def stop_capture(self) -> None:
        """Stop recording and put each ``send`` back. Safe to call twice."""
        with self._lock:
            self._stopped = True
        for owner in self._wrapped:
            wrapper = owner.__dict__.get("send")
            if not isinstance(wrapper, _RecordingAdapterSend | _RecordingSessionSend):
                continue
            if wrapper.capture is not self:
                continue
            original = wrapper.original
            if getattr(original, "__self__", None) is owner and (
                getattr(original, "__func__", None) is getattr(type(owner), "send", None)
            ):
                del owner.__dict__["send"]
            else:
                owner.send = original
        self._wrapped = []
        LOG.debug("http_capture_stopped")

    async def start_capture_async(self) -> None:
        """Same as :meth:`start_capture`; nothing here is asynchronous."""
        self.start_capture()

    async def stop_capture_async(self) -> None:
        """Same as :meth:`stop_capture`; nothing here is asynchronous."""
        self.stop_capture()

    def take_screenshot_sync(self) -> bytes | None:
        """There is no page to take a screenshot of."""
        return None

    async def take_screenshot(self) -> bytes | None:
        """There is no page to take a screenshot of."""
        return None

    async def get_page_source(self) -> str | None:
        """There is no page."""
        return None

    def iter_har_entries(self) -> Iterator[dict[str, Any]]:
        """The HAR entries recorded so far, one at a time, in the order recorded."""
        if self._spool_path is None:
            yield from list(self._entries)
            return
        if not self._spool_path.exists():
            return
        with self._spool_path.open(encoding="utf-8") as spool:
            for line in spool:
                if line.strip():
                    yield json.loads(line)

    def get_har_entries(self) -> list[dict[str, Any]]:
        """The HAR entries recorded so far, in the order recorded."""
        return list(self.iter_har_entries())

    def discard_spool(self) -> None:
        """Remove the spool file."""
        if self._spool_path is not None:
            self._spool_path.unlink(missing_ok=True)

    def get_console_logs(self) -> list[dict[str, Any]]:
        """There is no browser console."""
        return []

    def get_header_roles(self, site_url: str | None = None) -> dict[str, dict[str, str]]:
        """Header roles are learned from browser captures only."""
        return {}

    def get_header_role_origins(self, site_url: str | None = None) -> dict[str, str]:
        """Header roles are learned from browser captures only."""
        return {}

    def request_count(self) -> int:
        """Return how many requests the capture has recorded."""
        with self._lock:
            return self._count
