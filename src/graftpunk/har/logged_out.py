"""What an endpoint answers logged out, classified against its logged-in recording.

The vocabulary of ``gp observe probe`` (classes, login signal, not-probed
reasons, and the entry and response types) and the rules that read it:
:func:`classify`, :func:`entries_from`, :func:`run_facts`, :func:`runtime_raises`
and :func:`runtime_catches`. A leaf: it imports from graftpunk only
``har/model.py``, ``har/paths.py``, ``har/documents.py`` and ``contracts.py``,
so it names runtime exceptions by their class names (logged-out probe spec,
2026-11-27).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, get_args
from urllib.parse import urlsplit

from graftpunk.contracts import UnknownSchemaError, current_schema, refuse_unknown_schema
from graftpunk.har.documents import is_json_media_type, is_login_document, rejected_status
from graftpunk.har.model import RowRef, shape_of
from graftpunk.har.paths import (
    bare_path,
    idna_host,
    is_auth_path,
    normal_host,
    printable_name,
    template_path,
)

__all__ = [
    "EMPTIED_CHECKS",
    "GRAPHQL_ERROR_CHECK",
    "LOGGED_OUT_FILE",
    "NOT_PROBED_REASONS",
    "PROBE_CLASSES",
    "EmptiedCheck",
    "Ignored",
    "Location",
    "LoggedInRecording",
    "LoggedOut",
    "LoggedOutEntry",
    "LoggedOutSummary",
    "LoginSignal",
    "NotProbed",
    "NotProbedReason",
    "ProbeClass",
    "ProbeOutcome",
    "ProbeResponse",
    "RunFacts",
    "RuntimeCall",
    "RuntimeErrorName",
    "classify",
    "describe",
    "describe_summary",
    "emptied_names",
    "endpoint_label",
    "entries_from",
    "join",
    "listed",
    "may_be_for_a_header",
    "read_logged_out",
    "run_facts",
    "runtime_catches",
    "runtime_raises",
    "summarize",
    "to_json",
    "withheld_names",
]

ProbeClass = Literal[
    "rejected",
    "redirect_offsite",
    "login_page",
    "rate_limited",
    "not_found",
    "server_error",
    "graphql_error",
    "empty_data",
    "html_for_non_html",
    "same_as_logged_in",
    "other",
]
PROBE_CLASSES: tuple[ProbeClass, ...] = get_args(ProbeClass)

LoginSignal = Literal["login_form", "auth_path"]

NotProbedReason = Literal[
    "auth_url",
    "logout_url",
    "login_flow",
    "unsafe_segment",
    "not_a_query",
    "unparsed_document",
    "persisted_query",
    "method",
    "off_scope_host",
    "no_recording",
    "secret_value",
    "jwt",
    "over_limit",
    "rate_limited",
    "unreadable_answer",
    "request_failed",
]
NOT_PROBED_REASONS: tuple[NotProbedReason, ...] = get_args(NotProbedReason)

EmptiedCheck = Literal["empty", "null"]
"""How a check tells the first of an entry's emptied paths from a live answer:
``empty`` by its truth, ``null`` only by its being null or missing, since a live
session may answer ``0``, ``false`` or ``[]`` there."""
EMPTIED_CHECKS: tuple[EmptiedCheck, ...] = get_args(EmptiedCheck)

RuntimeCall = Literal["request_json", "request_text"]
RuntimeErrorName = Literal["SessionRejectedError", "UnexpectedResponseError"]

_HTML_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml"})
GRAPHQL_ERROR_CHECK: Final = (
    'if body.get("errors") and body.get("data") is None: raise SessionRejectedError(...)'
)
"""The check for a ``graphql_error`` answer, as a stub's note and the suggested
session check both word it."""

# The depth the emptied-path walk stops at, the spec's "depth 3".
_EMPTY_DATA_DEPTH = 3
_MAX_NAMES_SHOWN = 5


@dataclass(frozen=True)
class Location:
    """A redirect's ``Location``: scheme, host, and templated path, query dropped."""

    scheme: str
    host: str
    path: str


@dataclass(frozen=True)
class LoggedInRecording:
    """What the logged-in recording of one endpoint, its baseline, holds.
    *entry_index* identifies the endpoint (its row's fixture recording), and need
    not be the baseline's own. *status* is the baseline's, a 2xx, and None when the
    run holds no logged-in answer: the rest is then empty and no class that compares
    with it is given. *media_type* is as
    ``har.naming.declared_media_type`` spells it, empty when the answer named none, and
    *body* is the recorded response text, None when the recording has none. *host* is
    the one the request goes to, and *withheld_headers* names the custom headers, and
    ``X-Requested-With``, that the recording sent and the probe does not send;
    *withheld_unnamed* counts those whose name the digest prints nowhere."""

    endpoint_key: str
    entry_index: int | None
    method: str
    graphql: bool
    status: int | None
    media_type: str
    body: str | None
    body_size: int
    host: str = ""
    withheld_headers: tuple[str, ...] = ()
    withheld_unnamed: int = 0


