"""Which recorded requests ``gp observe probe`` replays without the session.

:func:`select` reads a run's digest and its parsed HAR and returns a
:class:`ProbePlan`: the rows it may send logged out, each with the only headers
and body it may carry, and every other row with the reason it is not sent. A
request that could change state or carry a credential (a mutation, a non-GET,
a logout, an action word, or a credential's name, a recorded secret or a token in
its URL or its GraphQL body) never gets into the plan;
:mod:`graftpunk.har.probe_url` judges the URL and the body. The recording it judges
is the one it sends, which is also the one the answer is compared with
(:func:`_candidates`). Pure: it sends nothing and imports nothing from ``observe/`` or
``devtools/`` (logged-out probe spec, 2026-11-27).
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

from graftpunk.client_headers import REQUEST_STATE_HEADERS
from graftpunk.har.digest import (
    Endpoint,
    RunDigest,
    entry_operations,
    header_spellings,
    is_custom_header,
    is_static_entry,
    primary_scope_root,
)
from graftpunk.har.graphql import UNPARSED, GraphQLOperation, document_definitions
from graftpunk.har.logged_out import LoggedInRecording, NotProbedReason, endpoint_label
from graftpunk.har.naming import declared_media_type
from graftpunk.har.parser import HAREntry
from graftpunk.har.paths import (
    authority_problem,
    host_in_scope,
    normal_host,
    printable_name,
)
from graftpunk.har.probe_url import (
    body_reason,
    decoded_forms,
    graphql_reason,
    holds_a_credential,
    holds_a_jwt,
    is_auth_url,
    is_logout_name,
    is_logout_url,
    is_the_logout,
    names_an_action,
    not_a_query,
    secret_forms,
)

__all__ = [
    "MissingUserAgentError",
    "ProbeItem",
    "ProbePlan",
    "Skip",
    "describe_plan",
    "describe_request",
    "select",
]

_SENT_HEADERS = ("User-Agent", "Accept", "Accept-Language")
# No doubt about a refusal, though the digest counts most of them as custom: the session
# itself, and what the browser adds for a request's state, for a setting of its user's, or
# as a hint about its device and connection.
_NOT_COUNTED_AS_WITHHELD = REQUEST_STATE_HEADERS | {
    *("authorization", "proxy-authorization"),
    *("dnt", "sec-gpc", "save-data"),
    *("dpr", "device-memory", "downlink", "ect", "rtt", "viewport-width", "width"),
    *("te", "service-worker", "service-worker-navigation-preload"),
    *("x-client-data", "available-dictionary"),
}
_MAX_SHOWN_PARAMETERS = 5
_PLAIN_WORD_RE = re.compile(r"[A-Za-z]+(?:[_-][A-Za-z]+)*")
_HIDDEN = "{hidden}"
# A shorter secret is in ordinary words by chance, and hiding those hides the plan.
_MIN_HIDDEN_SECRET = 4
_JSON_BODY = ("Content-Type", "application/json")
_WARNING = (
    "These requests go to the live site from this machine.",
    "No cookies or credential headers are sent.",
    "URLs and GraphQL bodies are sent as recorded and may hold account ids.",
    "A redirect within the site is followed.",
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
    the plan, so ``send`` judges a redirect by the plan alone. *hidden* holds the
    recorded secrets no printed line may show."""

    host: str
    items: tuple[ProbeItem, ...]
    skipped: tuple[Skip, ...]
    scope_root: str
    hidden: frozenset[str] = field(default=frozenset(), repr=False)

    def in_scope(self, host: str) -> bool:
        return host_in_scope(host, self.scope_root)


@dataclass(frozen=True)
class _Secrets:
    """Every form (:func:`~graftpunk.har.probe_url.secret_forms`) of each recorded
    secret, and of those that are passwords, which count whatever their length."""

    values: frozenset[str]
    passwords: frozenset[str]


def _forms_of(values: Set[str]) -> frozenset[str]:
    return frozenset(form for value in values for form in secret_forms(value))


def _host_of(url: str) -> str:
    parts = urlsplit(url)
    return normal_host(parts.scheme, parts.netloc)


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


def _is_known_query(operation: GraphQLOperation) -> bool:
    """True when *operation*'s document defines it as a query. Without a document that
    says so (a persisted one, say) it may be a mutation."""
    definitions = document_definitions(operation.document or "")
    return definitions != UNPARSED and (operation.name, "query") in definitions


