"""Values that are a command: recognize ``$(...)`` and run it.

Single owner of the shell, the trailing newline, and the report of a failure,
for every file that holds such values. Quote rules, memoization, and logging
belong to the caller, because they differ from file to file. Imports only the
standard library.
"""

import re
import subprocess
from dataclasses import dataclass, field

_COMMAND_RE = re.compile(r"\$\((.*)\)", re.DOTALL)


@dataclass(frozen=True)
class CommandResult:
    """What a command produced. Its repr holds neither output, which may be a secret."""

    value: str | None = field(repr=False)  # None when the command failed
    returncode: int
    stderr: str = field(repr=False)


def command_in(text: str) -> str | None:
    """Return the inner text when the whole of *text* is one ``$(...)``, else None.

    The match is greedy, so ``$(a)$(b)`` counts as one command whose inner
    text is ``a)$(b``. A caller that wants to warn about that does so itself.
    """
    match = _COMMAND_RE.fullmatch(text)
    return match.group(1) if match else None


def run_command(command: str) -> CommandResult:
    """Run *command* through ``/bin/sh``.

    The value is standard output less one trailing newline. Standard error is
    stripped of surrounding whitespace.
    """
    completed = subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", command],
        capture_output=True,
        text=True,
    )
    value = None if completed.returncode else completed.stdout.removesuffix("\n")
    return CommandResult(value, completed.returncode, completed.stderr.strip())