@dataclass(frozen=True)
class ProbeResponse:
    """One logged-out answer. *first_location* is absolute or empty, and
    *media_type* is as ``har.naming.declared_media_type`` spells it, empty when the
    answer named none. *offsite_host* is set
    when the chain's next hop was refused and not requested: it is off scope, a
    host the two URL parsers read differently, or a URL carrying userinfo (in
    which case it names the in-scope host). *cut* is True when the probe stopped
    reading the body before its end, at its size cap or its deadline, so *text*
    and *body_length* are what arrived, and when it could not read or decode the
    body, which is then empty. *redirects* is how many redirects were followed, and
    *final_location* the last answer's own target, absolute, empty when it has none
    or was not read. *unfollowed* is True when the last answer is a redirect the probe
    did not follow though its host is the site's: past the limit, to an action, or from
    https to http."""

    first_status: int
    first_location: str
    final_status: int
    final_url: str
    media_type: str
    text: str
    body_length: int
    offsite_host: str = ""
    retry_after: bool = False
    headers_sent: tuple[str, ...] = ()
    proxy_used: bool = False
    cut: bool = False
    final_location: str = ""
    redirects: int = 0
    unfollowed: bool = False


@dataclass(frozen=True)
class NotProbed:
    """An endpoint the probe did not send, or whose request failed, and why. *error* is
    a failed request's exception type by name, never its text, which quotes the URL."""

    reason: NotProbedReason
    error: str = ""


ProbeOutcome = ProbeResponse | NotProbed


@dataclass(frozen=True)
class LoggedOutEntry:
    """One endpoint's logged-out record. Holds no body and no cookie or query value;
    of what the response headers said it keeps the media type and the scheme, host, and
    templated path of the first redirect (*location*) and of the last answer's own
    (*final_location*). *recorded_json* is True when the baseline's body parsed as
    JSON. *final_path* is the path of the URL that answered last, templated the same
    way. *holds_login_form* is True when the answer was a page with a password form,
    whatever its class: ``request_json`` reads such a page as a dead session's. *host*,
    *withheld_headers*, and *withheld_unnamed* are :class:`LoggedInRecording`'s; *cut*,
    *redirects*, and *unfollowed* are :class:`ProbeResponse`'s; and *error* is
    :class:`NotProbed`'s. Construction raises ``ValueError`` when the record's rules
    fail, so a hand-edited file that breaks one is refused by whoever reads it."""

    endpoint_key: str
    entry_index: int | None
    method: str
    graphql: bool
    recorded_size: int
    recorded_status: int | None = None
    recorded_media_type: str = ""
    recorded_json: bool = False
    host: str = ""
    withheld_headers: tuple[str, ...] = ()
    withheld_unnamed: int = 0
    probe_class: ProbeClass | None = None
    login_signal: LoginSignal | None = None
    not_probed: NotProbedReason | None = None
    error: str = ""
    first_status: int | None = None
    location: Location | None = None
    final_location: Location | None = None
    redirects: int = 0
    unfollowed: bool = False
    final_status: int | None = None
    final_path: str = ""
    media_type: str = ""
    holds_login_form: bool = False
    cut: bool = False
    body_length: int | None = None
    offsite_host: str = ""
    # Paths null, missing, or {} logged out (or [] where the recording held no list),
    # and apart from them the lists answered [], which a live session with nothing
    # in them answers too. emptied_count counts both, and the names not stored.
    # The path that tells most comes first, and emptied_check says how to check it:
    # None when no simple check tells it from a live answer.
    emptied_paths: tuple[str, ...] = ()
    emptied_check: EmptiedCheck | None = None
    emptied_lists: tuple[str, ...] = ()
    emptied_count: int = 0

    def __post_init__(self) -> None:
        if (self.probe_class is None) == (self.not_probed is None):
            raise ValueError("a logged-out entry holds exactly one of a class and a reason")
        if self.login_signal is not None and self.probe_class != "login_page":
            raise ValueError("a login signal belongs only to a login_page entry")
        if self.probe_class == "login_page" and self.login_signal is None:
            raise ValueError("a login_page entry needs a login signal")
        if self.unfollowed and self.probe_class != "other":
            raise ValueError("a redirect that was not followed is no page of any class")
        if self.error and (self.not_probed != "request_failed" or not self.error.isidentifier()):
            raise ValueError("an error is the type name of a failed request's exception")
        if self.withheld_unnamed < 0:
            raise ValueError("a count of withheld headers is 0 or more")
        if self.not_probed is not None and (
            self.first_status is not None
            or self.location is not None
            or self.final_location is not None
            or self.redirects
            or self.final_status is not None
            or self.final_path
            or self.media_type
            or self.holds_login_form
            or self.cut
            or self.body_length is not None
            or self.offsite_host
            or self.emptied_paths
            or self.emptied_check
            or self.emptied_lists
            or self.emptied_count
        ):
            raise ValueError("a not-probed entry holds no response facts")


