"""The request headers a recording holds that a replayed header profile never sends:
the HTTP client or the transport supplies them, or they belong to one request. A
command stub leaves out only the first kind and the trace ids.

Its own module, importing nothing, so the digest, the scaffold, gp observe's
header profiles and ``GraftpunkSession`` all read one rule without the session
importing ``graftpunk.har``.
"""

from __future__ import annotations

__all__ = [
    "CLIENT_SET_HEADERS",
    "REQUEST_STATE_HEADERS",
    "TRACE_HEADERS",
    "client_sets_header",
    "is_library_default",
]

# GraftpunkSession's HTTP client sends Host, Connection, Accept-Encoding and
# Content-Length on its own (read off the wire of a GET, a json= POST and a data=
# POST), and Priority is an HTTP/2 transport signal. A browser's Accept-Encoding
# can offer an encoding the client cannot decode (Chrome offers zstd, which
# urllib3 decodes only with zstandard installed). Pseudo-headers (":authority",
# ":method", ...) are matched by their leading colon in client_sets_header.
CLIENT_SET_HEADERS: frozenset[str] = frozenset(
    {"host", "connection", "accept-encoding", "content-length", "priority"}
)

# The trace ids a page's monitoring script gives each request (W3C Trace Context and
# Baggage, and Sentry's own): a recorded one names a request that is over.
TRACE_HEADERS: frozenset[str] = frozenset({"traceparent", "tracestate", "baggage", "sentry-trace"})

# What belongs to one request, so is never replayed: the trace ids, the conditional and
# range headers of a cached or partial load, and the marks of a prefetch. Chrome's network
# stack adds the last three kinds, but a site's own code can send If-Match or Range too,
# so the digest still names those, and only TRACE_HEADERS are left out of it.
REQUEST_STATE_HEADERS: frozenset[str] = TRACE_HEADERS | frozenset(
    {
        "if-none-match",
        "if-modified-since",
        "if-match",
        "if-unmodified-since",
        "if-range",
        "range",
        "sec-purpose",
        "purpose",
    }
)


# What a browser adds for a setting of its user's, or as a hint about its device and
# connection (the hints without a Sec-CH- prefix).
BROWSER_SETTING_HEADERS: frozenset[str] = frozenset(
    {
        *("dnt", "sec-gpc", "save-data"),
        *("dpr", "device-memory", "downlink", "ect", "rtt", "viewport-width", "width"),
    }
)

# What a captured header role keeps when an API session is saved (#427): headers
# that say which browser it is and what kind of request it makes. A list of what
# to keep, because a site can give the header that holds its sign-in any name.
_BROWSER_DESCRIPTION_HEADERS: frozenset[str] = BROWSER_SETTING_HEADERS | {
    *("accept", "accept-language", "user-agent"),
    *("upgrade-insecure-requests", "x-requested-with"),
}


def describes_the_browser(name: str) -> bool:
    """Whether header *name* describes the browser or the kind of request, and so
    cannot belong to one sign-in as ``Authorization`` or a CSRF header can."""
    lower = name.lower()
    return lower in _BROWSER_DESCRIPTION_HEADERS or lower.startswith(("sec-ch-", "sec-fetch-"))


def client_sets_header(name: str) -> bool:
    """Whether request header *name* is one the HTTP client or the transport
    supplies: an HTTP/2 pseudo-header (a name starting with ``:``) or one of
    :data:`CLIENT_SET_HEADERS`, compared without regard to case."""
    lowered = name.strip().lower()
    return lowered.startswith(":") or lowered in CLIENT_SET_HEADERS


# What ``requests.utils.default_headers()`` holds apart from the two client-set
# names (Accept-Encoding and Connection, whose value varies with the installed
# decoders and the Python version): Accept is the same in every release, and
# User-Agent names the release, so it is matched by prefix.
_LIBRARY_DEFAULT_USER_AGENT_PREFIX = "python-requests/"
_LIBRARY_DEFAULT_ACCEPT = "*/*"


def is_library_default(name: str, value: str) -> bool:
    """Whether the saved header *name*: *value* is a default of the HTTP library
    (of any ``requests`` release) rather than a value a browser or a plugin set.

    A session saved under one ``requests`` release and loaded under another
    carries the saving release's ``User-Agent: python-requests/<version>``, which
    equals no default of the running one, so equality with the running defaults
    cannot tell it from a captured value (#399, #52). A client-set header
    (:func:`client_sets_header`) is always the library's: its saved value is never
    restored.
    """
    if client_sets_header(name):
        return True
    if not isinstance(value, str):
        # A pickle can hold any object as a header value; none is a default.
        return False
    lowered = name.strip().lower()
    if lowered == "user-agent":
        return value.startswith(_LIBRARY_DEFAULT_USER_AGENT_PREFIX)
    return lowered == "accept" and value == _LIBRARY_DEFAULT_ACCEPT
