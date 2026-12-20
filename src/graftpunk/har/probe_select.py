"""Which recorded requests ``gp observe probe`` replays without the session.

:func:`select` reads a run's digest and its parsed HAR and returns a
:class:`ProbePlan`: the rows it may send logged out, each with the only headers
and body it may carry, and every other row with the reason it is not sent. A
request that could change state or carry a credential (a mutation, a non-GET,
a logout, an action path, a recorded secret or a token in its URL) never gets
into the plan. Pure: it sends nothing and imports nothing from ``observe/`` or
``devtools/`` (logged-out probe spec, 2026-11-27).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Sequence, Set
from dataclasses import dataclass
from typing import Final
from urllib.parse import parse_qsl, unquote, urlsplit

from graftpunk.har.digest import Endpoint, RunDigest, entry_operations, primary_scope_root
from graftpunk.har.graphql import UNPARSED, document_definitions
from graftpunk.har.logged_out import LoggedInRecording, NotProbedReason
from graftpunk.har.naming import normalize_media_type
from graftpunk.har.parser import HAREntry
from graftpunk.har.paths import (
    authority_problem,
    host_in_scope,
    is_auth_path,
    is_logout_path,
    normal_host,
)

__all__ = [
    "UNSAFE_SEGMENTS",
    "MissingUserAgentError",
    "ProbeItem",
    "ProbePlan",
    "Skip",
    "describe_plan",
    "looks_like_jwt",
    "select",
]

UNSAFE_SEGMENTS: Final = frozenset(
    {
        "unsubscribe",
        "confirm",
        "verify",
        "activate",
        "delete",
        "remove",
        "cancel",
        "approve",
        "reset",
    }
)
"""Path segments, compared casefolded, that name an action a GET can take."""

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{2,}\.eyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]*")
_SENT_HEADERS = ("User-Agent", "Accept", "Accept-Language")
_JSON_BODY = ("Content-Type", "application/json")
_WARNING = (
    "These requests go to the live site from this machine.",
    "No cookies or credentials are sent.",
    "URLs and GraphQL variables are sent as recorded and may hold account ids.",
    "The site may log them or rate-limit this address.",
)


class MissingUserAgentError(ValueError):
    """A row the probe would send has no recorded ``User-Agent``."""

    def __init__(self, endpoint_key: str) -> None:
        super().__init__(
            f"{endpoint_key}: the recording holds no User-Agent header for it, and the probe "
            "sends none of its own; record the run again"
        )


@dataclass(frozen=True)
class ProbeItem:
    """One request the probe sends: the recorded URL, the only headers it carries,
    and the recorded GraphQL body (None on a GET)."""

    recording: LoggedInRecording
    url: str
    headers: tuple[tuple[str, str], ...]
    body: str | None


@dataclass(frozen=True)
class Skip:
    """A row the probe does not send, and why."""

    recording: LoggedInRecording
    reason: NotProbedReason


@dataclass(frozen=True)
class ProbePlan:
    """What a probe of one run sends, and what it skips. *scope_root* is part of
    the plan, so ``send`` judges a redirect by the plan alone."""

    host: str
    items: tuple[ProbeItem, ...]
    skipped: tuple[Skip, ...]
    scope_root: str

    def in_scope(self, host: str) -> bool:
        return host_in_scope(host, self.scope_root)


def looks_like_jwt(text: str) -> bool:
    """True when *text* is shaped as a JSON Web Token (header and payload both
    base64url JSON objects)."""
    return _JWT_RE.fullmatch(text) is not None


def _header(entry: HAREntry, name: str) -> str | None:
    folded = name.casefold()
    return next(
        (
            value
            for key, value in entry.request.headers.items()
            if key.casefold() == folded and value
        ),
        None,
    )


def _recording(row: Endpoint, entry: HAREntry | None) -> LoggedInRecording:
    if entry is None:
        return LoggedInRecording(
            endpoint_key=row.key,
            entry_index=None,
            method="/".join(row.methods),
            graphql=bool(row.operation),
            media_type=normalize_media_type(row.content_type),
            body=None,
            body_size=0,
        )
    body = entry.response.body
    size = entry.response.body_size
    return LoggedInRecording(
        endpoint_key=row.key,
        entry_index=row.fixture_entry_index,
        method=entry.request.method.upper(),
        graphql=bool(row.operation),
        media_type=normalize_media_type(entry.response.content_type or ""),
        body=body,
        body_size=size if size > 0 else len((body or "").encode("utf-8")),
    )


def _segments(path: str) -> list[str]:
    return [unquote(segment) for segment in path.split("/") if segment]


def _url_values(url: str) -> Iterator[str]:
    """Each percent-decoded path segment of *url* without its ``;params``, the
    value of each of those, and each query value."""
    parts = urlsplit(url)
    for segment in _segments(parts.path):
        name, *params = segment.split(";")
        yield name
        yield from (param.partition("=")[2] for param in params)
    yield from (value for _, value in parse_qsl(parts.query, keep_blank_values=True))


def _not_a_query(documents: Iterable[str]) -> bool:
    return any(
        kind != "query" and kind != "fragment"
        for document in documents
        if (definitions := document_definitions(document)) != UNPARSED
        for _, kind in definitions
    )


def _graphql_reason(entry: HAREntry) -> NotProbedReason | None:
    operations = entry_operations(entry)
    if any(operation.document is None for operation in operations):
        return "persisted_query"
    documents = [operation.document for operation in operations if operation.document is not None]
    # A body the digest keyed by an operation that no longer reads as one cannot
    # be shown to be a query.
    if not documents or any(document_definitions(d) == UNPARSED for d in documents):
        return "unparsed_document"
    return "not_a_query" if _not_a_query(documents) else None


def _action_names(path: str) -> Iterator[str]:
    """Each segment of the percent-decoded *path* (an encoded ``/`` splits too),
    casefolded and without its ``;params``, as written and with a trailing
    ``.ext`` removed."""
    for segment in unquote(path).split("/"):
        name = segment.split(";")[0].casefold()
        yield name
        yield name.rpartition(".")[0] if "." in name else name


def _persisted_extensions(text: str) -> bool:
    try:
        extensions = json.loads(text)
    except ValueError:
        return False
    return isinstance(extensions, dict) and "persistedQuery" in extensions


def _get_graphql_reason(path: str, query: str) -> NotProbedReason | None:
    params = parse_qsl(query, keep_blank_values=True)
    documents = [value for name, value in params if name == "query"]
    parsed = [d for d in documents if document_definitions(d) != UNPARSED]
    if _not_a_query(parsed):
        return "not_a_query"
    if not parsed and any(
        name == "extensions" and _persisted_extensions(value) for name, value in params
    ):
        return "persisted_query"
    # On any other path a query parameter is a search term, not a document.
    if len(parsed) < len(documents) and "graphql" in path.casefold():
        return "unparsed_document"
    return None


def _get_reason(row: Endpoint, url: str) -> NotProbedReason | None:
    parts = urlsplit(url)
    # A percent-encoded spelling of a login or logout path reaches the same handler.
    paths = (parts.path, unquote(parts.path))
    if any(is_auth_path(path) for path in paths):
        return "auth_url"
    if any(is_logout_path(path) for path in paths):
        return "logout_url"
    if row.login_flow:
        return "login_flow"
    if any(name in UNSAFE_SEGMENTS for name in _action_names(parts.path)):
        return "unsafe_segment"
    return _get_graphql_reason(parts.path, parts.query)


def _reason(
    row: Endpoint, entry: HAREntry, scope_root: str, secrets: Set[str]
) -> NotProbedReason | None:
    url = entry.request.url
    parts = urlsplit(url)
    # The recorded URL is what is sent, so its host is checked as well as the row's.
    if not host_in_scope(row.host, scope_root) or not host_in_scope(
        normal_host(parts.scheme, parts.netloc), scope_root
    ):
        return "off_scope_host"
    # send refuses the same URLs, so --dry-run lists exactly what is sent.
    problem = authority_problem(url)
    if problem == "host_mismatch":
        return "off_scope_host"
    if problem == "userinfo":
        return "secret_value"
    method = entry.request.method.upper()
    if row.operation and method == "POST":
        reason = _graphql_reason(entry)
    elif method != "GET":
        reason = "method"
    else:
        reason = _get_reason(row, url)
    if reason is not None:
        return reason
    values = list(_url_values(url))
    if any(value in secrets for value in values):
        return "secret_value"
    if any(looks_like_jwt(value) for value in values):
        return "jwt"
    return None


def _item(recording: LoggedInRecording, row: Endpoint, entry: HAREntry) -> ProbeItem:
    if _header(entry, "User-Agent") is None:
        raise MissingUserAgentError(row.key)
    headers = [(name, value) for name in _SENT_HEADERS if (value := _header(entry, name))]
    graphql = bool(row.operation)
    if graphql:
        headers.append(_JSON_BODY)
    return ProbeItem(
        recording=recording,
        url=entry.request.url,
        headers=tuple(headers),
        body=entry.request.post_data if graphql else None,
    )


def select(
    digest: RunDigest, har: Sequence[HAREntry], secret_values: Set[str], *, limit: int = 50
) -> ProbePlan:
    """The plan for probing the run *digest* reads, from its parsed entries *har*
    and the recorded *secret_values* (``devtools.probe_secrets.secret_values``).

    Each row but a family row, in recording order (a row with no recording last),
    is sent or skipped by the first rule that applies; the first *limit* rows
    that pass every rule are sent and the rest are ``over_limit`` skips.

    Raises:
        MissingUserAgentError: A row that would be sent has no recorded
            ``User-Agent``.
        ValueError: *limit* is negative.
    """
    if limit < 0:
        raise ValueError(f"limit must be 0 or more, not {limit}")
    scope_root = primary_scope_root(digest)
    rows = sorted(
        (row for row in digest.endpoints if not row.family_members),
        key=lambda row: (row.fixture_entry_index is None, row.fixture_entry_index or 0),
    )
    items: list[ProbeItem] = []
    skipped: list[Skip] = []
    for row in rows:
        index = row.fixture_entry_index
        entry = har[index] if index is not None and 0 <= index < len(har) else None
        recording = _recording(row, entry)
        if entry is None:
            skipped.append(Skip(recording=recording, reason="no_recording"))
            continue
        reason = _reason(row, entry, scope_root, secret_values)
        if reason is None and len(items) >= limit:
            reason = "over_limit"
        if reason is not None:
            skipped.append(Skip(recording=recording, reason=reason))
            continue
        items.append(_item(recording, row, entry))
    return ProbePlan(
        host=digest.primary_host,
        items=tuple(items),
        skipped=tuple(skipped),
        scope_root=scope_root,
    )


def describe_plan(plan: ProbePlan) -> list[str]:
    """The lines ``--dry-run`` and the confirmation prompt print: the host, each
    request by its endpoint key, each skip with its reason, and what sending
    means. No URL, header value, or body."""
    return [
        f"host: {plan.host}",
        f"requests: {len(plan.items)}, one at a time",
        *(f"  {item.recording.endpoint_key}" for item in plan.items),
        f"skipped: {len(plan.skipped)}",
        *(f"  {skip.recording.endpoint_key}: {skip.reason}" for skip in plan.skipped),
        *_WARNING,
    ]
