"""What importing graftpunk.plugins.login_fields loads."""

from __future__ import annotations

import subprocess
import sys


def test_the_field_rules_load_no_command_or_login_code() -> None:
    code = (
        "import sys, graftpunk; before = set(sys.modules)\n"
        "import graftpunk.plugins.login_fields\n"
        "new = set(sys.modules) - before\n"
        "print(sorted(m for m in new if m.startswith('graftpunk.cli') or m in "
        "{'graftpunk.console', 'graftpunk.login_run', 'graftpunk.plugins.login_engine', "
        "'nodriver', 'selenium'}))"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"