def _is_logout(entry: HAREntry) -> bool:
    """True when *entry* ended the session: the logout itself by its URL, a DELETE on
    an auth path (``DELETE /api/session``), or a GraphQL mutation named for a logout.
    An image named for the logout button does not."""
    if is_static_entry(entry):
        return False
    parts = urlsplit(entry.request.url)
    return (
        is_the_logout(parts.path, parts.query)
        or (entry.request.method.upper() == "DELETE" and is_auth_url(parts.path))
        or any(
            is_logout_name(operation.name) and not _is_known_query(operation)
            for operation in entry_operations(entry)
        )
    )


def _logged_in_part(digest: RunDigest, har: Sequence[HAREntry], scope_root: str) -> set[int]:
    """The indices of *har* recorded with a live session, as far as the run shows.

    Where the digest knows the login: what follows an accepted login post, up to the
    next logout. A refused one (the user marked it failed, or it answered 400 or more)
    changes nothing, so a wrong password typed later does not end the session.
    Otherwise: everything before the first logout."""
    posts = {
        observation.entry_index
        for observation in digest.login
        if observation.kind == "credential_post" and observation.login_flow
    } - {None}
    logged_in: set[int] = set()
    live = not posts
    for index, entry in enumerate(har):
        if index in posts:
            refused = entry.request.user_marked_failed or entry.response.status >= 400
            live = live or not refused
            continue
        try:
            in_scope = host_in_scope(_host_of(entry.request.url), scope_root)
        except ValueError:  # the digest leaves out a URL that does not parse too
            continue
        if in_scope and _is_logout(entry):
            live = False
        elif live:
            logged_in.add(index)
    return logged_in


def _candidates(
    row: Endpoint, har: Sequence[HAREntry], logged_in: Set[int]
) -> tuple[list[HAREntry], bool]:
    """The recordings of *row* that may be sent, the preferred one first, and whether
    they are baselines: those that answered 2xx in the *logged_in* part of the run,
    from the last to the first, the ones recorded with a body before the others; else
    one recording alone, the row's fixture recording when it can be, which shows no
    logged-in answer. Empty for a row with no fixture recording.

    A row holds one template of every host of the site, and is named by one of them.
    Only the recordings of that host describe it: another's may be another service."""
    fixture = row.fixture_entry_index
    if fixture is None or not 0 <= fixture < len(har):
        return [], False
    own = [
        index
        for index in row.recording_indices
        if index < len(har) and _host_of(har[index].request.url) == row.host
    ]
    answered = [
        har[index]
        for index in reversed(own)
        if index in logged_in and 200 <= har[index].response.status < 300
    ]
    if not answered:
        alone = [fixture] if fixture in own else own[:1]
        return [har[index] for index in alone], False
    return sorted(answered, key=lambda entry: not entry.response.body), True


def _withheld(entry: HAREntry, spellings: Mapping[str, str]) -> tuple[tuple[str, ...], int]:
    """The custom headers *entry* sent, which the probe never sends: their names as the
    digest prints them, and how many have a name it does not print.
    ``X-Requested-With`` counts though the digest calls it standard: sites refuse a
    request without it. ``Referer`` and ``Origin`` do not: a browser sends them on nearly
    every request, so they would put every refusal in doubt."""
    names: set[str] = set()
    unnamed: set[str] = set()
    for name in entry.request.headers:
        lowered = name.lower()
        if lowered == "x-requested-with":
            names.add(name)
        elif lowered in _NOT_COUNTED_AS_WITHHELD or not is_custom_header(name):
            continue
        elif lowered in spellings:
            names.add(spellings[lowered])
        else:
            unnamed.add(lowered)
    return tuple(sorted(names)), len(unnamed)


