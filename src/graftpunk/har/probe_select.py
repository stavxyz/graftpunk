"""Which recorded requests ``gp observe probe`` replays without the session.

:func:`select` reads a run's digest and its parsed HAR and returns a
:class:`ProbePlan`: the rows it may send logged out, each with the only headers
and body it may carry, and every other row with the reason it is not sent. A
request that could change state or carry a credential (a mutation, a non-GET,
a logout, an action word, a credential's name, a recorded secret or a token in
its URL) never gets into the plan. The recording it judges is the one it sends,
which is also the one the answer is compared with (:func:`_replayed`). Pure: it
sends nothing and imports nothing from ``observe/`` or ``devtools/`` (logged-out
probe spec, 2026-11-27).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Sequence, Set
from dataclasses import dataclass
from typing import Final
from urllib.parse import parse_qsl, unquote, unquote_plus, urlsplit

from graftpunk.har.digest import (
    Endpoint,
    RunDigest,
    entry_operations,
    is_static_entry,
    names_a_credential,
    primary_scope_root,
)
from graftpunk.har.graphql import UNPARSED, document_definitions
from graftpunk.har.logged_out import LoggedInRecording, NotProbedReason
from graftpunk.har.naming import normalize_media_type
from graftpunk.har.parser import HAREntry
from graftpunk.har.paths import (
    authority_problem,
    bare_path,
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
    "describe_request",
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
"""The words, compared casefolded, that name an action a GET can take: one of them
among the words of a path segment, or of a query parameter's name or value, skips
the request."""

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{2,}\.eyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]*")
_CHUNK_RE = re.compile(r"[^\W_]+")
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_EXTENSION_RE = re.compile(r"(?<=[^/])\.[^/]*")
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

    @property
    def host(self) -> str:
        """The host the request goes to, as recorded."""
        return _host_of(self.url)


@dataclass(frozen=True)
class Skip:
    """A row the probe does not send, why, and the host it was recorded on."""

    recording: LoggedInRecording
    reason: NotProbedReason
    host: str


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


def _host_of(url: str) -> str:
    parts = urlsplit(url)
    return normal_host(parts.scheme, parts.netloc)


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


def _is_logout(entry: HAREntry) -> bool:
    """True when *entry* logs out: by its path, or by the name of a GraphQL
    operation it carries. An image named for the logout button does not."""
    if is_static_entry(entry):
        return False
    path = urlsplit(entry.request.url).path
    return any(is_logout_path(spelling) for spelling in _path_spellings(path)) or any(
        is_logout_path(f"/{operation.name}") for operation in entry_operations(entry)
    )


def _logged_in_part(digest: RunDigest, har: Sequence[HAREntry], scope_root: str) -> set[int]:
    """The indices of *har* recorded with a live session, as far as the run shows.

    Where the digest knows the login: what follows a login post, up to the next
    logout. Of several posts with no logout between them the last one counts, and
    when it failed (the user marked it, or it answered 400 or more) nothing after it
    is logged in. Otherwise: everything before the first logout."""
    posts = {
        observation.entry_index
        for observation in digest.login
        if observation.kind == "credential_post" and observation.login_flow
    } - {None}
    logged_in: set[int] = set()
    since_login: set[int] = set()
    live = not posts
    for index, entry in enumerate(har):
        if index in posts:
            since_login = set()
            live = not (entry.request.user_marked_failed or entry.response.status >= 400)
            continue
        try:
            in_scope = host_in_scope(_host_of(entry.request.url), scope_root)
        except ValueError:  # the digest leaves out a URL that does not parse too
            continue
        if in_scope and _is_logout(entry):
            logged_in |= since_login
            since_login = set()
            live = False
        elif live:
            since_login.add(index)
    return logged_in | since_login


def _replayed(
    row: Endpoint, har: Sequence[HAREntry], logged_in: Set[int]
) -> tuple[HAREntry | None, bool]:
    """The recording of *row* to send, and whether it is a baseline: the last one
    that answered 2xx in the *logged_in* part of the run, else the row's fixture
    recording, which shows no logged-in answer. None for a row with no fixture
    recording."""
    fixture = row.fixture_entry_index
    if fixture is None or not 0 <= fixture < len(har):
        return None, False
    answered = [
        index
        for index in row.recording_indices
        if index in logged_in and 200 <= har[index].response.status < 300
    ]
    return (har[answered[-1]], True) if answered else (har[fixture], False)


def _recording(row: Endpoint, entry: HAREntry | None, *, baseline: bool) -> LoggedInRecording:
    if entry is None or not baseline:
        return LoggedInRecording(
            endpoint_key=row.key,
            entry_index=None if entry is None else row.fixture_entry_index,
            method="/".join(row.methods) if entry is None else entry.request.method.upper(),
            graphql=bool(row.operation),
            status=None,
            media_type="",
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
        status=entry.response.status,
        media_type=normalize_media_type(entry.response.content_type or ""),
        body=body,
        body_size=size if size > 0 else len((body or "").encode("utf-8")),
    )


def _query_pieces(query: str) -> Iterator[str]:
    """Each raw ``name=value`` or bare ``name`` of *query*, split on ``&``, and
    split on ``;`` too when it holds one, which some servers read as ``&``."""
    yield from (piece for piece in query.split("&") if piece)
    if ";" in query:
        yield from (piece for piece in re.split("[&;]", query) if piece)


def _spellings(text: str) -> set[str]:
    """*text* as written and percent-decoded, each also without one pair of
    surrounding double quotes (a cookie value may be sent with them)."""
    forms = {text, unquote(text), unquote_plus(text)}
    forms |= {form[1:-1] for form in forms if len(form) > 2 and form[0] == form[-1] == '"'}
    return forms - {""}


def _url_pieces(path: str, query: str) -> Iterator[str]:
    """Each raw piece of a URL that could be a recorded value: a path segment,
    whole and split at an encoded ``/`` and at ``;``, a matrix parameter's value,
    and of the query each value, each bare name, and each whole piece (a bare
    base64 value ends in ``=``)."""
    for segment in path.split("/"):
        yield segment
        for part in re.split("[/;]", unquote(segment)):
            yield part
            yield part.partition("=")[2]
    for piece in _query_pieces(query):
        name, _, value = piece.partition("=")
        yield from (piece, name, value)


def _parameter_names(path: str, query: str) -> Iterator[str]:
    """The percent-decoded name of each query parameter and matrix parameter."""
    for piece in _query_pieces(query):
        yield unquote_plus(piece.partition("=")[0])
    for segment in unquote(path).split("/"):
        yield from (param.partition("=")[0] for param in segment.split(";")[1:])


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


def _names_an_action(text: str) -> bool:
    """True when a word of *text*, split on every character but letters and digits
    and at each change of case, is in :data:`UNSAFE_SEGMENTS`. A file extension is
    a word of its own, so ``delete.json`` and ``items.delete`` both name one."""
    return any(
        word.casefold() in UNSAFE_SEGMENTS
        for chunk in _CHUNK_RE.findall(text)
        for word in (chunk, *_WORD_RE.findall(chunk))
    )


def _query_names_an_action(query: str) -> bool:
    """True when a parameter's name or value does (``?action=delete``, ``?delete=3``)."""
    return any(_names_an_action(unquote_plus(piece)) for piece in _query_pieces(query))