@dataclass(frozen=True)
class RunFacts:
    """A run's two file-level facts: the header names sent and whether a proxy was used."""

    headers_sent: tuple[str, ...]
    proxy_used: bool


_MISSING = object()


class _Emptied(NamedTuple):
    path: tuple[str, ...]
    is_list: bool  # a list answered []
    check: EmptiedCheck | None
    kind: int  # what the recording held: an object 0, a string 1, a number or boolean 2, a list 3


def _emptied(path: tuple[str, ...], recorded: object, out: object) -> _Emptied:
    kinds = (dict, str, (int, float), list)
    kind = next(n for n, held in enumerate(kinds) if isinstance(recorded, held))
    gone = out is _MISSING or out is None
    # A live answer is a filled object or string here, but may be 0, false or [].
    check: EmptiedCheck | None = "empty" if kind < 2 else "null" if gone else None
    return _Emptied(path, kind == 3 and out == [], check, kind)


def _is_filled(value: object) -> bool:
    # logged in: a value counts when it is not null, "", [] or {}
    return value is not None and value != "" and value != [] and value != {}


def _is_emptied(value: object) -> bool:
    # logged out: the spec's list exactly
    return value is _MISSING or value is None or value == [] or value == {}


def _walk(
    recorded: object,
    out: object,
    path: tuple[str, ...],
    depth: int,
    emptied: list[_Emptied],
) -> bool:
    """Append each emptied path under *path*; return True when a path under it
    still holds a value logged out."""
    if not isinstance(recorded, dict) or depth >= _EMPTY_DATA_DEPTH:
        return False
    kept = False
    for key, value in recorded.items():
        if not _is_filled(value):
            continue
        child = out.get(key, _MISSING) if isinstance(out, dict) else _MISSING
        here = (*path, str(key))
        if _is_emptied(child):
            emptied.append(_emptied(here, value, child))
        elif isinstance(value, dict) and isinstance(child, dict) and depth + 1 < _EMPTY_DATA_DEPTH:
            kept = _walk(value, child, here, depth + 1, emptied) or kept
        else:
            kept = True
    return kept


def _loads(text: str | None) -> tuple[bool, object]:
    """``(True, value)`` when *text* parses as JSON, ``(False, None)`` otherwise."""
    if text is None:
        return False, None
    try:
        return True, json.loads(text)
    except (ValueError, RecursionError):
        return False, None


