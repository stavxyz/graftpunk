"""What a recorded URL says about replaying it without the session: one function per
reason ``gp observe probe`` skips a request for its URL, one for what a GraphQL body
carries (:func:`body_reason`), and one for the narrower question of which
request ended the session (:func:`is_the_logout`).

Each judges the path and the query as recorded and in every form up to three rounds
of percent-decoding give (:func:`decoded_forms`), since the server, a proxy before
it, or the page a parameter names may decode more than once. A doubtful URL is
skipped. Pure. :mod:`graftpunk.har.probe_select` judges what to send by it, and
:mod:`graftpunk.observe.probe` which redirects to follow (logged-out probe spec,
2026-11-27).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Set
from typing import Any, Final, Literal
from urllib.parse import unquote, unquote_plus

from graftpunk.har.digest import names_a_credential
from graftpunk.har.graphql import (
    UNPARSED,
    document_argument_names,
    document_definitions,
    document_strings,
    operations_in,
)
from graftpunk.har.paths import bare_path, is_auth_path

__all__ = [
    "UNSAFE_SEGMENTS",
    "body_reason",
    "decoded_forms",
    "graphql_reason",
    "holds_a_credential",
    "holds_a_jwt",
    "is_auth_url",
    "is_logout_name",
    "is_logout_url",
    "is_the_logout",
    "names_an_action",
    "not_a_query",
    "secret_forms",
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

_DECODING_ROUNDS = 3
# From this length a recorded value is looked for inside every longer text; a shorter
# one ("austin", "1048576") is in ordinary paths by chance, so it must be a whole piece.
_MIN_SUBSTRING_SECRET = 12
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{2,}\.eyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]*")
_CHUNK_RE = re.compile(r"[^\W_]+")
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_CASE_CHANGE_RE = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
# The end of a run of capitals before a word in lower case: APIdelete, XMLremoveItem.
_AFTER_CAPITALS_RE = re.compile(r"(?<=[A-Z]{2})(?=[a-z])")
_LOGOUT_RE = re.compile(r"(?<![a-z])(?:log|sign)[-_\s]?(?:out|off)(?![a-z])", re.IGNORECASE)
_EXTENSION_RE = re.compile(r"(?<=[^/])\.[^/]*")
_NESTED_QUERY_RE = re.compile(r"[?&;#]")
_BATCH_NAMES = frozenset({"batch", "queries", "operations"})
_DOCUMENT_NAMES = frozenset({"query", "document", "doc"})
# Credential names in a URL, and in GraphQL the ordinary names of a setting, a country,
# or an account: metafield(key: "color"), country(code: "US"), user(login: "ada").
_ORDINARY_GRAPHQL_NAMES = frozenset({"key", "code", "login"})


def decoded_forms(text: str) -> tuple[str, ...]:
    """*text* as written, then percent-decoded until it stops changing, at most three
    times, each time with ``+`` read as itself and as a space."""
    forms = [text]
    for _ in range(_DECODING_ROUNDS):
        decoded = unquote(text)
        forms += [decoded, unquote_plus(text)]
        if decoded == text:
            break
        text = decoded
    return tuple(dict.fromkeys(forms))


def secret_forms(text: str) -> set[str]:
    """The :func:`decoded_forms` of *text*, each also without one pair of surrounding
    double quotes (a cookie value may be sent with them)."""
    forms = set(decoded_forms(text))
    forms |= {form[1:-1] for form in forms if len(form) > 2 and form[0] == form[-1] == '"'}
    return forms - {""}


def _url_forms(path: str, query: str) -> tuple[str, ...]:
    return (*decoded_forms(path), *decoded_forms(query))


def _query_pieces(query: str) -> Iterator[str]:
    """Each raw ``name=value`` or bare ``name`` of *query*, split on ``&``, and
    split on ``;`` too when it holds one, which some servers read as ``&``."""
    yield from (piece for piece in query.split("&") if piece)
    if ";" in query:
        yield from (piece for piece in re.split("[&;]", query) if piece)


def is_auth_url(path: str) -> bool:
    """True when *path* names an authentication endpoint. A matrix parameter or a file
    extension (``/login.php``) does not change the handler a path reaches."""
    for form in decoded_forms(path):
        bare = bare_path(form)
        if any(is_auth_path(p) for p in (form, bare, _EXTENSION_RE.sub("", bare))):
            return True
    return False


def is_logout_url(path: str, query: str) -> bool:
    """True when a word of the path, or of a query parameter's name or value, names a
    logout: ``/logout``, ``/logout.php``, ``/doLogout``, ``/APIlogout``, ``/sign-off``,
    ``?action=logout``, ``?logout=1``, ``?btn=Log+Out``."""
    return any(_names_a_logout(form) for form in _url_forms(path, query))


def _split_at_case(text: str) -> tuple[str, ...]:
    """*text*, and *text* with ``-`` where a word starts by a change of case. A run of
    capitals ends before its last one (``XMLReset``) or after it (``XMLreset``), so
    each reading is given."""
    apart = _CASE_CHANGE_RE.sub("-", text)
    after = re.sub("(?<=[a-z])(?=[A-Z])", "-", _AFTER_CAPITALS_RE.sub("-", text))
    return text, apart, after


def _names_a_logout(text: str) -> bool:
    return any(_LOGOUT_RE.search(form) for form in _split_at_case(text))


def is_logout_name(name: str) -> bool:
    """True when *name* (a GraphQL mutation's) starts with a logout word:
    ``Logout``, ``LogoutUser``, ``SignOutAll``."""
    return any(_LOGOUT_RE.match(form) for form in _split_at_case(name))


def is_the_logout(path: str, query: str) -> bool:
    """True when the URL is the logout itself, not one that mentions it: a word of any
    path segment names one (``/doLogout``, ``/logout.php``, ``/api/logout/all``), or a
    query parameter's whole name or value does (``?logout=1``, ``?action=logout``).

    Narrower than :func:`is_logout_url`, which skips a doubtful request: a page that
    links back to ``/logout`` would otherwise hide every later logged-in answer."""
    return any(_names_a_logout(bare_path(form)) for form in decoded_forms(path)) or any(
        _LOGOUT_RE.fullmatch(form)
        for piece in _query_pieces(query)
        for part in piece.partition("=")[::2]
        for form in decoded_forms(part)
    )


def names_an_action(path: str, query: str) -> bool:
    """True when a word of the path, or of a query parameter's name or value, split on
    every character but letters and digits and at each change of case, is in
    :data:`UNSAFE_SEGMENTS`. A file extension is a word of its own, so ``delete.json``
    and ``items.delete`` both name one."""
    return any(
        word.casefold() in UNSAFE_SEGMENTS
        for form in _url_forms(path, query)
        for chunk in _CHUNK_RE.findall(form)
        for part in _AFTER_CAPITALS_RE.split(chunk)
        for word in (chunk, part, *_WORD_RE.findall(chunk), *_WORD_RE.findall(part))
    )


def not_a_query(documents: Iterable[str]) -> bool:
    """True when one of *documents* holds a mutation or a subscription."""
    return any(
        kind != "query" and kind != "fragment"
        for document in documents
        if (definitions := document_definitions(document)) != UNPARSED
        for _, kind in definitions
    )


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _is_document(text: str) -> bool:
    return document_definitions(text) != UNPARSED


def _strings_in(value: object) -> Iterator[str]:
    """Every string of a parsed JSON *value*, keys included."""
    nodes = [value]
    while nodes:
        node = nodes.pop()
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            nodes += [*node, *node.values()]
        elif isinstance(node, list):
            nodes += node


def _holds_graphql(text: str, path: str) -> bool:
    """True when *text* is a GraphQL document, or JSON that is a GraphQL request or a
    batch of them, or that holds a document at any depth."""
    if _is_document(text):
        return True
    parsed = _json(text)
    return bool(operations_in(parsed, path=path)) or any(
        _is_document(value) for value in _strings_in(parsed)
    )


def _names_a_persisted(extensions: object) -> bool:
    return isinstance(extensions, dict) and "persistedQuery" in extensions


def _documents_in(text: str) -> tuple[list[str], bool]:
    """The GraphQL documents of *text*, a JSON request, and whether it is a persisted
    query's."""
    parsed = _json(text)
    documents = [value for value in _strings_in(parsed) if _is_document(value)]
    return documents, isinstance(parsed, dict) and _names_a_persisted(parsed.get("extensions"))


def _is_on_a_graphql_path(path: str) -> bool:
    return any("graphql" in form.casefold() for form in decoded_forms(path))


def _goes_past_graphql(path: str) -> bool:
    """True when a segment follows the one that names GraphQL: ``/graphql/<hash>/Name``."""
    for form in decoded_forms(path):
        segments = [segment.casefold() for segment in form.split("/") if segment]
        if any("graphql" in segment for segment in segments[:-1]):
            return True
    return False


def graphql_reason(
    path: str, query: str, *, method: str
) -> Literal["not_a_query", "persisted_query", "unparsed_document"] | None:
    """Why the GraphQL a URL carries may not be sent, or None. A batch in the URL is
    never sent, whatever it holds.

    A GET on a GraphQL path has its whole request in the URL, and an operation stored
    on the site is named in many ways (``documentId``, ``doc_id``, ``query_hash``, a
    segment after ``graphql``), so one is sent only with its document, or when the URL
    adds nothing to the path."""
    documents: list[list[str]] = []
    persisted = False
    for piece in _query_pieces(query):
        raw_name, _, raw_value = piece.partition("=")
        names = {name.strip().casefold() for name in decoded_forms(raw_name)}
        values = decoded_forms(raw_value)
        if names & _BATCH_NAMES and any(_holds_graphql(value, path) for value in values):
            return "not_a_query"
        if names & _DOCUMENT_NAMES:
            documents.append([value for value in values if _is_document(value)])
        if "body" in names:
            if any(isinstance(_json(v), list) and _holds_graphql(v, path) for v in values):
                return "not_a_query"
            read = [_documents_in(value) for value in values]
            persisted = persisted or any(by_hash for _, by_hash in read)
            documents.append([document for found, _ in read for document in found])
        if "extensions" in names:
            persisted = persisted or any(_names_a_persisted(_json(value)) for value in values)
    if any(not_a_query(parsed) for parsed in documents):
        return "not_a_query"
    if persisted and not any(documents):
        return "persisted_query"
    # On any other path a query parameter is a search term, not a document.
    if not _is_on_a_graphql_path(path):
        return None
    if not all(documents):
        return "unparsed_document"
    stored = method == "GET" and not documents and (bool(query) or _goes_past_graphql(path))
    return "persisted_query" if stored else None


def _nested_names(text: str) -> Iterator[str]:
    """The parameter names of a query inside *text*, such as a URL given as a value."""
    pieces = _NESTED_QUERY_RE.split(text)
    if len(pieces) > 1:
        yield from (piece.partition("=")[0] for piece in pieces if "=" in piece)


def _parameter_names(path: str, query: str) -> Iterator[str]:
    """The name of each query parameter and matrix parameter, and of each parameter of
    a query inside a value or the path."""
    for piece in _query_pieces(query):
        name, _, value = piece.partition("=")
        yield from decoded_forms(name)
        for form in decoded_forms(value):
            yield from _nested_names(form)
    for form in decoded_forms(path):
        yield from _nested_names(form)
        for segment in form.split("/"):
            yield from (param.partition("=")[0] for param in segment.split(";")[1:])


def _pieces(path: str, query: str) -> Iterator[str]:
    """Each piece of a URL that could be a whole recorded value: a path segment, whole
    and split at ``;``, a matrix parameter's value, and of the query each value, each
    bare name, and each whole ``name=value`` (a bare base64 value ends in ``=``)."""
    for form in decoded_forms(path):
        for segment in form.split("/"):
            yield segment
            for part in segment.split(";"):
                yield part
                yield part.partition("=")[2]
    for form in decoded_forms(query):
        for piece in _query_pieces(form):
            name, _, value = piece.partition("=")
            yield from (piece, name, value)


def _carried(value: object) -> tuple[list[str], list[str], list[str]]:
    """What a GraphQL request carries in *value*, a parsed JSON value or a text: its own
    names (every key at any depth, those of ``variables`` sent as a JSON string too, and
    the argument names of a document), the parameter names of a query inside a string,
    and its strings, a document's inline ones too."""
    names: list[str] = []
    nested: list[str] = []
    strings: list[str] = []
    nodes = [value]
    while nodes:
        node = nodes.pop()
        if isinstance(node, str):
            strings += (node, *document_strings(node))
            if _is_document(node):
                names += document_argument_names(node)
            else:
                nested += (name for form in decoded_forms(node) for name in _nested_names(form))
        elif isinstance(node, dict):
            names += node
            nodes += [*node, *node.values()]
            if isinstance(variables := node.get("variables"), str):
                nodes.append(_json(variables))
        elif isinstance(node, list):
            nodes += node
    return names, nested, strings


def _long(secrets: Set[str]) -> list[str]:
    return [secret for secret in secrets if len(secret) >= _MIN_SUBSTRING_SECRET]


def _strings_hold(strings: Iterable[str], secrets: Set[str], passwords: Set[str]) -> bool:
    """True when one of *strings*, or a decoded form of it, holds one of *secrets* of 12
    characters or more, or is one of *passwords*. Another short secret is an ordinary
    variable's value by chance."""
    long = _long(secrets)
    return any(
        any(secret in form for form in decoded_forms(text) for secret in long)
        or not passwords.isdisjoint(secret_forms(text))
        for text in strings
    )


def body_reason(
    body: str, secrets: Set[str], passwords: Set[str] = frozenset()
) -> Literal["secret_value", "jwt"] | None:
    """Why a GraphQL request's *body* may not be sent, or None: judged as a URL is
    (:func:`holds_a_credential`, :func:`holds_a_jwt`), by the names of its variables and
    of its document's arguments, but for one that is exactly ``key``, ``code``, or
    ``login``, and by every string in it."""
    names, nested, strings = _carried(_json(body))
    strings.append(body)
    names = [name for name in names if name not in _ORDINARY_GRAPHQL_NAMES]
    if any(names_a_credential(name) for name in (*names, *nested)) or _strings_hold(
        strings, secrets, passwords
    ):
        return "secret_value"
    held = any(_JWT_RE.search(form) for text in strings for form in decoded_forms(text))
    return "jwt" if held else None


def _graphql_in_a_url(path: str, query: str) -> Iterator[object]:
    """The value of each parameter of a URL that carries GraphQL, in every decoded
    form, parsed when it is a JSON object or array. A filter in JSON on another path
    is not GraphQL, and its ``key`` is no credential."""
    values = [
        form for piece in _query_pieces(query) for form in decoded_forms(piece.partition("=")[2])
    ]
    if _is_on_a_graphql_path(path) or any(_holds_graphql(value, path) for value in values):
        for value in values:
            parsed = _json(value)
            yield parsed if isinstance(parsed, dict | list) else value


def holds_a_credential(
    path: str, query: str, secrets: Set[str], passwords: Set[str] = frozenset()
) -> bool:
    """True when a parameter's name reads as a credential's, or the URL holds one of
    *secrets* (every :func:`secret_forms` of each recorded secret): anywhere when it is
    12 characters or longer, else as a whole piece. The GraphQL in a URL is judged as a
    body's is (:func:`body_reason`), ``key``, ``code``, and ``login`` included."""
    if any(names_a_credential(name) for name in _parameter_names(path, query)):
        return True
    long = _long(secrets)
    if any(secret in form for form in _url_forms(path, query) for secret in long):
        return True
    if any(not secrets.isdisjoint(secret_forms(piece)) for piece in _pieces(path, query)):
        return True
    for value in _graphql_in_a_url(path, query):
        names, nested, strings = _carried(value)
        if any(names_a_credential(name) for name in (*names, *nested)):
            return True
        if _strings_hold(strings, secrets, passwords):
            return True
    return False


def holds_a_jwt(path: str, query: str) -> bool:
    """True when the URL holds, anywhere, a text shaped as a JSON Web Token (header and
    payload both base64url JSON objects)."""
    return any(_JWT_RE.search(form) for form in _url_forms(path, query))