def _recording(
    row: Endpoint, entry: HAREntry | None, spellings: Mapping[str, str], *, baseline: bool
) -> LoggedInRecording:
    withheld, unnamed = _withheld(entry, spellings) if entry is not None else ((), 0)
    if entry is None or not baseline:
        return LoggedInRecording(
            endpoint_key=row.key,
            entry_index=row.fixture_entry_index,
            method="/".join(row.methods) if entry is None else entry.request.method.upper(),
            graphql=bool(row.operation),
            status=None,
            media_type="",
            body=None,
            body_size=0,
            host=row.host,
            withheld_headers=withheld,
            withheld_unnamed=unnamed,
        )
    body = entry.response.body
    size = entry.response.body_size
    return LoggedInRecording(
        endpoint_key=row.key,
        entry_index=row.fixture_entry_index,
        method=entry.request.method.upper(),
        graphql=bool(row.operation),
        status=entry.response.status,
        media_type=declared_media_type(entry.response.content_type or ""),
        body=body,
        body_size=size if size > 0 else len((body or "").encode("utf-8")),
        host=row.host,
        withheld_headers=withheld,
        withheld_unnamed=unnamed,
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
    return "not_a_query" if not_a_query(documents) else None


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


def _content_reason(
    row: Endpoint, entry: HAREntry, secrets: _Secrets, *, graphql_post: bool
) -> NotProbedReason | None:
    """Why *entry*'s URL, or its body when it is a GraphQL POST, may not be sent."""
    parts = urlsplit(entry.request.url)
    path, query = parts.path, parts.query
    if is_auth_url(path):
        return "auth_url"
    if is_logout_url(path, query):
        return "logout_url"
    if row.login_flow:
        return "login_flow"
    if names_an_action(path, ""):
        return "unsafe_segment"
    if graphql_post and (reason := _graphql_reason(entry)):
        return reason
    if reason := graphql_reason(path, query, method=entry.request.method.upper()):
        return reason
    if names_an_action("", query):
        return "unsafe_segment"
    if holds_a_credential(path, query, secrets.values, secrets.passwords):
        return "secret_value"
    if graphql_post and (
        reason := body_reason(entry.request.post_data or "", secrets.values, secrets.passwords)
    ):
        return reason
    return "jwt" if holds_a_jwt(path, query) else None


def _reason(
    row: Endpoint, entry: HAREntry, scope_root: str, secrets: _Secrets
) -> NotProbedReason | None:
    """Why *entry* is not sent, or None."""
    url = entry.request.url
    if not host_in_scope(row.host, scope_root):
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
    return _content_reason(row, entry, secrets, graphql_post=graphql_post)


def _chosen(
    row: Endpoint, candidates: Sequence[HAREntry], scope_root: str, secrets: _Secrets
) -> tuple[HAREntry, NotProbedReason | None]:
    """The first of *candidates* that passes every rule and was recorded with a
    ``User-Agent``, else the first that passes, else the first of all and the reason it
    is not sent. No recording after the chosen one is judged: a row may have thousands."""
    passed = (entry for entry in candidates if _reason(row, entry, scope_root, secrets) is None)
    first = next(passed, None)
    if first is None:
        return candidates[0], _reason(row, candidates[0], scope_root, secrets)
    with_agent = (
        entry
        for entry in itertools.chain((first,), passed)
        if _header(entry, "User-Agent") is not None
    )
    return next(with_agent, first), None


def _item(
    recording: LoggedInRecording, row: Endpoint, entry: HAREntry, hidden: Set[str]
) -> ProbeItem:
    if _header(entry, "User-Agent") is None:
        raise MissingUserAgentError(_shown_key(hidden, row.key))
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
    digest: RunDigest,
    har: Sequence[HAREntry],
    secret_values: Set[str],
    *,
    passwords: Set[str] = frozenset(),
    limit: int = 50,
) -> ProbePlan:
    """The plan for probing the run *digest* reads, from its parsed entries *har*, the
    recorded *secret_values*, and those of them that are *passwords*
    (``devtools.probe_secrets``).

    Each row but a family row, in the order of their fixture recordings (a row with
    none last), is sent as the first of its :func:`_candidates` that passes every rule
    and has a ``User-Agent``. When none passes, it is skipped by the first rule that
    applies to the preferred one. The first *limit* rows that pass are sent and the
    rest are ``over_limit`` skips.

    Raises:
        MissingUserAgentError: No recording of a row that would be sent both
            passes the rules and has a ``User-Agent``.
        ValueError: *limit* is negative.
    """
    if limit < 0:
        raise ValueError(f"limit must be 0 or more, not {limit}")
    scope_root = primary_scope_root(digest)
    secrets = _Secrets(_forms_of(secret_values | passwords), _forms_of(passwords))
    hidden = frozenset(
        form.casefold() for form in secrets.values if len(form) >= _MIN_HIDDEN_SECRET
    )
    rows = sorted(
        (row for row in digest.endpoints if not row.family_members),
        key=lambda row: (row.fixture_entry_index is None, row.fixture_entry_index or 0),
    )
    logged_in = _logged_in_part(digest, har, scope_root)
    spellings = header_spellings(digest)
    items: list[ProbeItem] = []
    skipped: list[Skip] = []
    for row in rows:
        candidates, baseline = _candidates(row, har, logged_in)
        if not candidates:
            recording = _recording(row, None, spellings, baseline=False)
            skipped.append(Skip(recording=recording, reason="no_recording", host=row.host))
            continue
        entry, reason = _chosen(row, candidates, scope_root, secrets)
        recording = _recording(row, entry, spellings, baseline=baseline)
        if reason is None and len(items) >= limit:
            reason = "over_limit"
        if reason is not None:
            skipped.append(Skip(recording=recording, reason=reason, host=row.host))
            continue
        items.append(_item(recording, row, entry, hidden))
    return ProbePlan(
        host=digest.primary_host,
        items=tuple(items),
        skipped=tuple(skipped),
        scope_root=scope_root,
        hidden=hidden,
    )


