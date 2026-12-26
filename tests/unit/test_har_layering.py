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


def _outside(names: set[str], allowed: frozenset[str]) -> set[str]:
    """The graftpunk modules of *names* not in *allowed*. A from-import also
    yields "<module>.<name>" (the name may be a submodule), so a name whose parent
    is an allowed module is an import of that module."""
    return {
        n
        for n in names
        if n.startswith("graftpunk") and n not in allowed and n.rpartition(".")[0] not in allowed
    }


def _graftpunk_names(path: Path) -> set[str]:
    return {n for n in _imported(path) if n.startswith("graftpunk")}


def test_logged_out_imports_only_its_leaves() -> None:
    path = _HAR / "logged_out.py"
    assert _graftpunk_names(path)
    assert _outside(_imported(path), _LOGGED_OUT_LEAVES) == set()


_PROBE_SELECT_ALLOWED = frozenset(
    {
        "graftpunk.client_headers",
        "graftpunk.har.digest",
        "graftpunk.har.graphql",
        "graftpunk.har.logged_out",
        "graftpunk.har.naming",
        "graftpunk.har.paths",
        "graftpunk.har.parser",
        "graftpunk.har.probe_url",
    }
)
_PROBE_URL_ALLOWED = frozenset(
    {"graftpunk.har.digest", "graftpunk.har.graphql", "graftpunk.har.paths"}
)


def test_probe_select_imports_only_its_allowed_modules() -> None:
    # Never devtools/ or observe/: a plan is built from the digest and the HAR alone.
    path = _HAR / "probe_select.py"
    assert _graftpunk_names(path)
    assert _outside(_imported(path), _PROBE_SELECT_ALLOWED) == set()


def test_probe_url_imports_only_its_allowed_modules() -> None:
    # Never probe_select: the URL is judged without the plan it is judged for.
    path = _HAR / "probe_url.py"
    assert _graftpunk_names(path)
    assert _outside(_imported(path), _PROBE_URL_ALLOWED) == set()


def test_the_allowed_list_check_catches_a_devtools_import() -> None:
    names = _imported_in("from graftpunk.devtools.probe_secrets import secret_values\n")
    assert "graftpunk.devtools.probe_secrets" in _outside(names, _PROBE_SELECT_ALLOWED)
