"""Places rendered command stubs inside a plugin class, through ``write.py``.

The placement rule is code, and total over any class the project reader
accepts whose body does not start on the ``class`` line (refused instead,
below): immediately after the class's last ``@command``-decorated member (a
method or a command group), or, for a class with no command yet, immediately
after the class body's last statement, wherever the class sits in the module.
A module a developer has extended with helpers above or below the class is
handled rather than refused (graft skill spec, 2026-09-21). The stub is
re-indented to the class body's own indentation (tabs included) before it is
spliced in, read from the first body statement's source line. Several stubs
go in at once, in the order given. It inserts the stubs, the imports the
rendered stubs say they reference, and, in the same
``apply_changes`` call, the project's plain ``graftpunk>=`` lower bound raised
to the running release (``project.planned_graftpunk_floor``), since the stub's
``@command(..., endpoint=...)`` needs that graftpunk. For a GraphQL operation
(#367) it also writes the operation's document under ``graphql/`` beside the
module when no file of that name is there, and adds the ``_graphql`` helper
before the stub when the class does not define one; nothing else.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from graftpunk.devtools.errors import DevtoolsRefusal
from graftpunk.devtools.plugin_project import (
    PluginDefect,
    PluginView,
    _probe,
    require_plugin_project,
)
from graftpunk.devtools.scaffold import policy
from graftpunk.devtools.scaffold.project import planned_graftpunk_floor
from graftpunk.devtools.scaffold.pyproject_edit import (
    FloorVerdict,
)
from graftpunk.devtools.scaffold.pysrc import (
    INDENT_STEP,
    ImportPlacementError,
    binds_name,
    joined_like,
    source_lines,
    with_import,
)
from graftpunk.devtools.scaffold.render import (
    GRAPHQL_HELPER,
    OtherHostCommand,
    RenderedCommand,
    render_command,
)
from graftpunk.devtools.scaffold.selection import (
    CommandSelection,
    PlannedCommand,
    planned_commands,
)
from graftpunk.devtools.scaffold.write import (
    PlannedChange,
    apply_changes,
    read_original,
    validate_python,
)
from graftpunk.har.digest import RunDigest

__all__ = ["AddedCommand", "CommandInsertError", "add_command", "add_commands", "insertion_line"]


class CommandInsertError(DevtoolsRefusal, ValueError):
    """The stub cannot be added; nothing was written."""


@dataclass(frozen=True)
class AddedCommand:
    """What ``add_command`` or ``add_commands`` did for one command: the module it edited,
    the command's CLI name, and the project-relative fixture its test will look for, or
    ``None`` when ``gp observe fixtures`` writes no fixture for this endpoint (see
    ``render.RenderedCommand.fixture``), what the write did to the project's ``graftpunk``
    requirement (see ``project.planned_graftpunk_floor``), and, when the stub requests an
    absolute URL on a host other than the plugin's ``base_url``'s, which one
    (``render.OtherHostCommand``)."""

    module: Path
    cli_name: str
    fixture: str | None
    floor: FloorVerdict = None
    other_host: OtherHostCommand | None = None


def insertion_line(plugin: PluginView, lines: Sequence[str], class_indent: str) -> int:
    """The line after which a new command goes: the last command's last statement,
    or the class body's last statement for a class with no command yet, advanced
    past any comment line that immediately follows it (no blank line between)
    indented deeper than *class_indent*, the class body's own indentation. Such a
    comment sits at the command body's own indentation, so it reads as that
    command's trailing comment, not the start of the new stub's body."""
    at = plugin.commands[-1].span.end if plugin.commands else plugin.class_span.end
    class_level = len(class_indent)
    while at < len(lines):
        line = lines[at]
        indent = len(line) - len(line.lstrip(" \t"))
        if not line.strip().startswith("#") or indent <= class_level:
            break
        at += 1
    return at


def _reindented(lines: Sequence[str], unit: str) -> list[str]:
    """*lines*, each rendered at some multiple of ``pysrc.INDENT_STEP`` spaces, with
    every multiple of that many leading spaces replaced by that many repeats of
    *unit*: the class body's own indentation, which need not be spaces."""
    if unit == " " * INDENT_STEP:
        return list(lines)
    reindented = []
    for line in lines:
        stripped = line.lstrip(" ")
        level = (len(line) - len(stripped)) // INDENT_STEP
        reindented.append(unit * level + stripped)
    return reindented


