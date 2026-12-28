"""What graftpunk.plugins.login_fields imports, and what importing it loads."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

from graftpunk.plugins import login_fields

FORBIDDEN_IMPORTS = (
    "graftpunk.cli",
    "graftpunk.console",
    "graftpunk.login_run",
    "graftpunk.plugins.login_engine",
)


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


def _imported_names(path: Path, package: str) -> set[str]:
    """Every dotted name an import statement anywhere in the file can bind."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".")[: -(node.level - 1) or None] if node.level else []
            module = ".".join(parts + ([node.module] if node.module else []))
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


def test_the_field_rules_import_no_command_or_login_code() -> None:
    # The subprocess check cannot see a module that `import graftpunk` already loaded.
    names = _imported_names(Path(login_fields.__file__), "graftpunk.plugins")
    assert not {
        name
        for name in names
        for banned in FORBIDDEN_IMPORTS
        if name == banned or name.startswith(f"{banned}.")
    }