def _persisted_extensions(text: str) -> bool:
    try:
        extensions = json.loads(text)
    except ValueError:
        return False
    return isinstance(extensions, dict) and "persistedQuery" in extensions


def _url_graphql_reason(path: str, query: str) -> NotProbedReason | None:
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


def _path_spellings(path: str) -> list[str]:
    """*path* and its plainer forms: an encoded spelling, a matrix parameter, or a
    file extension (``/logout.php``) does not change the handler a login or logout
    path reaches."""
    bare = [bare_path(spelling) for spelling in (path, unquote(path))]
    return [path, unquote(path), *bare, *(_EXTENSION_RE.sub("", p) for p in bare)]


def _path_reason(row: Endpoint, path: str) -> NotProbedReason | None:
    paths = _path_spellings(path)
    if any(is_auth_path(p) for p in paths):
        return "auth_url"
    if any(is_logout_path(p) for p in paths):
        return "logout_url"
    if row.login_flow:
        return "login_flow"
    return "unsafe_segment" if _names_an_action(unquote(path)) else None


def _secret_reason(path: str, query: str, secrets: Set[str]) -> NotProbedReason | None:
    if any(names_a_credential(name) for name in _parameter_names(path, query)):
        return "secret_value"
    spelled = {form for piece in _url_pieces(path, query) for form in _spellings(piece)}
    if not spelled.isdisjoint(secrets):
        return "secret_value"
    return "jwt" if any(looks_like_jwt(form) for form in spelled) else None


def _recorded_a_body(entry: HAREntry) -> bool:
    """True when the request sent a body, kept by the recorder or not."""
    request = entry.request
    return bool(
        request.post_data
        or request.post_data_file
        or request.post_data_omitted
        or request.post_data_binary
        or request.post_data_not_captured
    )


