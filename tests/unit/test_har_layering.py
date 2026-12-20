"""The har package is read by observe and must not import it back."""

from __future__ import annotations

import ast
from pathlib import Path

import graftpunk.har

_HAR = Path(graftpunk.har.__file__).parent
_PACKAGE = "graftpunk.har"


def _imported_in(source: str, package: str = _PACKAGE) -> set[str]:
    """Every module an import or from statement in *source* names, as a dotted
    path. ``from a import b`` also yields ``a.b``, since ``b`` may be a submodule,
    and a relative import resolves against *package*, the module's own package."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")[: len(package.split(".")) - (node.level - 1)]
                base = ".".join([*parts, *([node.module] if node.module else [])])
            if base:
                names.add(base)
                names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def _imported(path: Path) -> set[str]:
    return _imported_in(path.read_text(encoding="utf-8"))


def _is_observe(name: str) -> bool:
    return name == "graftpunk.observe" or name.startswith("graftpunk.observe.")


def test_no_har_module_imports_observe() -> None:
    offenders = {
        f"{path.name}: {name}"
        for path in sorted(_HAR.glob("*.py"))
        for name in _imported(path)
        if _is_observe(name)
    }
    assert offenders == set()


def test_the_check_catches_a_from_import_of_the_package() -> None:
    names = _imported_in("from graftpunk import observe\n")
    assert any(_is_observe(name) for name in names)


def test_the_check_catches_a_relative_import_of_the_package() -> None:
    names = _imported_in("from .. import observe\n")
    assert any(_is_observe(name) for name in names)
    names = _imported_in("from ..observe import capture\n")
    assert any(_is_observe(name) for name in names)


_LOGGED_OUT_LEAVES = frozenset(
    {"graftpunk.har.model", "graftpunk.har.paths", "graftpunk.har.documents", "graftpunk.contracts"}
)


def test_logged_out_imports_only_its_leaves() -> None:
    # A from-import also yields "<module>.<name>" (the name may be a submodule),
    # so a name whose parent is a leaf module is an import of that leaf.
    graftpunk_names = {n for n in _imported(_HAR / "logged_out.py") if n.startswith("graftpunk")}
    outside = {
        n
        for n in graftpunk_names
        if n not in _LOGGED_OUT_LEAVES and n.rpartition(".")[0] not in _LOGGED_OUT_LEAVES
    }
    assert graftpunk_names
    assert outside == set()
