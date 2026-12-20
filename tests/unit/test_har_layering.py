"""The har package is read by observe and must not import it back."""

from __future__ import annotations

import ast
from pathlib import Path

import graftpunk.har

_HAR = Path(graftpunk.har.__file__).parent


def _imported(path: Path) -> set[str]:
    """Every module an import or from statement in *path* names."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
    return names


def test_no_har_module_imports_observe() -> None:
    offenders = {
        f"{path.name}: {name}"
        for path in sorted(_HAR.glob("*.py"))
        for name in _imported(path)
        if name == "graftpunk.observe" or name.startswith("graftpunk.observe.")
    }
    assert offenders == set()