def _is_hidden(hidden: Set[str], text: str) -> bool:
    """True when *text*, in any decoding and letter case, holds one of *hidden*."""
    return any(secret in form.casefold() for form in decoded_forms(text) for secret in hidden)


def _shown_key(hidden: Set[str], endpoint_key: str) -> str:
    """*endpoint_key* with ``{hidden}`` for each path segment, and for an operation's
    name, that holds a recorded secret."""
    method, _, rest = endpoint_key.partition(" ")
    path, _, operation = rest.partition(" (")
    path = "/".join(_HIDDEN if _is_hidden(hidden, part) else part for part in path.split("/"))
    if _is_hidden(hidden, path):  # one that holds a slash
        path = f"/{_HIDDEN}"
    if operation:
        operation = f" ({_HIDDEN})" if _is_hidden(hidden, operation[:-1]) else f" ({operation}"
    return f"{method} {path}{operation}"


def _label(plan: ProbePlan, recording: LoggedInRecording, host: str) -> str:
    """The endpoint key as it may be printed (:func:`_shown_key`), with *host* before
    its path when it is not the plan's."""
    key = _shown_key(plan.hidden, recording.endpoint_key)
    return endpoint_label(key, "" if host == plan.host else host)


def _shown_parameter(plan: ProbePlan, name: str, value: str) -> str:
    if _is_hidden(plan.hidden, name):
        return _HIDDEN
    if not (_PLAIN_WORD_RE.fullmatch(value) and printable_name(value)):
        return name
    return f"{name}={_HIDDEN if _is_hidden(plan.hidden, value) else value}"


def _shown_query(plan: ProbePlan, url: str) -> str:
    """What *url*'s query does, as ``(query: do=purge_account, uid)`` after a space, or
    empty: the names that may be printed, at most five, each with its value when that is
    a plain word, then how many parameters are left; a name or value that holds a
    recorded secret is ``{hidden}``. A path alone hides that a request is an action, and
    any other value may be the account's."""
    parameters = parse_qsl(urlsplit(url).query, keep_blank_values=True)
    shown = [
        _shown_parameter(plan, name, value) for name, value in parameters if printable_name(name)
    ][:_MAX_SHOWN_PARAMETERS]
    left = len(parameters) - len(shown)
    if left:
        shown.append(f"{left} more" if shown else f"{left} not shown")
    return f" (query: {', '.join(shown)})" if shown else ""


def describe_request(plan: ProbePlan, number: int, item: ProbeItem) -> str:
    """The line printed before *item*, the plan's *number*-th from 1, is sent:
    ``[2/4] GET /account``."""
    return f"[{number}/{len(plan.items)}] {_label(plan, item.recording, item.host)}"


def describe_plan(plan: ProbePlan) -> list[str]:
    """The lines ``--dry-run`` and the confirmation prompt print: every host
    requests go to, each request by its endpoint key and its query's parameters
    (:func:`_shown_query`), each skip with its reason, and what sending means. No whole URL,
    header value, or body, and no recorded password of 4 characters or more or other secret
    of 6 or more."""
    hosts = list(dict.fromkeys(item.host for item in plan.items)) or [plan.host]
    return [
        f"{'host' if len(hosts) == 1 else 'hosts'}: {', '.join(hosts)}",
        f"requests: {len(plan.items)}, one at a time",
        *(
            f"  {_label(plan, item.recording, item.host)}{_shown_query(plan, item.url)}"
            for item in plan.items
        ),
        f"skipped: {len(plan.skipped)}",
        *(f"  {_label(plan, s.recording, s.host)}: {s.reason}" for s in plan.skipped),
        *_WARNING,
    ]
