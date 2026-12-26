"""The recorded secret values a logged-out probe must never send, and the plan
built against them.

:func:`plan_for` is the one way the probe command and its tests build a
:class:`~graftpunk.har.probe_select.ProbePlan` from a run: it reads the run's
secrets here, where reading the run's files belongs, and hands them to the pure
:func:`~graftpunk.har.probe_select.select` (logged-out probe spec, 2026-11-27).
"""

from __future__ import annotations

import base64
import re
from collections.abc import Sequence
from urllib.parse import unquote

from graftpunk.har.digest import (
    RunDigest,
    body_values,
    flagged_values_of,
    names_a_credential,
    request_content_type,
)
from graftpunk.har.documents import names_a_password
from graftpunk.har.parser import HAREntry
from graftpunk.har.probe_select import ProbePlan, select
from graftpunk.testing.recorded import read_run_har, recorded_values

__all__ = ["password_values", "plan_for", "secret_values"]


# Shorter recorded values ("1", "true") are in ordinary paths and queries.
_MIN_SECRET_LENGTH = 6
# A quoted value, or an unquoted one up to the next comma or space, with its name:
# Token token="...", Digest nonce="...", AWS4-HMAC-SHA256 Signature=...
# Without the lookbehind a long value with no "=" is tried from each of its characters.
_NAMED_PART_RE = re.compile(r'(?<![\w-])([\w-]+)\s*=\s*(?:"([^"]*)"|([^\s",]+))')
_QUOTED_RE = re.compile(r'"([^"]*)"')
# What a Digest header says of the scheme and the request, not of the user.
_DIGEST_PUBLIC = frozenset({"realm", "algorithm", "qop", "nc"})


def _long_enough(value: str) -> bool:
    return len(unquote(value).strip('"')) >= _MIN_SECRET_LENGTH


def _parts_of(credentials: str) -> set[str]:
    """Each quoted or ``key=value`` part of an ``Authorization`` value, without a
    ``uri`` (the path the request was sent to, so as a secret it would skip every
    endpoint such a header went to) and a Digest's ``_DIGEST_PUBLIC`` parts. A value
    another part holds too is kept."""
    digest = credentials.strip().partition(" ")[0].lower() == "digest"
    public = _DIGEST_PUBLIC | {"uri"} if digest else {"uri"}
    named = [
        (match[1].lower(), match[2] or match[3] or "")
        for match in _NAMED_PART_RE.finditer(credentials)
    ]
    left_out = {value for name, value in named if name in public}
    kept = {value for name, value in named if name not in public}
    return kept | (set(_QUOTED_RE.findall(credentials)) - left_out)


def _basic_pair(value: str) -> str:
    """The ``user:password`` of a Basic ``Authorization`` *value*, or empty."""
    scheme, _, credentials = value.strip().partition(" ")
    if scheme.lower() != "basic":
        return ""
    try:
        return base64.b64decode(credentials.strip(), validate=True).decode("utf-8", "replace")
    except ValueError:
        return ""


def _authorization_secrets(value: str) -> set[str]:
    """A credential header's value: whole, without its scheme, and each part of it
    (:func:`_parts_of`), and for Basic its pair and its user. Each is kept when it is
    long enough."""
    pair = _basic_pair(value)
    credentials = value.strip().partition(" ")[2].strip()
    found = {value, credentials, *_parts_of(value), pair, pair.partition(":")[0]}
    return {text for text in found if _long_enough(text)}


# What a checkbox or a setting sends under a password's name.
_FLAGS = frozenset({"true", "false", "on", "off", "yes", "no", "0", "1"})


def password_values(digest: RunDigest, har: Sequence[HAREntry]) -> set[str]:
    """Every password the run sent, whatever its length: a value of a request body under
    a name that reads as a password's
    (:func:`~graftpunk.har.documents.names_a_password`), one a login post sent under the
    name of a recorded login form's password input, and that of a Basic header. A value
    that is a flag (``true``, ``off``, ``1``) counts only in that input: anywhere else
    it is a setting, and as a secret it would skip every ``/items/1``."""
    by_form = {name for form in digest.login_forms for name in form.password_names}
    posts = {seen.entry_index for seen in digest.login if seen.kind == "credential_post"}
    typed: set[str] = set()
    named: set[str] = set()
    for index, entry in enumerate(har):
        for path, value in body_values(entry.request.post_data, request_content_type(entry)):
            if index in posts and not by_form.isdisjoint(path):
                typed.add(value)
            elif any(map(names_a_password, path)):
                named.add(value)
        for name, value in entry.request.headers.items():
            if names_a_credential(name):
                named.add(_basic_pair(value).partition(":")[2])
    return (typed | {value for value in named if value.lower() not in _FLAGS}) - {""}


def secret_values(digest: RunDigest, har: Sequence[HAREntry]) -> set[str]:
    """Every value the run records for a flagged name
    (:func:`~graftpunk.har.digest.flagged_values_of` over *har*, the parsed
    entries, and :func:`~graftpunk.testing.recorded.recorded_values` over the
    run's raw HAR and the body files beside it, which also reads a cookie only a
    response set), and every value of each request header whose name reads as a
    credential's, ``Authorization`` and ``X-Api-Key`` among them
    (:func:`~graftpunk.har.digest.names_a_credential`,
    :func:`_authorization_secrets`), and every password (:func:`password_values`).
    Another value shorter than 6 characters is left out whatever its name
    (``remember_me=1`` would otherwise skip every ``/items/1``). The values never
    leave the process.

    Raises:
        RunUnreadableError: The run's HAR, or a file of the run it names, cannot
            be read.
    """
    flagged = flagged_values_of(digest, har)
    names = set(flagged) | {token.name for token in digest.tokens}
    headers = {name for entry in har for name in entry.request.headers if names_a_credential(name)}
    run_dir = digest.source.har_path.parent
    recorded = recorded_values(read_run_har(run_dir), names | headers, run_dir)
    found = password_values(digest, har)
    for name in names:
        values = recorded.get(name, set()) | (flagged.get(name) or frozenset())
        found.update(value for value in values if _long_enough(value))
    for name in headers:
        for value in recorded.get(name, ()):
            found |= _authorization_secrets(value)
    return found


def plan_for(digest: RunDigest, har: Sequence[HAREntry], *, limit: int = 50) -> ProbePlan:
    """:func:`~graftpunk.har.probe_select.select` against the run's
    :func:`secret_values` and :func:`password_values`.

    Raises:
        RunUnreadableError: As :func:`secret_values` does.
        MissingUserAgentError: As ``select`` does.
    """
    return select(
        digest,
        har,
        secret_values(digest, har),
        passwords=password_values(digest, har),
        limit=limit,
    )