def _is_graphql_error(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    errors = value.get("errors")
    return isinstance(errors, list) and bool(errors) and value.get("data") is None


def _location(first_location: str) -> Location | None:
    if not first_location:
        return None
    parts = urlsplit(first_location)
    return Location(
        parts.scheme, normal_host(parts.scheme, parts.netloc), template_path(parts.path)[0]
    )


def _status_class(response: ProbeResponse) -> ProbeClass | None:
    status = response.final_status
    if status == 429 or (status == 503 and response.retry_after):
        return "rate_limited"
    if status == 404:
        return "not_found"
    if status >= 500:
        return "server_error"
    return None


def _same_shape(one: object, other: object) -> bool:
    try:
        shapes = [shape_of(value, max_keys=None, max_depth=None) for value in (one, other)]
        return shapes[0] == shapes[1]
    except RecursionError:
        # JSON the parser reads can be nested too deep to compare: nothing is claimed.
        return False


def _json_class(text: str, recorded: LoggedInRecording) -> tuple[ProbeClass, list[_Emptied]]:
    """The class of a JSON answer, and the emptied paths when it is ``empty_data``."""
    parsed, out = _loads(text)
    if not parsed:
        return "other", []
    readable, recorded_json = _loads(recorded.body)
    # An operation that answers with errors logged in too tells nothing by them, and
    # the check for them reads named keys, which a live list or scalar does not have.
    if (
        _is_graphql_error(out)
        and not _is_graphql_error(recorded_json)
        and (not readable or isinstance(recorded_json, dict))
    ):
        return "graphql_error", []
    if not readable:
        return "other", []
    # A list or scalar on either side has no named paths to empty, and a check
    # written as body["data"]["viewer"] would fail on it.
    if isinstance(recorded_json, dict) and isinstance(out, dict):
        emptied: list[_Emptied] = []
        if not _walk(recorded_json, out, (), 0, emptied) and emptied:
            return "empty_data", emptied
    return ("same_as_logged_in" if _same_shape(out, recorded_json) else "other"), []


def _holds_login_form(response: ProbeResponse) -> bool:
    return not is_json_media_type(response.media_type) and is_login_document(response.text)


def _is_login_recording(recorded: LoggedInRecording) -> bool:
    """True when the logged-in page holds a login form itself (a login modal on every
    page), so that form logged out shows nothing."""
    return not is_json_media_type(recorded.media_type) and is_login_document(recorded.body or "")


def _classify_response(
    response: ProbeResponse, recorded: LoggedInRecording
) -> tuple[ProbeClass, LoginSignal | None, list[_Emptied]]:
    """The spec's classes, decided in its order on the final response."""
    status = response.final_status
    if rejected_status(status):
        return "rejected", None, []
    if response.offsite_host:
        return "redirect_offsite", None, []
    if response.unfollowed:
        # A redirect's own body and address are no page the site shows.
        return "other", None, []
    is_json = is_json_media_type(response.media_type)
    if status < 400 and not is_json:
        if _holds_login_form(response) and not _is_login_recording(recorded):
            return "login_page", "login_form", []
        if is_auth_path(bare_path(urlsplit(response.final_url).path)):
            return "login_page", "auth_path", []
    status_class = _status_class(response)
    if status_class is not None:
        return status_class, None, []
    if is_json:
        probe_class, emptied = _json_class(response.text, recorded)
        return probe_class, None, emptied
    if (
        response.media_type in _HTML_MEDIA_TYPES
        and recorded.status is not None
        and recorded.media_type not in _HTML_MEDIA_TYPES
    ):
        return "html_for_non_html", None, []
    return "other", None, []


def classify(response: ProbeOutcome, recorded: LoggedInRecording) -> LoggedOutEntry:
    """*response* as a :class:`LoggedOutEntry` keyed by *recorded*'s identity."""
    recorded_json = _loads(recorded.body)[0]
    if isinstance(response, NotProbed):
        return LoggedOutEntry(
            recorded.endpoint_key,
            recorded.entry_index,
            recorded.method,
            recorded.graphql,
            recorded.body_size,
            recorded.status,
            recorded.media_type,
            recorded_json,
            recorded.host,
            recorded.withheld_headers,
            recorded.withheld_unnamed,
            not_probed=response.reason,
            error=response.error,
        )
    probe_class, login_signal, emptied = _classify_response(response, recorded)
    # Stored paths are dot-joined, so a key holding a dot cannot be named.
    named = [
        item
        for item in emptied
        if all(printable_name(part) and "." not in part for part in item.path)
    ]
    paths = sorted(
        (item for item in named if not item.is_list),
        key=lambda item: (item.check is None, item.kind),
    )
    return LoggedOutEntry(
        recorded.endpoint_key,
        recorded.entry_index,
        recorded.method,
        recorded.graphql,
        recorded.body_size,
        recorded.status,
        recorded.media_type,
        recorded_json,
        recorded.host,
        recorded.withheld_headers,
        recorded.withheld_unnamed,
        probe_class=probe_class,
        login_signal=login_signal,
        first_status=response.first_status,
        location=_location(response.first_location),
        final_location=_location(response.final_location),
        redirects=response.redirects,
        unfollowed=response.unfollowed,
        final_status=response.final_status,
        final_path=template_path(urlsplit(response.final_url).path)[0],
        media_type=response.media_type,
        holds_login_form=_holds_login_form(response),
        cut=response.cut,
        body_length=response.body_length,
        offsite_host=response.offsite_host,
        emptied_paths=tuple(".".join(item.path) for item in paths),
        emptied_check=paths[0].check if paths else None,
        emptied_lists=tuple(".".join(item.path) for item in named if item.is_list),
        emptied_count=len(emptied),
    )


def entries_from(
    plan_skips: Sequence[tuple[LoggedInRecording, NotProbedReason]],
    probed: Sequence[tuple[LoggedInRecording, ProbeOutcome]],
) -> tuple[LoggedOutEntry, ...]:
    """A run's entries: the plan's skips first in plan order, then each probed
    item classified against its outcome."""
    skipped = (classify(NotProbed(reason), recorded) for recorded, reason in plan_skips)
    answered = (classify(outcome, recorded) for recorded, outcome in probed)
    return (*skipped, *answered)


def run_facts(outcomes: Sequence[ProbeOutcome]) -> RunFacts:
    """The run's header names, sorted and deduplicated without regard to case
    (the first spelling seen is kept), and whether any response used a proxy."""
    names: dict[str, str] = {}
    proxy_used = False
    for outcome in outcomes:
        if not isinstance(outcome, ProbeResponse):
            continue
        proxy_used = proxy_used or outcome.proxy_used
        for name in outcome.headers_sent:
            names.setdefault(name.lower(), name)
    return RunFacts(tuple(names[key] for key in sorted(names)), proxy_used)


def runtime_raises(entry: LoggedOutEntry, call: RuntimeCall) -> RuntimeErrorName | None:
    """The session-related exception *call* raises on *entry*'s final response,
    by class name, or None: a returned body, a status error unrelated to the
    session, an answer never fetched (past a redirect the probe did not follow, say),
    or a not-probed entry. An HTML or JSON answer
    the probe cut short gets None too, since the rest of its body could decide;
    the status decides without it. Decided by class first, so an entry without
    response facts still answers.

    One known gap. An ``other`` answer that declares JSON but does not parse
    gets None, while ``request_json`` raises ``UnexpectedResponseError`` on a
    malformed body: the entry does not say whether the body parsed."""
    if entry.probe_class == "rejected":
        return "SessionRejectedError"
    # The runtime follows a redirect the probe refused, so its body decides nothing.
    if (
        call != "request_json"
        or entry.unfollowed
        or entry.probe_class in (None, "redirect_offsite")
    ):
        return None
    # SiteRequests checks the status before it reads the body, so any other
    # 4xx or 5xx raises a status error, never one about the body.
    if entry.final_status is not None and entry.final_status >= 400:
        return None
    if entry.cut and (
        entry.media_type in _HTML_MEDIA_TYPES or is_json_media_type(entry.media_type)
    ):
        return None
    if entry.holds_login_form or entry.login_signal == "login_form":
        return "SessionRejectedError"
    if entry.probe_class in ("login_page", "html_for_non_html"):
        return "UnexpectedResponseError"
    if (
        entry.probe_class == "other"
        and entry.final_status is not None
        and not is_json_media_type(entry.media_type)
    ):
        return "UnexpectedResponseError"
    return None


def runtime_catches(entry: LoggedOutEntry, call: RuntimeCall = "request_json") -> bool:
    """True when *call* already raises ``SessionRejectedError`` on *entry*."""
    return runtime_raises(entry, call) == "SessionRejectedError"


@dataclass(frozen=True)
class LoggedOut:
    """A whole run: the file-level facts and every endpoint's entry."""

    schema: int
    probed_at: str
    headers_sent: tuple[str, ...]
    proxy_used: bool
    entries: tuple[LoggedOutEntry, ...]


@dataclass(frozen=True)
class LoggedOutSummary:
    """A run in counts, in ``PROBE_CLASSES`` and ``NOT_PROBED_REASONS`` order
    with zero counts left out. *failed* is how many requests failed, which
    *not_probed* leaves out: they were sent, or tried. *unjoined* is how many
    entries the caller found matching no endpoint of the digest, and *suggested_host*
    the suggested endpoint's host when it is not the run's primary one, else empty."""

    counts: dict[ProbeClass, int]
    not_probed: dict[NotProbedReason, int]
    suggested: LoggedOutEntry | None
    client_refused: bool
    unjoined: int = 0
    failed: int = 0
    suggested_host: str = ""


def _rank(entry: LoggedOutEntry, measure: int) -> tuple[int, int]:
    # An entry without an index sorts after every indexed one.
    index = entry.entry_index if entry.entry_index is not None else 2**62
    return (measure, index)


def _has_json_baseline(entry: LoggedOutEntry) -> bool:
    """True when the endpoint answered a live session with a body that parsed as JSON,
    so what a plugin calls it with succeeds until the session dies. A body that was
    not captured, or one behind an anti-hijacking prefix, shows no such thing."""
    status = entry.recorded_status
    return status is not None and 200 <= status < 300 and entry.recorded_json


def _reaches_the_body(entry: LoggedOutEntry) -> bool:
    # A status error is raised before the body is read, so no data check runs.
    return not entry.unfollowed and (entry.final_status is None or entry.final_status < 400)


def may_be_for_a_header(entry: LoggedOutEntry) -> bool:
    """True when *entry* was refused and the recording sent a custom header the probe
    did not: the site may have missed that, not the session."""
    return entry.probe_class == "rejected" and bool(withheld_names(entry))


def withheld_names(entry: LoggedOutEntry) -> str:
    """The headers the recording sent and the probe did not, as a sentence names them:
    at most five names, then those whose name is not shown; empty when there are none."""
    n = entry.withheld_unnamed
    unnamed = (
        "a header whose name is not shown" if n == 1 else f"{n} headers whose names are not shown"
    )
    return " and ".join(filter(None, (listed(entry.withheld_headers), unnamed if n else "")))


def _suggest(entries: Sequence[LoggedOutEntry]) -> LoggedOutEntry | None:
    """The endpoint whose logged-out answer tells a dead session best: a GET
    ``request_json`` rejects by itself, else a GraphQL query with a field to check,
    else one that answers with errors and no data, else a GET whose refusal may be for
    a header the probe left out. None when there is none a live session is known to
    pass."""
    caught = [
        entry
        for entry in entries
        if entry.method == "GET"
        and entry.probe_class is not None
        and _has_json_baseline(entry)
        and is_json_media_type(entry.recorded_media_type)
        and runtime_catches(entry, "request_json")
    ]
    certain = [entry for entry in caught if not may_be_for_a_header(entry)]
    if certain:
        return min(certain, key=lambda entry: _rank(entry, entry.recorded_size))
    queries = [
        entry
        for entry in entries
        if entry.graphql and _has_json_baseline(entry) and _reaches_the_body(entry)
    ]
    # An emptied list is no check: a live session may have none of what it lists.
    emptied = [
        entry
        for entry in queries
        if entry.probe_class == "empty_data" and entry.emptied_paths and entry.emptied_check
    ]
    if emptied:
        return min(emptied, key=lambda entry: _rank(entry, entry.emptied_count))
    errors = [entry for entry in queries if entry.probe_class == "graphql_error"]
    if errors:
        return min(errors, key=lambda entry: _rank(entry, entry.recorded_size))
    if caught:
        return min(caught, key=lambda entry: _rank(entry, entry.recorded_size))
    return None


def summarize(
    logged_out: LoggedOut, *, unjoined: int = 0, primary_host: str = ""
) -> LoggedOutSummary:
    """Count a run per class and per not-probed reason, pick the suggested
    session check, and note whether every probed endpoint was rejected. *primary_host*
    is the run's, which the suggestion then need not name."""
    entries = logged_out.entries
    counts: dict[ProbeClass, int] = {}
    for probe_class in PROBE_CLASSES:
        n = sum(1 for entry in entries if entry.probe_class == probe_class)
        if n:
            counts[probe_class] = n
    skipped: dict[NotProbedReason, int] = {}
    for reason in NOT_PROBED_REASONS:
        n = sum(1 for entry in entries if entry.not_probed == reason)
        if n:
            skipped[reason] = n
    failed = skipped.pop("request_failed", 0)
    probed = [entry for entry in entries if entry.probe_class is not None]
    suggested = _suggest(entries)
    host = suggested.host if suggested is not None else ""
    return LoggedOutSummary(
        counts=counts,
        not_probed=skipped,
        suggested=suggested,
        client_refused=bool(probed) and all(entry.probe_class == "rejected" for entry in probed),
        unjoined=unjoined,
        failed=failed,
        suggested_host=host if primary_host and host != primary_host else "",
    )


def emptied_names(entry: LoggedOutEntry) -> str:
    """The names of what *entry* emptied, at most five of them, then how many more
    there are; empty when no name is stored."""
    return listed((*entry.emptied_paths, *entry.emptied_lists), entry.emptied_count)


def listed(names: Sequence[str], count: int | None = None) -> str:
    """At most five of *names*, then how many more of *count* (all of them, when not
    given) there are; empty without a name."""
    shown = tuple(names[:_MAX_NAMES_SHOWN])
    if not shown:
        return ""
    more = (len(names) if count is None else count) - len(shown)
    return ", ".join((*shown, f"{more} more") if more > 0 else shown)


def _class_label(entry: LoggedOutEntry) -> str:
    if entry.probe_class == "login_page":
        return f"login_page ({entry.login_signal})"
    if entry.probe_class == "empty_data":
        shown = emptied_names(entry)
        if not shown and entry.emptied_count:
            shown = f"{entry.emptied_count} not shown"
        return f"empty_data ({shown})" if shown else "empty_data"
    return str(entry.probe_class)


def _target(entry: LoggedOutEntry, location: Location | None) -> str:
    """Where a redirect points: its path, after its host when that is not the one the
    request went to."""
    if location is None:
        return ""
    own = not entry.host or idna_host(location.host) == idna_host(entry.host)
    return location.path if own else f"{location.host}{location.path}"


def describe(entry: LoggedOutEntry) -> str:
    """The one display line for *entry*: the first answer and the last, each with the
    target of its own redirect, then the class."""
    if entry.not_probed == "request_failed":
        return "logged out: request failed" + (f" ({entry.error})" if entry.error else "")
    if entry.not_probed is not None:
        return f"logged out: not probed ({entry.not_probed})"
    several = entry.redirects > 0 or entry.final_status != entry.first_status
    first = _target(entry, entry.location)
    last = entry.offsite_host or (_target(entry, entry.final_location) if several else first)
    steps = (
        [(entry.first_status, first), (entry.final_status, last)]
        if several
        else [(entry.first_status, last)]
    )
    answer = ", then ".join(f"{status} to {to}" if to else str(status) for status, to in steps)
    if entry.media_type:
        # Right after a target the media type is set off by a comma.
        answer = f"{answer}{', ' if last else ' '}{entry.media_type}"
    if entry.cut:
        answer = f"{answer}, cut"
    if entry.unfollowed:
        answer = f"{answer}, redirects did not end"
    return f"logged out: {answer}, {_class_label(entry)}"


def _count_line(summary: LoggedOutSummary) -> str:
    line = f"probed logged out: {sum(summary.counts.values())}"
    if summary.counts:
        line += " (" + ", ".join(f"{name} {n}" for name, n in summary.counts.items()) + ")"
    if summary.failed:
        line += f"; failed: {summary.failed}"
    if summary.not_probed:
        skipped = sum(summary.not_probed.values())
        reasons = ", ".join(f"{name} {n}" for name, n in summary.not_probed.items())
        line += f"; not probed: {skipped} ({reasons})"
    return line


def endpoint_label(endpoint_key: str, host: str) -> str:
    """*endpoint_key* with *host* before its path, or as it is when *host* is empty."""
    method, _, rest = endpoint_key.partition(" ")
    return f"{method} {host}{rest}"


def _suggestion_line(summary: LoggedOutSummary) -> str:
    prefix = "suggested session check: "
    entry = summary.suggested
    if entry is None:
        return f"{prefix}none chosen"
    prefix = f"{prefix}{endpoint_label(entry.endpoint_key, summary.suggested_host)}, "
    if entry.probe_class == "empty_data":
        # The condition a live session meets.
        state = "is not missing or null" if entry.emptied_check == "null" else "is not empty"
        action = f"check that {entry.emptied_paths[0]} {state}"
        return f"{prefix}empty_data: {action}"
    if entry.probe_class == "graphql_error":
        return f"{prefix}graphql_error: {GRAPHQL_ERROR_CHECK}"
    action = "request_json raises SessionRejectedError on a dead session there"
    if may_be_for_a_header(entry):
        action = f"{action}; the refusal may be for a header the probe left out"
    return f"{prefix}{_class_label(entry)}: {action}"


def describe_summary(summary: LoggedOutSummary) -> list[str]:
    """The display lines for a run: counts, the suggested check, then warnings."""
    lines = [_count_line(summary), _suggestion_line(summary)]
    if summary.client_refused:
        lines.append(
            "warning: every probed endpoint answered 401 or 403, so the site may be "
            "refusing this client rather than the missing session (bot defence); "
            "a plugin's requests may be answered differently"
        )
    if summary.unjoined:
        n = summary.unjoined
        noun = "entry matches" if n == 1 else "entries match"
        lines.append(
            f"warning: {n} logged-out {noun} no endpoint of this digest; run gp observe probe again"
        )
    return lines


LOGGED_OUT_FILE: Final = "logged-out.json"

_IGNORED_SCHEMA: Final = (
    f"{LOGGED_OUT_FILE} is ignored: its schema is missing or not one this graftpunk reads "
    "(a newer graftpunk wrote it, or it was edited); run gp observe probe again to replace it."
)


@dataclass(frozen=True)
class Ignored:
    """A ``logged-out.json`` that is present and unreadable, as the one display
    line saying so. The line names the exception class, never file content."""

    line: str


def _location_json(location: Location | None) -> dict[str, str] | None:
    if location is None:
        return None
    return {"scheme": location.scheme, "host": location.host, "path": location.path}


def _entry_json(entry: LoggedOutEntry) -> dict[str, Any]:
    return {
        "endpoint_key": entry.endpoint_key,
        "entry_index": entry.entry_index,
        "method": entry.method,
        "graphql": entry.graphql,
        "recorded_size": entry.recorded_size,
        "recorded_status": entry.recorded_status,
        "recorded_media_type": entry.recorded_media_type,
        "recorded_json": entry.recorded_json,
        "host": entry.host,
        "withheld_headers": list(entry.withheld_headers),
        "withheld_unnamed": entry.withheld_unnamed,
        "class": entry.probe_class,
        "login_signal": entry.login_signal,
        "not_probed": entry.not_probed,
        "error": entry.error,
        "first_status": entry.first_status,
        "location": _location_json(entry.location),
        "final_location": _location_json(entry.final_location),
        "redirects": entry.redirects,
        "unfollowed": entry.unfollowed,
        "final_status": entry.final_status,
        "final_path": entry.final_path,
        "media_type": entry.media_type,
        "holds_login_form": entry.holds_login_form,
        "cut": entry.cut,
        "body_length": entry.body_length,
        "offsite_host": entry.offsite_host,
        "emptied_paths": list(entry.emptied_paths),
        "emptied_check": entry.emptied_check,
        "emptied_lists": list(entry.emptied_lists),
        "emptied_count": entry.emptied_count,
    }


def to_json(
    entries: Sequence[LoggedOutEntry], facts: RunFacts, *, probed_at: datetime
) -> dict[str, Any]:
    """The whole ``logged-out.json`` document. *facts* is written as
    :func:`run_facts` reduced it."""
    return {
        "schema": current_schema("logged_out"),
        "probed_at": probed_at.isoformat(timespec="seconds"),
        "headers_sent": list(facts.headers_sent),
        "proxy_used": facts.proxy_used,
        "entries": [_entry_json(entry) for entry in entries],
    }


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("expected text")
    return value


def _number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("expected an integer")
    return value


def _maybe_number(value: object) -> int | None:
    return None if value is None else _number(value)


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError("expected a boolean")
    return value


def _texts(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise TypeError("expected a list")
    return tuple(_text(item) for item in value)


def _maybe_member(value: object, allowed: tuple[Any, ...]) -> Any:
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise ValueError("not a known name")
    return value


def _parse_location(value: object) -> Location | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TypeError("expected an object")
    return Location(_text(value["scheme"]), _text(value["host"]), _text(value["path"]))


def _parse_entry(value: object) -> LoggedOutEntry:
    if not isinstance(value, dict):
        raise TypeError("expected an object")
    return LoggedOutEntry(
        _text(value["endpoint_key"]),
        _maybe_number(value["entry_index"]),
        _text(value["method"]),
        _flag(value["graphql"]),
        _number(value["recorded_size"]),
        _maybe_number(value["recorded_status"]),
        _text(value["recorded_media_type"]),
        _flag(value["recorded_json"]),
        _text(value["host"]),
        _texts(value["withheld_headers"]),
        _number(value["withheld_unnamed"]),
        probe_class=_maybe_member(value["class"], PROBE_CLASSES),
        login_signal=_maybe_member(value["login_signal"], get_args(LoginSignal)),
        not_probed=_maybe_member(value["not_probed"], NOT_PROBED_REASONS),
        error=_text(value["error"]),
        first_status=_maybe_number(value["first_status"]),
        location=_parse_location(value["location"]),
        final_location=_parse_location(value["final_location"]),
        redirects=_number(value["redirects"]),
        unfollowed=_flag(value["unfollowed"]),
        final_status=_maybe_number(value["final_status"]),
        final_path=_text(value["final_path"]),
        media_type=_text(value["media_type"]),
        holds_login_form=_flag(value["holds_login_form"]),
        cut=_flag(value["cut"]),
        body_length=_maybe_number(value["body_length"]),
        offsite_host=_text(value["offsite_host"]),
        emptied_paths=_texts(value["emptied_paths"]),
        emptied_check=_maybe_member(value["emptied_check"], EMPTIED_CHECKS),
        emptied_lists=_texts(value["emptied_lists"]),
        emptied_count=_number(value["emptied_count"]),
    )


def _parse(doc: object) -> LoggedOut:
    if not isinstance(doc, dict):
        raise TypeError("expected an object")
    schema = refuse_unknown_schema("logged_out", doc.get("schema"))
    entries = doc["entries"]
    if not isinstance(entries, list):
        raise TypeError("expected a list")
    return LoggedOut(
        schema,
        _text(doc["probed_at"]),
        _texts(doc["headers_sent"]),
        _flag(doc["proxy_used"]),
        tuple(_parse_entry(entry) for entry in entries),
    )


def _unreadable(exc: BaseException) -> str:
    return (
        f"{LOGGED_OUT_FILE} is ignored: it cannot be read as a logged-out probe "
        f"({type(exc).__name__}); run gp observe probe again to replace it."
    )


def read_logged_out(path: Path) -> LoggedOut | Ignored | None:
    """The ``logged-out.json`` at *path*, None when there is none, and
    :class:`Ignored` when it cannot be read. The only reader; it never raises on file content and
    never repeats any of it."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return Ignored(_unreadable(exc))
    try:
        return _parse(json.loads(text))
    except UnknownSchemaError:
        return Ignored(_IGNORED_SCHEMA)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        return Ignored(_unreadable(exc))


def join(
    entries: Iterable[LoggedOutEntry], rows: Iterable[RowRef]
) -> tuple[dict[int, LoggedOutEntry], int]:
    """Each entry onto the digest rows it describes, keyed by ``RowRef.position``:
    every row whose fixture entry index is the entry's, else every row whose key
    is the entry's. Returns the mapping and how many entries matched no row.

    When entries collide on a row, an index hit beats a key hit whatever the
    order, and within one tier the later entry wins: a run lists its skips
    first and its probed results after, so the later one is the probed result.
    A collision does not change the unjoined count."""
    rows = list(rows)
    joined: dict[int, tuple[int, LoggedOutEntry]] = {}
    unjoined = 0
    for entry in entries:
        tier = 0
        hits = [
            row.position
            for row in rows
            if entry.entry_index is not None and row.fixture_entry_index == entry.entry_index
        ]
        if not hits:
            tier = 1
            hits = [row.position for row in rows if row.key == entry.endpoint_key]
        if not hits:
            unjoined += 1
        for position in hits:
            held = joined.get(position)
            if held is None or tier <= held[0]:
                joined[position] = (tier, entry)
    return {position: entry for position, (_, entry) in joined.items()}, unjoined