def _reason(
    row: Endpoint, entry: HAREntry, scope_root: str, secrets: Set[str]
) -> NotProbedReason | None:
    """Why *entry* is not sent, or None. *secrets* holds every spelling of each
    recorded secret."""
    url = entry.request.url
    parts = urlsplit(url)
    # The recorded URL is what is sent, so its host is checked as well as the row's.
    if not host_in_scope(row.host, scope_root) or not host_in_scope(_host_of(url), scope_root):
        return "off_scope_host"
    # send refuses the same URLs, so --dry-run lists exactly what is sent.
    problem = authority_problem(url)
    if problem == "host_mismatch":
        return "off_scope_host"
    if problem == "userinfo":
        return "secret_value"
    method = entry.request.method.upper()
    graphql_post = method == "POST" and bool(row.operation)
    # A GET's body is never sent, and without it the request is not the recorded one.
    if not graphql_post and (method != "GET" or _recorded_a_body(entry)):
        return "method"
    reason = _path_reason(row, parts.path)
    if reason is None and graphql_post:
        reason = _graphql_reason(entry)
    if reason is None:
        reason = _url_graphql_reason(parts.path, parts.query)
    if reason is None and _query_names_an_action(parts.query):
        reason = "unsafe_segment"
    return reason or _secret_reason(parts.path, parts.query, secrets)


def _item(recording: LoggedInRecording, row: Endpoint, entry: HAREntry) -> ProbeItem:
    if _header(entry, "User-Agent") is None:
        raise MissingUserAgentError(row.key)
    headers = [(name, value) for name in _SENT_HEADERS if (value := _header(entry, name))]
    graphql_post = bool(row.operation) and recording.method == "POST"
    if graphql_post:
        headers.append(_JSON_BODY)
    return ProbeItem(
        recording=recording,
        url=entry.request.url,
        headers=tuple(headers),
        body=entry.request.post_data if graphql_post else None,
    )


def select(
    digest: RunDigest, har: Sequence[HAREntry], secret_values: Set[str], *, limit: int = 50
) -> ProbePlan:
    """The plan for probing the run *digest* reads, from its parsed entries *har*
    and the recorded *secret_values* (``devtools.probe_secrets.secret_values``).

    Each row but a family row, in the order of their fixture recordings (a row with
    none last), is sent or skipped by the first rule that applies to the recording
    that would be sent (:func:`_replayed`); the first *limit* rows that pass every
    rule are sent and the rest are ``over_limit`` skips.

    Raises:
        MissingUserAgentError: A row that would be sent has no recorded
            ``User-Agent``.
        ValueError: *limit* is negative.
    """
    if limit < 0:
        raise ValueError(f"limit must be 0 or more, not {limit}")
    scope_root = primary_scope_root(digest)
    secrets = {form for value in secret_values for form in _spellings(value)}
    rows = sorted(
        (row for row in digest.endpoints if not row.family_members),
        key=lambda row: (row.fixture_entry_index is None, row.fixture_entry_index or 0),
    )
    logged_in = _logged_in_part(digest, har, scope_root)
    items: list[ProbeItem] = []
    skipped: list[Skip] = []
    for row in rows:
        entry, baseline = _replayed(row, har, logged_in)
        recording = _recording(row, entry, baseline=baseline)
        if entry is None:
            skipped.append(Skip(recording=recording, reason="no_recording", host=row.host))
            continue
        reason = _reason(row, entry, scope_root, secrets)
        if reason is None and len(items) >= limit:
            reason = "over_limit"
        if reason is not None:
            skipped.append(
                Skip(recording=recording, reason=reason, host=_host_of(entry.request.url))
            )
            continue
        items.append(_item(recording, row, entry))
    return ProbePlan(
        host=digest.primary_host,
        items=tuple(items),
        skipped=tuple(skipped),
        scope_root=scope_root,
    )


def _label(plan: ProbePlan, recording: LoggedInRecording, host: str) -> str:
    """The endpoint key, with *host* before its path when it is not the plan's."""
    if host == plan.host:
        return recording.endpoint_key
    method, _, rest = recording.endpoint_key.partition(" ")
    return f"{method} {host}{rest}"


def describe_request(plan: ProbePlan, number: int, item: ProbeItem) -> str:
    """The line printed before *item*, the plan's *number*-th from 1, is sent:
    ``[2/4] GET /account``."""
    return f"[{number}/{len(plan.items)}] {_label(plan, item.recording, item.host)}"


def describe_plan(plan: ProbePlan) -> list[str]:
    """The lines ``--dry-run`` and the confirmation prompt print: every host
    requests go to, each request by its endpoint key, each skip with its reason,
    and what sending means. No URL, header value, or body."""
    hosts = list(dict.fromkeys(item.host for item in plan.items)) or [plan.host]
    return [
        f"{'host' if len(hosts) == 1 else 'hosts'}: {', '.join(hosts)}",
        f"requests: {len(plan.items)}, one at a time",
        *(f"  {_label(plan, item.recording, item.host)}" for item in plan.items),
        f"skipped: {len(plan.skipped)}",
        *(f"  {_label(plan, s.recording, s.host)}: {s.reason}" for s in plan.skipped),
        *_WARNING,
    ]