def _command_names(plugin: PluginView) -> set[str]:
    """Every name a real (non-group) command already registers, plus the reserved
    names every plugin has. policy.RESERVED_COMMAND_NAMES is also checked by
    plan_command, called below before this function; seeded here too, so this
    collision check stays correct on its own if that call order ever changes.
    Split from a group by CommandView.group, never by whether endpoint is set:
    a hand-written command can carry no endpoint= and is still a command."""
    taken: set[str] = set(policy.RESERVED_COMMAND_NAMES)
    for command in plugin.commands:
        if not command.group:
            taken.add(command.method)
            taken.add(command.cli_name)
    return taken


def _group_names(plugin: PluginView) -> set[str]:
    """Every name a command group (a decorated nested class) already registers:
    its Python identifier and its CLI name."""
    names: set[str] = set()
    for command in plugin.commands:
        if command.group:
            names.add(command.method)
            names.add(command.cli_name)
    return names


def _body_starts_new_line(original: str, klass: ast.ClassDef) -> bool:
    """Whether a ``NEWLINE`` token (the end of the header's own logical line)
    lies between the class header's depth-zero colon and the first token of
    ``klass.body[0]``: the only shape the inserter can re-indent a stub into.
    Decided from tokens, not text, so a redundant backslash inside the
    header's parentheses (already implied by the open paren) and one ending
    a trailing comment never read as a real continuation: neither emits a
    token the tokenizer treats as joining two lines, and a ``NEWLINE`` still
    separates the header from the body in both cases."""
    header_start = (klass.lineno, klass.col_offset)
    body_start = (klass.body[0].lineno, klass.body[0].col_offset)
    depth = 0
    seen_header_colon = False
    for tok in tokenize.generate_tokens(io.StringIO(original).readline):
        if tok.start < header_start:
            continue
        if tok.start >= body_start:
            break
        if tok.type == tokenize.OP:
            if tok.string in "([{":
                depth += 1
            elif tok.string in ")]}":
                depth -= 1
            elif tok.string == ":" and depth == 0:
                seen_header_colon = True
        elif seen_header_colon and tok.type == tokenize.NEWLINE:
            return True
    return False


def _layout_refusal(module_path: str) -> str:
    """The one-line refusal for a class whose body shares a line with its
    header: the stub inserter only knows how to re-indent a stub to an
    existing body line's own indentation, which a header-line body has none
    of."""
    return (
        f"{module_path}: the stub does not fit this class's layout (its body starts "
        f"on the class header's line); add a command by hand."
    )


def _command_reading(source: str, stem: str) -> str:
    """The method in *source* that passes ``document="<stem>"``, or a description
    when none does."""
    reader = None
    for line in source.splitlines():
        defined = re.match(r"\s*def (\w+)\(", line)
        if defined:
            reader = defined.group(1)
        if f'document="{stem}"' in line and reader is not None:
            return reader
    return "no command of this module"


def _document_to_write(path: Path, source: str, identifier: str) -> bool:
    """Whether the GraphQL document file at *path* is to be written: not when a file
    of that exact name is there (the same operation on the same path, or one an
    author edited, which the stub then reads as it is).

    Raises:
        CommandInsertError: a file whose name differs from *path*'s in case alone is
            there, which a case-insensitive filesystem would overwrite.
    """
    # _probe, not is_dir(): a pathlib predicate raises under an untraversable
    # directory before Python 3.14 and returns False from 3.14 (#218).
    if _probe(path.parent) != "dir":
        return True
    for existing in path.parent.iterdir():
        if existing.name == path.name:
            return False
        if existing.name.casefold() == path.name.casefold():
            reader = _command_reading(source, existing.stem)
            raise CommandInsertError(
                f"{existing}: {identifier} would write its GraphQL document to "
                f"{path.name}, a name that differs from this file's in case alone, which "
                f"{reader} reads; rename one of the two files and the document= its "
                "command passes."
            )
    return True


def _refuse_case_twin(path: Path, planned: Collection[Path], identifier: str) -> None:
    """Refuse *path* when one of the *planned* documents differs from it in case alone:
    :func:`_document_to_write`'s rule, for files not written yet."""
    for other in planned:
        if other != path and str(other).casefold() == str(path).casefold():
            raise CommandInsertError(
                f"{identifier} would write its GraphQL document to {path.name}, a name that "
                f"differs in case alone from {other.name}, which another of these commands "
                "writes; add one, rename its file and the document= its command passes, then "
                "add the other."
            )


def _refuse_taken_name(plugin: PluginView, tree: ast.Module, command: PlannedCommand) -> None:
    name = command.name_pin or command.registered_name
    candidates = {command.identifier, command.registered_name}
    if candidates & _group_names(plugin):
        raise CommandInsertError(
            f"{plugin.module_path}: a command group already registers {name!r}."
        )
    if candidates & _command_names(plugin):
        raise CommandInsertError(f"{plugin.module_path} already has a command named {name!r}.")
    if command.identifier in plugin.class_names:
        raise CommandInsertError(
            f"{plugin.module_path}: the plugin class already defines {name!r}."
        )
    if binds_name(tree, command.identifier):
        raise CommandInsertError(
            f"{plugin.module_path}: the module already binds {command.identifier!r} at top level."
        )


