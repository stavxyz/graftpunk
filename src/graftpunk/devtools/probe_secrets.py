"""The recorded secret values a logged-out probe must never send, and the plan
built against them.

:func:`plan_for` is the one way the probe command and its tests build a
:class:`~graftpunk.har.probe_select.ProbePlan` from a run: it reads the run's
secrets here, where reading the run's files belongs, and hands them to the pure
:func:`~graftpunk.har.probe_select.select` (logged-out probe spec, 2026-11-27).
"""

from __future__ import annotations

from collections.abc import Sequence

from graftpunk.har.digest import RunDigest, flagged_values_of
from graftpunk.har.parser import HAREntry
from graftpunk.har.probe_select import ProbePlan, select
from graftpunk.testing.recorded import read_run_har, recorded_values

__all__ = ["plan_for", "secret_values"]


def secret_values(digest: RunDigest, har: Sequence[HAREntry]) -> set[str]:
    """Every non-empty value the run records for a flagged cookie
    (:func:`~graftpunk.har.digest.flagged_values_of` over *har*, the parsed
    entries) and for each of the digest's token candidates
    (:func:`~graftpunk.testing.recorded.recorded_values` over the run's raw HAR
    and the body files beside it). The values never leave the process.

    Raises:
        RunUnreadableError: The run's HAR, or a file of the run it names, cannot
            be read.
    """
    found: set[str] = set()
    for values in flagged_values_of(digest, har).values():
        if values is not None:
            found.update(value for value in values if value)
    run_dir = digest.source.har_path.parent
    names = {token.name for token in digest.tokens}
    for values in recorded_values(read_run_har(run_dir), names, run_dir).values():
        found.update(value for value in values if value)
    return found


def plan_for(digest: RunDigest, har: Sequence[HAREntry], *, limit: int = 50) -> ProbePlan:
    """:func:`~graftpunk.har.probe_select.select` against the run's
    :func:`secret_values`.

    Raises:
        RunUnreadableError: As :func:`secret_values` does.
        MissingUserAgentError: As ``select`` does.
    """
    return select(digest, har, secret_values(digest, har), limit=limit)