def add_command(
    root: Path, entry_point: str, d: RunDigest, selection: CommandSelection
) -> AddedCommand:
    """:func:`add_commands` for one *selection*."""
    (added,) = add_commands(root, entry_point, d, (selection,))
    return added


def add_commands(
    root: Path, entry_point: str, d: RunDigest, selections: Sequence[CommandSelection]
) -> tuple[AddedCommand, ...]:
    """Add a stub for each of *selections*, in that order, to the plugin whose
    entry-point name is *entry_point*, the one identity ``gp plugin info --json``
    reports for it. Every stub is planned before anything is written, and they are
    written together, so a refusal of one leaves the project as it was.

    Raises:
        CommandInsertError: The target plugin's module is defective, no entry
            point has that name, the command name is taken (as a method name, a
            CLI name, or a name the module already binds at top level), two of
            the selections write GraphQL documents whose names differ in case alone, the
            plugin class's body starts on the ``class`` line, or the module's
            imports are in a shape ``with_import`` does not place into.
        CommandSelectionError: See :func:`planned_commands`.
        NotAPluginProjectError: *root* is not a plugin project.
        PluginProjectError: See :func:`read_project`.
        ScaffoldWriteError: The write failed; the module was restored first, or
            the error names it as left changed.
    """
    view = require_plugin_project(root)
    plugin = view.plugin(entry_point)
    if isinstance(plugin, PluginDefect):
        raise CommandInsertError(plugin.message)
    if plugin is None:
        names = ", ".join(
            sorted({p.entry_point for p in view.plugins} | {d.entry_point for d in view.defects})
        )
        raise CommandInsertError(
            f"No plugin has the entry-point name {entry_point!r} in {root}; "
            f"its entry points are: {names}."
        )
    commands = planned_commands(d, selections)
    module = root / plugin.module_path
    original = read_original(module)
    tree = ast.parse(original)
    for command in commands:
        _refuse_taken_name(plugin, tree, command)
    klass = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == plugin.class_name
    )
    if not klass.body:
        raise CommandInsertError(_layout_refusal(plugin.module_path))
    lines = source_lines(original)
    first_body_line = lines[klass.body[0].lineno - 1]
    indent_unit = first_body_line[: len(first_body_line) - len(first_body_line.lstrip(" \t"))]
    if not _body_starts_new_line(original, klass):
        raise CommandInsertError(_layout_refusal(plugin.module_path))
    has_helper = GRAPHQL_HELPER in plugin.class_names
    all_rendered: list[RenderedCommand] = []
    stub_lines: list[str] = []
    documents: dict[Path, str] = {}
    for command in commands:
        rendered = render_command(command, d, plugin.base_url, has_helper=has_helper)
        all_rendered.append(rendered)
        if rendered.helper:
            # A GraphQL command in a class without the transport gains it beside the stub.
            stub_lines += ["", *_reindented(rendered.helper, indent_unit)]
            has_helper = True
        stub_lines += ["", *_reindented(rendered.lines, indent_unit)]
        for where, content in rendered.files:
            path = module.parent / where
            _refuse_case_twin(path, documents, command.identifier)
            if _document_to_write(path, original, command.identifier):
                documents[path] = content
    at = insertion_line(plugin, lines, indent_unit)
    text = joined_like(original, [*lines[:at], *stub_lines, *lines[at:]])
    first_party = view.first_party_packages
    try:
        for imported_from, name in dict.fromkeys(i for r in all_rendered for i in r.imports):
            text = with_import(text, imported_from, name, first_party=first_party)
    except ImportPlacementError as exc:
        raise CommandInsertError(f"{plugin.module_path}: {exc}") from exc
    except SyntaxError as exc:
        raise CommandInsertError(
            f"{plugin.module_path}: does not parse after the stubs are placed ({exc.msg})."
        ) from exc
    floor, floor_changes = planned_graftpunk_floor(root)
    apply_changes(
        [
            PlannedChange(module, text, original=original, validate=validate_python),
            *(PlannedChange(path, content) for path, content in documents.items()),
            *floor_changes,
        ]
    )
    return tuple(
        AddedCommand(
            module=module,
            cli_name=command.registered_name,
            fixture=(
                None if rendered.fixture is None else f"{plugin.fixtures_root}{rendered.fixture}"
            ),
            floor=floor,
            other_host=rendered.other_host,
        )
        for command, rendered in zip(commands, all_rendered, strict=True)
    )
