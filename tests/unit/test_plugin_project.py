"""The one reader of a plugin project and its structural view (graft skill spec,
2026-09-21, "One owner for what plugin project is this directory")."""

from __future__ import annotations

import ast
import errno
import os
import shutil
import subprocess
import sys
import textwrap
import warnings
from dataclasses import fields
from pathlib import Path
from types import MappingProxyType

import pytest

from graftpunk.devtools import plugin_check as plugin_check_module
from graftpunk.devtools import plugin_project as plugin_project_module
from graftpunk.devtools.plugin_project import (
    NOT_A_DIRECTORY,
    NOT_A_REGULAR_FILE,
    CommandView,
    NotAPluginProjectError,
    PluginDefect,
    PluginProjectError,
    PluginView,
    ProjectView,
    RequirementStatus,
    Span,
    classify,
    read_project,
    require_plugin_project,
    unreadable_file_message,
)
from graftpunk.devtools.scaffold import policy
from graftpunk.devtools.scaffold import upgrade as upgrade_module
from graftpunk.devtools.scaffold.policy import (
    PROJECT_REQUIREMENTS,
    ProjectRequirement,
    fixtures_root,
    module_name_for,
)
from graftpunk.devtools.scaffold.project import write_scaffold
from graftpunk.devtools.scaffold.pysrc import with_import
from graftpunk.devtools.scaffold.render import ScaffoldSpec, fixtures_root_for
from graftpunk.har.digest import DigestSource, Endpoint, RunDigest, ShapeNode


def _endpoint(template: str) -> Endpoint:
    return Endpoint(
        host="myshop.example",
        template=template,
        methods=("GET",),
        count=1,
        statuses=(200,),
        content_type="application/json",
        query_params={},
        body_params={},
        body_kind="none",
        shape=ShapeNode(kind="object", children={"id": ShapeNode(kind="number")}),
        custom_headers=(),
        examples=(),
    )


def _digest(*templates: str) -> RunDigest:
    return RunDigest(
        source=DigestSource(har_path=Path("network.har"), session="myshop", run_id="run-1"),
        primary_host="myshop.example",
        hosts={"myshop.example": 1},
        endpoints=tuple(_endpoint(t) for t in templates),
        login=(),
        login_forms=(),
        tokens=(),
        cookies=(),
        dropped={"static": 0, "third_party": 0, "error": 0, "other_scheme": 0},
    )


def _generate(root: Path, name: str = "myshop", *templates: str) -> None:
    write_scaffold(
        root,
        ScaffoldSpec(
            name=name,
            mode="new_project",
            backend="nodriver",
            base_url="https://myshop.example",
            digest=_digest(*(templates or ("/api/orders", "/api/orders/{order_id}"))),
        ),
    )


_HAND_WRITTEN_PYPROJECT = """\
[project]
name = "graftpunk-myshop"

[project.entry-points."graftpunk.plugins"]
myshop = "graftpunk_myshop.plugin:MyshopPlugin"
"""

_HAND_WRITTEN_MODULE = """\
from graftpunk.plugins import CommandContext, SitePlugin, command


class MyshopPlugin(SitePlugin):
    site_name = "myshop"
    base_url = "https://myshop.example"

    @command(help="List orders")
    def orders(self, ctx: CommandContext) -> dict:
        return ctx.request_json("GET", "/api/orders", role="xhr")
"""


def _hand_written(root: Path, module: str = _HAND_WRITTEN_MODULE) -> Path:
    (root / "pyproject.toml").write_text(_HAND_WRITTEN_PYPROJECT)
    package = root / "src" / "graftpunk_myshop"
    package.mkdir(parents=True)
    (package / "plugin.py").write_text(module)
    return package / "plugin.py"


class TestClassify:
    def test_no_pyproject_is_empty(self, tmp_path: Path) -> None:
        (tmp_path / "notes.txt").write_text("not a project")
        assert classify(tmp_path) == "empty"
        assert read_project(tmp_path) == ProjectView(
            directory="empty",
            plugins=(),
            defects=(),
            requirements={},
            requirement_set=PROJECT_REQUIREMENTS,
            test_markers=(),
            fixtures_tree_present=False,
        )

    def test_a_pyproject_with_the_group_is_a_plugin(self, tmp_path: Path) -> None:
        _hand_written(tmp_path)
        assert classify(tmp_path) == "plugin"

    def test_a_pyproject_without_the_group_is_foreign(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "other"\n')
        assert classify(tmp_path) == "foreign"
        assert read_project(tmp_path).plugins == ()

    def test_a_pyproject_that_is_a_directory_is_refused_not_read_as_empty(
        self, tmp_path: Path
    ) -> None:
        """A wrong pyproject.toml path must not read as "empty" (create mode),
        the same rule a missing --dir gets."""
        (tmp_path / "pyproject.toml").mkdir()
        with pytest.raises(PluginProjectError, match="exists but is not a regular file"):
            classify(tmp_path)
        with pytest.raises(PluginProjectError, match="exists but is not a regular file"):
            read_project(tmp_path)

    def test_a_dangling_pyproject_symlink_is_refused_not_read_as_empty(
        self, tmp_path: Path
    ) -> None:
        """A dangling symlink `lexists` but not `exists`: reading "empty" from
        it would let gp plugin new overwrite the link instead of refusing."""
        (tmp_path / "pyproject.toml").symlink_to(tmp_path / "nonexistent.toml")
        with pytest.raises(PluginProjectError, match="exists but is not a regular file"):
            classify(tmp_path)
        with pytest.raises(PluginProjectError, match="exists but is not a regular file"):
            read_project(tmp_path)


class TestReadProjectRefusesABadDirectory:
    """A mistyped --dir reads as "empty" (create mode) otherwise, instead of a
    refusal; every one of info/check/add-command/upgrade routes through
    read_project or require_plugin_project, so the refusal belongs here."""

    def test_a_directory_that_does_not_exist_is_refused(self, tmp_path: Path) -> None:
        missing = tmp_path / "nonexistent"
        with pytest.raises(PluginProjectError, match="no such directory"):
            read_project(missing)

    def test_a_path_that_is_a_regular_file_is_refused(self, tmp_path: Path) -> None:
        not_a_dir = tmp_path / "plain_file"
        not_a_dir.write_text("not a directory")
        with pytest.raises(PluginProjectError, match="not a directory"):
            read_project(not_a_dir)

    def test_classify_shares_the_same_guard_for_a_missing_directory(self, tmp_path: Path) -> None:
        """classify is read_project's own classifier (exported in __all__), so
        the two public entry points of the one reader must not disagree on
        the same bad --dir."""
        missing = tmp_path / "nonexistent"
        with pytest.raises(PluginProjectError, match="no such directory"):
            classify(missing)

    def test_classify_shares_the_same_guard_for_a_regular_file(self, tmp_path: Path) -> None:
        not_a_dir = tmp_path / "plain_file"
        not_a_dir.write_text("not a directory")
        with pytest.raises(PluginProjectError, match="not a directory"):
            classify(not_a_dir)


class TestRequirePluginProject:
    """The one owner of "this directory must be a plugin project": insert, upgrade,
    and check all ask it, so they refuse with one type and one message."""

    def test_a_plugin_project_is_returned(self, tmp_path: Path) -> None:
        _hand_written(tmp_path)
        assert require_plugin_project(tmp_path) == read_project(tmp_path)

    @pytest.mark.parametrize("kind", ["empty", "foreign"])
    def test_anything_else_is_refused_naming_its_classification(
        self, tmp_path: Path, kind: str
    ) -> None:
        if kind == "foreign":
            (tmp_path / "pyproject.toml").write_text('[project]\nname = "other"\n')
        expected = rf"not a graftpunk plugin project \({kind}\)"
        with pytest.raises(NotAPluginProjectError, match=expected):
            require_plugin_project(tmp_path)


class TestTheView:
    def test_the_view_has_exactly_the_fields_its_section_lists(self) -> None:
        """Copied from the spec's list, so a second enumeration cannot drift from it."""
        assert [f.name for f in fields(ProjectView)] == [
            "directory",
            "plugins",
            "defects",
            "requirements",
            "requirement_set",
            "test_markers",
            "fixtures_tree_present",
            "fixtures_tree_blocked",
            "first_party_packages",
            "member_roots",
            "suite_conftest",
            "first_root",
        ]
        assert [f.name for f in fields(PluginDefect)] == ["entry_point", "module_path", "message"]
        assert [f.name for f in fields(PluginView)] == [
            "entry_point",
            "module_path",
            "class_name",
            "class_span",
            "site_name",
            "base_url",
            "commands",
            "markers",
            "fixtures_root",
            "class_names",
            "aliases",
            "aliases_line",
            "session_name",
            "suite_member",
            "fixtures_dir_unread",
        ]
        assert [f.name for f in fields(CommandView)] == ["method", "span", "keywords", "group"]

    @pytest.mark.parametrize(
        "module",
        [
            "from graftpunk.plugins import SitePlugin\n",
            (
                "from graftpunk.plugins import SitePlugin\n\n\n"
                'class A(SitePlugin):\n    site_name = "a"\n\n\n'
                'class B(SitePlugin):\n    site_name = "b"\n'
            ),
        ],
        ids=["zero_classes", "two_classes"],
    )
    def test_every_defects_message_begins_with_its_own_module_path(
        self, tmp_path: Path, module: str
    ) -> None:
        """PluginDefect's contract (its message begins with module_path and a
        colon) holds for every shape the reader builds one from, not just the
        two-class case gp plugin check's own test happens to cover."""
        _hand_written(tmp_path, module)
        (defect,) = read_project(tmp_path).defects
        assert defect.message.startswith(f"{defect.module_path}: ")

    def test_fixtures_tree_present_is_true_for_a_generated_project(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        assert read_project(tmp_path).fixtures_tree_present is True

    def test_fixtures_tree_present_is_false_when_the_tree_is_missing(self, tmp_path: Path) -> None:
        """check and upgrade take this fact from the one place the reader
        records it, so the two consumers cannot disagree."""
        _generate(tmp_path)
        shutil.rmtree(tmp_path / "tests" / "fixtures")
        assert read_project(tmp_path).fixtures_tree_present is False

    def test_a_generated_plugin_declares_every_endpoint(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        (plugin,) = read_project(tmp_path).plugins
        assert plugin.entry_point == "myshop"
        assert plugin.module_path == "src/graftpunk_myshop/plugin.py"
        assert plugin.class_name == "MyshopPlugin"
        assert (plugin.site_name, plugin.base_url) == ("myshop", "https://myshop.example")
        assert [c.endpoint for c in plugin.commands] == [
            "GET /api/orders",
            "GET /api/orders/{order_id}",
        ]
        text = (tmp_path / plugin.module_path).read_text().splitlines()
        assert plugin.markers
        assert all("GP-FILL" in text[line - 1] for line in plugin.markers)
        assert plugin.fixtures_root == "tests/fixtures/myshop/"

    def test_a_form_feed_above_a_marker_does_not_shift_its_reported_line(
        self, tmp_path: Path
    ) -> None:
        """str.splitlines() also breaks on a form feed, which is not a line break
        to ast or the tokenizer; the old splitter reported the marker one line
        late here."""
        module = (
            "from graftpunk.plugins import SitePlugin\n"
            "\n"
            "# note\x0c continued\n"
            "\n"
            "class MyshopPlugin(SitePlugin):\n"
            '    site_name = "myshop"\n'
            "    # GP-FILL: something\n"
        )
        _hand_written(tmp_path, module)
        (plugin,) = read_project(tmp_path).plugins
        assert plugin.markers == (7,)

    def test_test_markers_records_gp_fill_in_the_test_module(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        view = read_project(tmp_path)
        assert view.test_markers
        for path, line in view.test_markers:
            assert path == "tests/test_plugin.py"
            text = (tmp_path / path).read_text().splitlines()
            assert "GP-FILL" in text[line - 1]

    def test_a_test_that_looks_for_the_marker_holds_none(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        (tmp_path / "tests" / "extra.py").write_text(
            "def test_nothing_is_left(source):\n"
            '    assert "GP-FILL" not in source\n'
            '    assert not ("GP-FILL" in source)\n'
            '    assert "GP-FILL" not in source  # GP-FILL: something\n'
            '    assert source == "GP-FILL"\n'
            '    assert "GP-FILL: describe" in source\n'
            '    assert "GP-" "FILL" in source  # GP-FILL: something\n'
            '    assert ("GP-"  # GP-FILL: something\n'
            '            "FILL") in source\n'
        )
        found = [n for path, n in read_project(tmp_path).test_markers if path == "tests/extra.py"]
        assert found == [4, 5, 6, 7, 8]

    @pytest.mark.parametrize(
        "line", ["x = " + "+".join(["1"] * 20_000), r'x = "\d"'], ids=["too-deep", "bad-escape"]
    )
    def test_a_test_file_python_objects_to_is_scanned_without_a_word(
        self, tmp_path: Path, line: str
    ) -> None:
        _generate(tmp_path)
        (tmp_path / "tests" / "extra.py").write_text(f"{line}\n# GP-FILL: something\n")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            markers = read_project(tmp_path).test_markers
        assert ("tests/extra.py", 2) in markers
        assert [w for w in caught if w.category is SyntaxWarning] == []

    def test_test_markers_are_not_shifted_by_a_form_feed(self, tmp_path: Path) -> None:
        """As test_a_form_feed_above_a_marker_does_not_shift_its_reported_line,
        for _test_markers's own scan of the tests directory."""
        _generate(tmp_path)
        (tmp_path / "tests" / "extra.py").write_text(
            "# note\x0c continued\n\n# GP-FILL: something\n"
        )
        view = read_project(tmp_path)
        assert ("tests/extra.py", 3) in view.test_markers

    def test_test_markers_skips_a_file_that_does_not_decode(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        (tmp_path / "tests" / "broken.py").write_bytes(b"\xff# GP-FILL: unreadable\n")
        view = read_project(tmp_path)
        assert all(path != "tests/broken.py" for path, _ in view.test_markers)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a 000-mode file")
    def test_test_markers_skips_an_unreadable_file(self, tmp_path: Path) -> None:
        """A permission error, not just a decode error, is skipped rather than
        raised."""
        _generate(tmp_path)
        locked = tmp_path / "tests" / "locked.py"
        locked.write_text("# GP-FILL: unreadable\n")
        locked.chmod(0)
        try:
            view = read_project(tmp_path)
        finally:
            locked.chmod(0o644)
        assert all(path != "tests/locked.py" for path, _ in view.test_markers)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 600-mode directory")
    def test_test_markers_skips_a_module_in_an_unlistable_subdirectory(
        self, tmp_path: Path
    ) -> None:
        """tests/sub at 0o600 is listable (read bit) but not traversable (no
        execute bit): rglob finds test_a.py by name, but stat-ing it to
        check is_file() used to raise PermissionError. It is skipped, not
        raised, the same as an unreadable file; the plugin module's own
        markers still read."""
        _generate(tmp_path)
        sub = tmp_path / "tests" / "sub"
        sub.mkdir()
        (sub / "test_a.py").write_text("# GP-FILL: unreachable\n")
        sub.chmod(0o600)
        try:
            view = read_project(tmp_path)
        finally:
            sub.chmod(0o755)
        assert all(path != "tests/sub/test_a.py" for path, _ in view.test_markers)
        (plugin,) = view.plugins
        assert plugin.markers

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_a_src_with_no_execute_bit_refuses_in_one_line(self, tmp_path: Path) -> None:
        """chmod 000 denies even traversing into src/, so the plugin module
        itself cannot be reached; the reader must refuse in one line, not
        leak the PermissionError as a traceback. The module exists; the
        refusal must say "cannot be read", never "neither ... exists" (which
        would be false), and must name src, the directory to fix: the module
        file's own permissions are fine."""
        _generate(tmp_path)
        src = tmp_path / "src"
        src.chmod(0o000)
        try:
            with pytest.raises(PluginProjectError) as excinfo:
                read_project(tmp_path)
        finally:
            src.chmod(0o755)
        assert str(excinfo.value) == (f"src: cannot be read ({os.strerror(errno.EACCES)}).")

    def test_a_module_path_that_is_a_directory_refuses_as_not_a_regular_file(
        self, tmp_path: Path
    ) -> None:
        """A directory at the module's path exists, so the refusal must say
        "exists but is not a regular file", never "neither ... exists"
        (which would be false: `ls` would show it)."""
        _generate(tmp_path)
        module = tmp_path / "src" / "graftpunk_myshop" / "plugin.py"
        module.unlink()
        module.mkdir()
        with pytest.raises(PluginProjectError) as excinfo:
            read_project(tmp_path)
        assert str(excinfo.value) == (f"src/graftpunk_myshop/plugin.py: {NOT_A_REGULAR_FILE}.")

    def test_a_dangling_symlink_at_the_module_path_refuses_as_not_a_regular_file(
        self, tmp_path: Path
    ) -> None:
        """Same as above, for a dangling symlink at the module's path."""
        _generate(tmp_path)
        module = tmp_path / "src" / "graftpunk_myshop" / "plugin.py"
        module.unlink()
        module.symlink_to(tmp_path / "elsewhere" / "plugin.py")
        with pytest.raises(PluginProjectError) as excinfo:
            read_project(tmp_path)
        assert str(excinfo.value) == (f"src/graftpunk_myshop/plugin.py: {NOT_A_REGULAR_FILE}.")

    @pytest.mark.skipif(os.geteuid() == 0, reason="root lists a 300-mode directory")
    def test_an_unlistable_src_contributes_no_first_party_names(self, tmp_path: Path) -> None:
        """chmod 300 denies listing src/ but still allows traversing to a
        known file inside it: the plugin still reads, but the directory
        contributes no first-party name since it cannot be listed."""
        _generate(tmp_path)
        src = tmp_path / "src"
        src.chmod(0o300)
        try:
            view = read_project(tmp_path)
        finally:
            src.chmod(0o755)
        assert "graftpunk_myshop" not in view.first_party_packages

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_a_root_level_symlink_into_an_unreadable_directory_is_skipped(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """A top-level entry can be a symlink whose target sits under a
        directory without its execute bit: entry.is_dir() used to follow it
        and raise PermissionError; the probe must read it the same as any
        other path it cannot stat, contributing no name, not a traceback."""
        _generate(tmp_path)
        locked = tmp_path_factory.mktemp("locked")
        (locked / "inner").mkdir()
        locked.chmod(0o000)
        (tmp_path / "shared").symlink_to(locked / "inner")
        try:
            view = read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        assert "shared" not in view.first_party_packages

    def test_known_first_party_from_the_new_isort_table_changes_placement(
        self, tmp_path: Path
    ) -> None:
        """[tool.ruff.lint.isort] known-first-party names a module with no
        directory on disk for the scan to find; the placed import must still
        land in the first-party section ruff itself agrees with."""
        _generate(tmp_path)
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text()
            + '\n[tool.ruff.lint.isort]\nknown-first-party = ["myshop_shared"]\n'
        )
        view = read_project(tmp_path)
        assert "myshop_shared" in view.first_party_packages
        text = with_import(
            "import pytest\n",
            "myshop_shared.util",
            "helper",
            first_party=view.first_party_packages,
        )
        assert text == "import pytest\n\nfrom myshop_shared.util import helper\n"
        (tmp_path / "mod.py").write_text(text)
        check = subprocess.run(  # noqa: S603 - argv is fixed, not untrusted input
            [sys.executable, "-m", "ruff", "check", "--select", "I", "mod.py"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert check.returncode == 0, check.stdout + check.stderr

    def test_known_first_party_from_the_legacy_isort_table_changes_placement(
        self, tmp_path: Path
    ) -> None:
        """The legacy [tool.ruff.isort] table, for a project that has not
        migrated to [tool.ruff.lint.isort], is read the same way."""
        _generate(tmp_path)
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text() + '\n[tool.ruff.isort]\nknown-first-party = ["myshop_shared"]\n'
        )
        view = read_project(tmp_path)
        assert "myshop_shared" in view.first_party_packages
        text = with_import(
            "import pytest\n",
            "myshop_shared.util",
            "helper",
            first_party=view.first_party_packages,
        )
        assert text == "import pytest\n\nfrom myshop_shared.util import helper\n"
        (tmp_path / "mod.py").write_text(text)
        check = subprocess.run(  # noqa: S603 - argv is fixed, not untrusted input
            [sys.executable, "-m", "ruff", "check", "--select", "I", "mod.py"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert check.returncode == 0, check.stdout + check.stderr

    def test_test_markers_skips_a_venv_directory(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        marker = tmp_path / "tests" / ".venv" / "x.py"
        marker.parent.mkdir(parents=True)
        marker.write_text("# GP-FILL: unreadable\n")
        view = read_project(tmp_path)
        assert all(not path.startswith("tests/.venv") for path, _ in view.test_markers)

    def test_test_markers_skips_a_directory_named_like_a_python_file(self, tmp_path: Path) -> None:
        """A directory whose name ends in .py matches the *.py glob too; reading
        it as text must not raise."""
        _generate(tmp_path)
        (tmp_path / "tests" / "odd.py").mkdir()
        view = read_project(tmp_path)
        assert all(path != "tests/odd.py" for path, _ in view.test_markers)

    def test_class_names_records_every_top_level_binding(self, tmp_path: Path) -> None:
        module = (
            "from graftpunk.plugins import CommandContext, SitePlugin, command\n\n\n"
            "class MyshopPlugin(SitePlugin):\n"
            '    site_name = "myshop"\n\n'
            "    orders: int = 1\n\n"
            "    def helper(self) -> None:\n"
            "        pass\n\n"
            '    @command(help="List orders")\n'
            "    def orders_command(self, ctx: CommandContext) -> dict:\n"
            "        return {}\n\n"
            '    @command(help="Admin")\n'
            "    class Admin:\n"
            "        pass\n"
        )
        _hand_written(tmp_path, module)
        (plugin,) = read_project(tmp_path).plugins
        assert plugin.class_names == frozenset(
            {"site_name", "orders", "helper", "orders_command", "Admin"}
        )

    def test_class_names_records_an_import_binding(self, tmp_path: Path) -> None:
        module = (
            "from graftpunk.plugins import SitePlugin\n\n\n"
            "class MyshopPlugin(SitePlugin):\n"
            '    site_name = "myshop"\n\n'
            "    import functools\n"
        )
        _hand_written(tmp_path, module)
        (plugin,) = read_project(tmp_path).plugins
        assert "functools" in plugin.class_names

    def test_class_names_records_a_definition_under_except_star(self, tmp_path: Path) -> None:
        """ast.TryStar (a try/except* block, added in Python 3.11, which this
        project's floor is) is walked the same as ast.Try, so a definition
        nested under it is still refused as an add-command name."""
        module = (
            "from graftpunk.plugins import SitePlugin\n\n\n"
            "class MyshopPlugin(SitePlugin):\n"
            '    site_name = "myshop"\n\n'
            "    try:\n"
            "        pass\n"
            "    except* ValueError:\n"
            "        def helper() -> None:\n"
            "            pass\n"
        )
        _hand_written(tmp_path, module)
        (plugin,) = read_project(tmp_path).plugins
        assert "helper" in plugin.class_names

    def test_class_names_records_tuple_unpacking(self, tmp_path: Path) -> None:
        module = (
            "from graftpunk.plugins import SitePlugin\n\n\n"
            "class MyshopPlugin(SitePlugin):\n"
            '    site_name = "myshop"\n\n'
            "    first, second = 1, 2\n"
        )
        _hand_written(tmp_path, module)
        (plugin,) = read_project(tmp_path).plugins
        assert {"first", "second"} <= plugin.class_names

    def test_a_command_group_is_recorded_as_a_command_with_no_endpoint(
        self, tmp_path: Path
    ) -> None:
        module = (
            "from graftpunk.plugins import CommandContext, SitePlugin, command\n\n\n"
            "class MyshopPlugin(SitePlugin):\n"
            '    site_name = "myshop"\n\n'
            '    @command(help="Admin commands")\n'
            "    class Admin:\n"
            '        @command(help="List admins")\n'
            "        def list(self, ctx: CommandContext) -> dict:\n"
            "            return {}\n"
        )
        _hand_written(tmp_path, module)
        (plugin,) = read_project(tmp_path).plugins
        (group,) = plugin.commands
        assert (group.method, group.cli_name, group.endpoint) == ("Admin", "admin", None)
        assert group.group is True
        assert "Admin" in plugin.class_names

    def test_a_plugin_is_found_by_its_entry_point_name(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        view = read_project(tmp_path)
        (plugin,) = view.plugins
        assert view.plugin("myshop") is plugin
        assert view.plugin("nope") is None

    def test_a_hand_written_command_without_a_declaration_reads_none(self, tmp_path: Path) -> None:
        _hand_written(tmp_path)
        (plugin,) = read_project(tmp_path).plugins
        (command,) = plugin.commands
        assert (command.method, command.endpoint) == ("orders", None)
        assert command.keywords == {"help": "List orders"}
        assert command.group is False
        assert plugin.markers == ()

    def test_cli_name_is_the_pinned_name_or_the_kebab_cased_method(self) -> None:
        span = Span(1, 2)
        assert CommandView("api_orders", span, MappingProxyType({})).cli_name == "api-orders"
        pinned = CommandView("by_id", span, MappingProxyType({"name": "order"}))
        assert pinned.cli_name == "order"

    def test_the_view_is_read_only(self, tmp_path: Path) -> None:
        _hand_written(tmp_path)
        view = read_project(tmp_path)
        (command,) = view.plugins[0].commands
        with pytest.raises(TypeError):
            command.keywords["endpoint"] = "GET /api/orders"
        with pytest.raises(TypeError):
            view.requirements["tests/conftest.py:FIXTURES_TREE"] = True

    def test_spans_cover_the_decorator_through_the_body(self, tmp_path: Path) -> None:
        _hand_written(tmp_path)
        (plugin,) = read_project(tmp_path).plugins
        lines = _HAND_WRITTEN_MODULE.splitlines()
        (command,) = plugin.commands
        assert lines[command.span.start - 1].strip().startswith("@command(")
        assert lines[command.span.end - 1].strip().startswith("return ctx.request_json")
        assert lines[plugin.class_span.start - 1].startswith("class MyshopPlugin")
        assert plugin.class_span.end == command.span.end

    @pytest.mark.parametrize("classes", [0, 2])
    def test_a_module_without_exactly_one_plugin_class_is_recorded_not_raised(
        self, tmp_path: Path, classes: int
    ) -> None:
        """A per-plugin defect: the rest of the project still reads, and each
        consumer decides whether the defect stops it."""
        body = "from graftpunk.plugins import SitePlugin\n\n\n" + "".join(
            f"class P{i}(SitePlugin):\n    site_name = 'p{i}'\n\n\n" for i in range(classes)
        )
        _hand_written(tmp_path, body)
        view = read_project(tmp_path)
        assert view.plugins == ()
        (defect,) = view.defects
        assert (defect.entry_point, defect.module_path) == (
            "myshop",
            "src/graftpunk_myshop/plugin.py",
        )
        assert f"exactly one SitePlugin subclass, found {classes}" in defect.message
        assert view.requirements, "the requirements still read"
        assert view.plugin("myshop") == defect

    def test_a_module_that_does_not_parse_is_refused(self, tmp_path: Path) -> None:
        _hand_written(tmp_path, "class (:\n")
        with pytest.raises(PluginProjectError, match="does not parse"):
            read_project(tmp_path)

    def test_a_missing_module_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(_HAND_WRITTEN_PYPROJECT)
        with pytest.raises(PluginProjectError, match="graftpunk_myshop/plugin.py"):
            read_project(tmp_path)


class TestFixturesRoots:
    def test_a_suite_gives_every_plugin_its_own_root(self, tmp_path: Path) -> None:
        _generate(tmp_path, "myshop")
        write_scaffold(
            tmp_path,
            ScaffoldSpec(
                name="widgets",
                mode="new_project",
                backend="nodriver",
                base_url="https://myshop.example",
                digest=_digest("/api/widgets"),
            ),
        )
        roots = {p.site_name: p.fixtures_root for p in read_project(tmp_path).plugins}
        assert roots == {"myshop": "tests/fixtures/myshop/", "widgets": "tests/fixtures/widgets/"}

    @pytest.mark.parametrize("second", [False, True])
    def test_the_rule_gives_the_same_answer_from_the_spec_and_from_the_project(
        self, tmp_path: Path, second: bool
    ) -> None:
        _generate(tmp_path, "myshop")
        name, mode = ("widgets", "add_to_suite") if second else ("myshop", "new_project")
        if second:
            write_scaffold(
                tmp_path,
                ScaffoldSpec(
                    name=name,
                    mode="new_project",
                    backend="nodriver",
                    base_url="https://myshop.example",
                    digest=_digest("/api/widgets"),
                ),
            )
        spec = ScaffoldSpec(
            name=name, mode=mode, backend="nodriver", base_url="https://myshop.example"
        )
        view = next(p for p in read_project(tmp_path).plugins if p.site_name == name)
        assert fixtures_root_for(spec) == view.fixtures_root == fixtures_root(module_name_for(name))

    def test_a_hand_written_single_plugin_project_is_not_a_suite_member(
        self, tmp_path: Path
    ) -> None:
        """A one-entry-point project is never a suite, even when its
        [project].name differs from its package, which is exactly the case a
        hand-written project (the one add-command's enhance mode targets) is
        likely to be in; gp plugin new never produces this shape itself, since
        its first plugin's package always matches the project name."""
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "myshop-plugin"\n\n'
            '[project.entry-points."graftpunk.plugins"]\n'
            'myshop = "graftpunk_myshop.plugin:MyshopPlugin"\n'
        )
        package = tmp_path / "src" / "graftpunk_myshop"
        package.mkdir(parents=True)
        (package / "plugin.py").write_text(
            "from graftpunk.plugins import SitePlugin\n\n\n"
            "class MyshopPlugin(SitePlugin):\n"
            '    site_name = "myshop"\n'
        )
        (plugin,) = read_project(tmp_path).plugins
        assert plugin.fixtures_root == "tests/fixtures/"

    def test_a_first_plugin_generated_before_the_namespaced_layout_reads_as_flat(
        self, tmp_path: Path
    ) -> None:
        """A project gp plugin new wrote before 1.44.0 declares FIXTURES_DIR as the tree
        itself: its first plugin's fixtures are the tree's own files, and stay so (#201)."""
        _generate(tmp_path)
        _flatten_first_plugin(tmp_path)
        view = read_project(tmp_path)
        (plugin,) = view.plugins
        assert plugin.fixtures_root == "tests/fixtures/"
        assert not plugin.suite_member
        assert view.first_root is None

    def test_the_layout_is_the_declared_one_whether_or_not_its_directory_exists(
        self, tmp_path: Path
    ) -> None:
        """A 1.44.0 project whose fixtures directory is missing (removed, or not in a
        clone) still declares the namespaced layout, and reads as it (#201)."""
        _generate(tmp_path)
        shutil.rmtree(tmp_path / "tests" / "fixtures")
        view = read_project(tmp_path)
        assert view.plugins[0].fixtures_root == "tests/fixtures/myshop/"
        assert view.first_root is not None
        assert view.first_root.present is False

    def test_a_project_declaring_no_fixtures_dir_reads_as_the_tree(self, tmp_path: Path) -> None:
        """A hand-written project with no FIXTURES_DIR reads as every first plugin did
        before 1.44.0, even when a directory named for its module exists."""
        _generate(tmp_path)
        (tmp_path / "tests" / "test_plugin.py").write_text("def test_x() -> None:\n    pass\n")
        (plugin,) = read_project(tmp_path).plugins
        assert plugin.fixtures_root == "tests/fixtures/"

    def test_fixtures_dir_is_the_root_and_the_conftest_tree_contains_it(
        self, tmp_path: Path
    ) -> None:
        _generate(tmp_path, "myshop")
        write_scaffold(
            tmp_path,
            ScaffoldSpec(
                name="widgets",
                mode="new_project",
                backend="nodriver",
                base_url="https://myshop.example",
                digest=_digest("/api/widgets"),
            ),
        )
        tree = _assigned(tmp_path / "tests" / "conftest.py", "FIXTURES_TREE")
        for plugin, test_file in (("myshop", "test_plugin.py"), ("widgets", "test_widgets.py")):
            view = next(p for p in read_project(tmp_path).plugins if p.site_name == plugin)
            fixtures_dir = _assigned(tmp_path / "tests" / test_file, "FIXTURES_DIR")
            assert fixtures_dir == tmp_path / view.fixtures_root.rstrip("/")
            assert fixtures_dir.is_relative_to(tree)


def _flatten_first_plugin(root: Path) -> None:
    """Make *root*, a project gp plugin new just wrote, the shape it wrote before
    1.44.0: the first plugin's fixtures are the tree's own files, and its test module
    reads the tree."""
    tree = root / "tests" / "fixtures"
    shutil.rmtree(tree / "myshop")
    (tree / ".gitkeep").write_text("")
    test_module = root / "tests" / "test_plugin.py"
    namespaced = 'FIXTURES_DIR = Path(__file__).parent / "fixtures" / "myshop"\n'
    text = test_module.read_text()
    assert namespaced in text
    test_module.write_text(
        text.replace(namespaced, 'FIXTURES_DIR = Path(__file__).parent / "fixtures"\n')
    )


def _assigned(module: Path, name: str) -> Path:
    """The value of *name*'s module-level Path assignment in *module*, evaluated."""
    for node in ast.parse(module.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return eval(  # noqa: S307 - evaluates the generator's own Path expression
                ast.unparse(node.value), {"Path": Path, "__file__": str(module)}
            )
    raise AssertionError(f"{module} does not assign {name}")


class TestRequirementsAreDecidedStructurally:
    @pytest.mark.parametrize(
        "conftest",
        [
            'from pathlib import Path\nFIXTURES_TREE = Path(__file__).parent / "fixtures"\n'
            "sanitised_fixtures = 1\n",
            "from pathlib import Path\n"
            'FIXTURES_TREE = (\n    Path(__file__).parent\n    / "fixtures"\n)\n'
            "from graftpunk.testing.plugin import fixtures_are_sanitised as sanitised_fixtures\n",
            "from somewhere import FIXTURES_TREE, sanitised_fixtures\n",
            "FIXTURES_TREE, sanitised_fixtures = 1, 2\n",
        ],
    )
    def test_any_module_level_binding_satisfies(self, tmp_path: Path, conftest: str) -> None:
        _generate(tmp_path)
        (tmp_path / "tests" / "conftest.py").write_text(conftest)
        assert _states(tmp_path) == {"bound"}

    @pytest.mark.parametrize(
        "conftest",
        [
            "",
            "from graftpunk.testing.plugin import *\n",
            "if True:\n    FIXTURES_TREE = 1\n    sanitised_fixtures = 2\n",
            "try:\n    from x import FIXTURES_TREE, sanitised_fixtures\n"
            "except ImportError:\n    pass\n",
        ],
    )
    def test_a_star_import_a_conditional_or_nothing_does_not(
        self, tmp_path: Path, conftest: str
    ) -> None:
        _generate(tmp_path)
        (tmp_path / "tests" / "conftest.py").write_text(conftest)
        assert _states(tmp_path) == {"unbound"}

    def test_a_generated_project_satisfies_every_requirement(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        requirements = read_project(tmp_path).requirements
        assert {key: status.state for key, status in requirements.items()} == {
            "tests/conftest.py:FIXTURES_TREE": "bound",
            "tests/conftest.py:sanitised_fixtures": "bound",
        }

    def test_a_requirement_file_that_does_not_parse_is_unreadable_not_raised(
        self, tmp_path: Path
    ) -> None:
        """One broken conftest must not blind info and add-command, which never read
        it: the view records it, upgrade refuses on it, and check reports it."""
        _generate(tmp_path)
        (tmp_path / "tests" / "conftest.py").write_text("def (:\n")
        view = read_project(tmp_path)
        assert view.plugins, "the plugins still read"
        for status in view.requirements.values():
            assert status.state == "unreadable"
            assert status.reason is not None and "does not parse" in status.reason
        assert view.missing_requirements() == ()
        ((path, reason),) = view.unreadable_files()
        assert path == "tests/conftest.py"
        assert reason.startswith("does not parse (")

    def test_a_requirement_file_with_a_bad_byte_is_unreadable_not_raised(
        self, tmp_path: Path
    ) -> None:
        _generate(tmp_path)
        (tmp_path / "tests" / "conftest.py").write_bytes(b"# \xff\n")
        view = read_project(tmp_path)
        assert view.plugins, "the plugins still read"
        for status in view.requirements.values():
            assert status.state == "unreadable"
            assert status.reason is not None and "UTF-8" in status.reason
        ((path, reason),) = view.unreadable_files()
        assert path == "tests/conftest.py"
        assert "UTF-8" in reason

    def test_each_requirement_file_is_parsed_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two requirements live in tests/conftest.py; the reader parses it once and
        both statuses come from that one tree."""
        _generate(tmp_path)
        conftest = (tmp_path / "tests" / "conftest.py").read_text(encoding="utf-8")
        parsed: list[str] = []
        real_parse = ast.parse

        def counting_parse(source: str) -> ast.Module:
            parsed.append(source)
            return real_parse(source)

        monkeypatch.setattr(ast, "parse", counting_parse)
        view = read_project(tmp_path)
        assert parsed.count(conftest) == 1
        assert {status.state for status in view.requirements.values()} == {"bound"}

    def test_requirement_statuses_uses_the_set_it_is_given(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """read_project reads policy.PROJECT_REQUIREMENTS once and passes that
        snapshot to _requirement_statuses; the function computes from the
        argument, not a second live read of the module attribute, so the two
        cannot drift within one call."""
        from graftpunk.devtools.plugin_project import _requirement_statuses

        _generate(tmp_path)
        monkeypatch.setattr(policy, "PROJECT_REQUIREMENTS", ())
        given = (
            ProjectRequirement(
                path="tests/conftest.py",
                name="FIXTURES_TREE",
                statement='FIXTURES_TREE = Path(__file__).parent / "fixtures"',
            ),
        )
        statuses = _requirement_statuses(tmp_path, given)
        assert set(statuses) == {"tests/conftest.py:FIXTURES_TREE"}

    def test_missing_requirements_are_the_unbound_entries_in_declared_order(
        self, tmp_path: Path
    ) -> None:
        _generate(tmp_path)
        (tmp_path / "tests" / "conftest.py").write_text(
            'from pathlib import Path\nFIXTURES_TREE = Path(__file__).parent / "fixtures"\n'
        )
        missing = read_project(tmp_path).missing_requirements()
        assert [r.name for r in missing] == ["sanitised_fixtures"]

    def test_a_directory_that_is_not_a_plugin_project_lacks_nothing(self, tmp_path: Path) -> None:
        assert read_project(tmp_path).missing_requirements() == ()


class TestUnreadableFileMessage:
    """unreadable_file_message builds the one piece of advice gp plugin check's
    finding and gp plugin upgrade's refusal both print for a given reason, so a
    permissions problem, an encoding problem, and a genuine parse failure must
    each get their own words, not the one fallback tail that used to cover all
    three."""

    def test_not_a_directory_is_used_as_given(self) -> None:
        assert unreadable_file_message(NOT_A_DIRECTORY) == NOT_A_DIRECTORY

    def test_not_a_regular_file_gets_move_it_aside_advice(self) -> None:
        assert unreadable_file_message(NOT_A_REGULAR_FILE) == (
            f"{NOT_A_REGULAR_FILE}; move it aside, then run gp plugin upgrade."
        )

    def test_cannot_be_read_gets_permissions_advice_not_the_parse_tail(self) -> None:
        assert unreadable_file_message("cannot be read (Permission denied)") == (
            "cannot be read (Permission denied); fix its permissions, then run gp plugin upgrade."
        )

    def test_not_valid_utf_8_gets_encoding_advice_not_the_parse_tail(self) -> None:
        reason = "not valid UTF-8 ('utf-8' codec can't decode byte 0xff)"
        assert unreadable_file_message(reason) == (
            f"{reason}; save it as UTF-8, then run gp plugin upgrade."
        )

    def test_a_genuine_parse_failure_keeps_the_parse_tail(self) -> None:
        reason = "does not parse (invalid syntax, line 1)"
        assert unreadable_file_message(reason) == (
            f"{reason}; gp plugin upgrade can add its wiring once it parses."
        )


def _states(root: Path) -> set[str]:
    return {status.state for status in read_project(root).requirements.values()}


def test_the_reader_imports_neither_the_writer_nor_the_renderer() -> None:
    """A structural view: it reads policy, never the module that writes the disk or
    the one that renders a project."""
    script = (
        "import sys\n"
        "import graftpunk.devtools.plugin_project\n"
        "print(sorted(m for m in ('graftpunk.devtools.scaffold.write',"
        " 'graftpunk.devtools.scaffold.render') if m in sys.modules))\n"
    )
    result = subprocess.run(  # noqa: S603 - argv is fixed, not untrusted input
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=True
    )
    assert result.stdout.strip() == "[]"


_PROBE_ONLY_NAMES = frozenset({"exists", "lexists", "stat", "lstat", "samefile", "access"})
# String operations that never ask the filesystem what is at a path.
_OS_PATH_ALLOWED_CALLS = frozenset(
    {
        "join",
        "basename",
        "dirname",
        "splitext",
        "split",
        "normpath",
        "relpath",
        "sep",
        "expanduser",
        # Reads the current directory, never what is at the path.
        "abspath",
    }
)


def _is_probe_only_attribute(name: str) -> bool:
    """True for an attribute call's name the guard bans outright: any
    ``is_*`` predicate (``is_fifo``, ``is_mount``, ``is_dir``, and any
    future sibling, not a fixed list of the ones a past finding named) or
    one of the exact names in ``_PROBE_ONLY_NAMES``. Scoped to attribute
    calls (``candidate.is_fifo()``): a bare function named ``is_whatever``
    that is not a filesystem predicate is not one of these just for
    sharing the prefix."""
    return name.startswith("is_") or name in _PROBE_ONLY_NAMES


def _is_os_path_attribute(node: ast.expr) -> bool:
    """True when *node* is the attribute access ``os.path``."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "path"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _names_imported_from_os_path(tree: ast.Module) -> set[str]:
    """Every local name a ``from os.path import ...`` statement anywhere in
    *tree* binds (the alias, when it has one), so a bare call to an
    imported ``isfile`` is told apart from an unrelated function of the
    same name."""
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os.path":
            for alias in node.names:
                imported.add(alias.asname or alias.name)
    return imported


def _calls_outside_probe(tree: ast.Module) -> list[tuple[int, str]]:
    """Every call in *tree* banned outside the one probe ``_probe`` allows,
    as (line, name): an attribute call whose name starts with ``is_`` or is
    one of ``_PROBE_ONLY_NAMES``; any ``os.path.<name>(...)`` call other
    than the pure string functions in ``_OS_PATH_ALLOWED_CALLS``; or a bare
    call to a name in ``_PROBE_ONLY_NAMES`` or bound by a
    ``from os.path import`` and not in the allowed set. A second filesystem
    presence/kind check sitting outside the one probe plugin_project.py
    allows."""
    violations: list[tuple[int, str]] = []
    imported = _names_imported_from_os_path(tree)

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            func = node.func
            name: str | None = None
            banned = False
            if isinstance(func, ast.Attribute):
                name = func.attr
                banned = _is_probe_only_attribute(name) or (
                    _is_os_path_attribute(func.value) and name not in _OS_PATH_ALLOWED_CALLS
                )
            elif isinstance(func, ast.Name):
                name = func.id
                banned = name in _PROBE_ONLY_NAMES or (
                    name in imported and name not in _OS_PATH_ALLOWED_CALLS
                )
            if banned and (not self.stack or self.stack[-1] != "_probe"):
                violations.append((node.lineno, name or ""))
            self.generic_visit(node)

    _Visitor().visit(tree)
    return violations


def test_only_probe_calls_exists_is_dir_is_file_is_symlink_lstat_or_stat() -> None:
    """``_probe`` is the one place in this module allowed to ask the filesystem
    what is at a path; a later edit that adds a second ``.exists()``,
    ``.is_dir()``, ``.is_file()``, ``.is_symlink()``, ``.lstat()``, or
    ``.stat()`` call anywhere else reintroduces the PermissionError-as-traceback
    bug an untraversable ancestor causes at any site that asks a filesystem
    question of its own."""
    source = Path(plugin_project_module.__file__).read_text()
    violations = _calls_outside_probe(ast.parse(source))
    assert violations == []


@pytest.mark.parametrize(
    "module",
    ["graftpunk.devtools.scaffold.project", "graftpunk.devtools.scaffold.insert"],
)
def test_the_scaffold_writers_ask_the_filesystem_through_the_probe(module: str) -> None:
    """write_scaffold and the command inserter decide from what is at a path too, so
    they ask plugin_project's ``_probe`` and never a pathlib predicate, whose
    answer under an untraversable directory differs by Python version (#218)."""
    import importlib

    source = Path(importlib.import_module(module).__file__ or "").read_text()
    assert _calls_outside_probe(ast.parse(source)) == []


def test_the_probe_guard_bans_every_is_underscore_predicate_and_an_os_path_import() -> None:
    """The guard does not chase names one at a time: any ``is_*`` attribute
    call (``is_fifo``, not just the ones already hit in review), any
    ``os.path.<name>(...)`` call, and a name bound by ``from os.path import``
    and then called bare are all banned outside ``_probe``, not only the
    exact names a past finding happened to name."""
    source = textwrap.dedent(
        """
        from os.path import isfile

        def check(candidate, p):
            candidate.is_fifo()
            os.path.ismount(p)
            isfile(p)
        """
    )
    violations = _calls_outside_probe(ast.parse(source))
    assert {name for _, name in violations} == {"is_fifo", "ismount", "isfile"}


def test_the_probe_guard_allows_the_pure_string_os_path_functions() -> None:
    """``os.path.join`` and its siblings never ask the filesystem anything;
    the guard's ``os.path`` ban exempts them by name, outside the probe."""
    source = textwrap.dedent(
        """
        def build(a, b):
            os.path.join(a, b)
            os.path.basename(a)
            os.path.dirname(a)
            os.path.splitext(a)
            os.path.split(a)
            os.path.normpath(a)
            os.path.relpath(a, b)
        """
    )
    assert _calls_outside_probe(ast.parse(source)) == []


def test_the_probe_guard_still_allows_the_probe_itself() -> None:
    """Every banned call is still allowed inside ``_probe``, the one
    function the guard exempts."""
    source = textwrap.dedent(
        """
        def _probe(path):
            path.stat()
            path.lstat()
            os.path.ismount(path)
            path.is_fifo()
        """
    )
    assert _calls_outside_probe(ast.parse(source)) == []


# Every phrase FINDING_ADVICE or unreadable_file_message keys on, named by its
# own constant and the module that assigns it: the one vocabulary a message
# built in any of the three files below is allowed to use, by interpolating
# the constant rather than retyping the words.
_GUARDED_PHRASES: dict[str, tuple[object, str]] = {
    "CANNOT_BE_READ": (plugin_project_module, plugin_project_module.CANNOT_BE_READ),
    "NOT_VALID_UTF8": (plugin_project_module, plugin_project_module.NOT_VALID_UTF8),
    "DOES_NOT_PARSE": (plugin_project_module, plugin_project_module.DOES_NOT_PARSE),
    "NOT_A_DIRECTORY_PHRASE": (
        plugin_project_module,
        plugin_project_module.NOT_A_DIRECTORY_PHRASE,
    ),
    "NOT_A_REGULAR_FILE_PHRASE": (
        plugin_project_module,
        plugin_project_module.NOT_A_REGULAR_FILE_PHRASE,
    ),
    "EXACTLY_ONE": (plugin_project_module, plugin_project_module.EXACTLY_ONE),
    "GP_FILL_MARKER": (policy, policy.GP_FILL_MARKER),
    "_CREATES_IT": (plugin_check_module, plugin_check_module._CREATES_IT),
    "_ADDS_IT": (plugin_check_module, plugin_check_module._ADDS_IT),
    "_SCOPES_IT": (plugin_check_module, plugin_check_module._SCOPES_IT),
    "_WRITE_IT_LITERAL": (plugin_check_module, plugin_check_module._WRITE_IT_LITERAL),
    "_RENAME_OR_REMOVE": (plugin_check_module, plugin_check_module._RENAME_OR_REMOVE),
    "_SPELL_FIXTURES_DIR": (plugin_check_module, plugin_check_module._SPELL_FIXTURES_DIR),
}


def test_the_guarded_phrases_are_exactly_the_finding_advice() -> None:
    """The guard below checks the phrases ``FINDING_ADVICE`` holds, no fewer: a
    phrase added there without an entry here would go unguarded."""
    guarded = {phrase for _owner, phrase in _GUARDED_PHRASES.values()}
    assert guarded == set(plugin_check_module.FINDING_ADVICE)


def _is_docstring(node: ast.Constant, tree: ast.Module) -> bool:
    """Whether *node* is the literal of a module, class, or function docstring
    (the first statement of some body in *tree*): prose explaining a reason in
    the guarded vocabulary is not a message built by retyping it, so a
    docstring is not this guard's business."""
    for parent in ast.walk(tree):
        body = getattr(parent, "body", None)
        if (
            isinstance(body, list)
            and body
            and isinstance(body[0], ast.Expr)
            and body[0].value is node
        ):
            return True
    return False


def _phrase_violations(
    tree: ast.Module, phrases: dict[str, str], owned: frozenset[str]
) -> list[tuple[int, str, str]]:
    """Every string literal or f-string constant fragment in *tree* that
    contains one of *phrases*' values, as (line, name, text): excepting a
    docstring (see :func:`_is_docstring`) and the literal of a module-level
    ``NAME = "..."`` assignment of a name in *owned* (the names *tree*'s own
    module assigns), which is the one place each phrase is allowed to be
    spelled out. A same-named assignment anywhere else (a function body, or
    another module shadowing an import) is a retyped copy, not the owner."""
    exempt_ids = {
        id(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in owned
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }
    violations: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in exempt_ids
            and not _is_docstring(node, tree)
        ):
            for name, phrase in phrases.items():
                if phrase in node.value:
                    violations.append((node.lineno, name, node.value))
    return violations


@pytest.mark.parametrize(
    "module",
    [plugin_project_module, plugin_check_module, upgrade_module],
    ids=lambda m: m.__name__.rsplit(".", 1)[-1],
)
def test_no_message_retypes_a_guarded_phrase(module: object) -> None:
    """A message built in ``plugin_project.py``, ``plugin_check.py``, or
    ``scaffold/upgrade.py`` by retyping one of ``_GUARDED_PHRASES`` instead of
    interpolating its constant drifts silently the moment the constant is
    reworded: this is the test that would have failed on every retyped site
    before each was fixed to interpolate instead."""
    source = Path(module.__file__).read_text()  # type: ignore[attr-defined]
    phrases = {name: phrase for name, (_owner, phrase) in _GUARDED_PHRASES.items()}
    owned = frozenset(
        name for name, (owner, _phrase) in _GUARDED_PHRASES.items() if owner is module
    )
    violations = _phrase_violations(ast.parse(source), phrases, owned)
    assert violations == []


# The strerror text for ELOOP and EACCES on this platform, used by every
# self-loop and locked-target case below instead of a guessed literal.
_LOOP_STRERROR = os.strerror(errno.ELOOP)
_EACCES_STRERROR = os.strerror(errno.EACCES)

# The one `_probe` caller with no case in TestUnfollowableSymlink below,
# mapped to why.
_PROBE_CALLER_EXEMPTIONS = {
    "_blocked_path": (
        "it maps an unfollowable symlink to the wrong-kind reason "
        "(NOT_A_DIRECTORY or NOT_A_REGULAR_FILE), never the unfollowable kind "
        "itself; its cases are the locked-directory and self-loop tests in "
        "test_plugin_check.py"
    ),
}


def _probe_callers(tree: ast.Module) -> frozenset[str]:
    """The name of the nearest enclosing function for every direct call to
    ``_probe`` in *tree*."""
    callers: set[str] = set()

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Name) and node.func.id == "_probe" and self.stack:
                callers.add(self.stack[-1])
            self.generic_visit(node)

    _Visitor().visit(tree)
    return callers


def test_every_probe_caller_is_covered_by_an_unfollowable_symlink_case() -> None:
    """Every function the AST walk finds calling ``_probe`` directly (except a
    name in ``_PROBE_CALLER_EXEMPTIONS``) must have at least two methods on
    ``TestUnfollowableSymlink`` named ``test_<name without its leading
    underscore>_...``: one for a locked target, one for a self-loop. The
    check runs against the caller name the walk itself found, not a
    hand-kept set a new caller's name could be added to without writing
    either case, so a new ``_probe`` call site with no case fails here."""
    source = Path(plugin_project_module.__file__).read_text()
    callers = _probe_callers(ast.parse(source))
    case_names = [name for name in vars(TestUnfollowableSymlink) if name.startswith("test_")]
    for caller in callers:
        if caller in _PROBE_CALLER_EXEMPTIONS:
            continue
        prefix = f"test_{caller.lstrip('_')}_"
        matches = [name for name in case_names if name.startswith(prefix)]
        # Whole underscore-separated words, so "blocked" is not "locked", and
        # two distinct cases, so one name holding both words is not both.
        locked = {name for name in matches if "locked" in name.split("_")}
        loops = {name for name in matches if "loop" in name.split("_")}
        assert locked and loops and locked.isdisjoint(loops), (
            f"{caller} calls _probe directly but TestUnfollowableSymlink has no "
            f"locked-target case and loop case among {matches}; add both, named {prefix}..."
        )


def _locked_target(
    tmp_path_factory: pytest.TempPathFactory, link: Path, *, is_dir: bool, text: str = ""
) -> Path:
    """A symlink at *link* into a mode-000 directory: following it raises
    ``PermissionError``. Returns the locked directory so the caller can
    ``chmod`` it back after use."""
    locked = tmp_path_factory.mktemp("locked")
    target = locked / "real"
    if is_dir:
        target.mkdir()
    else:
        target.write_text(text)
    locked.chmod(0o000)
    link.symlink_to(target)
    return locked


def _loop(link: Path) -> None:
    """A self-loop symlink at *link*: following it raises ``OSError(ELOOP)``."""
    link.symlink_to(link.name)


@pytest.mark.usefixtures("gp_logging")
class TestUnfollowableSymlink:
    """``_probe``'s ``"unfollowable"`` kind: a symlink whose own ``lstat``
    succeeds but whose follow-up ``stat`` raises ``OSError``, carrying the
    reason. One locked-directory case and one self-loop case per direct
    ``_probe`` caller (``_blocked_path`` excepted; see
    test_every_probe_caller_is_covered_by_an_unfollowable_symlink_case)."""

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_require_directory_names_a_locked_target(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        link = tmp_path / "link"
        locked = _locked_target(tmp_path_factory, link, is_dir=True)
        try:
            with pytest.raises(PluginProjectError) as excinfo:
                read_project(link)
        finally:
            locked.chmod(0o755)
        assert str(excinfo.value) == f"{link}: cannot be followed ({_EACCES_STRERROR})."

    def test_require_directory_names_a_self_loop(self, tmp_path: Path) -> None:
        link = tmp_path / "link"
        _loop(link)
        with pytest.raises(PluginProjectError) as excinfo:
            read_project(link)
        assert str(excinfo.value) == f"{link}: cannot be followed ({_LOOP_STRERROR})."

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_load_pyproject_names_a_locked_target(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        locked = _locked_target(tmp_path_factory, pyproject, is_dir=False)
        try:
            with pytest.raises(PluginProjectError) as excinfo:
                read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        assert str(excinfo.value) == f"{pyproject}: cannot be followed ({_EACCES_STRERROR})."

    def test_load_pyproject_names_a_self_loop(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        _loop(pyproject)
        with pytest.raises(PluginProjectError) as excinfo:
            read_project(tmp_path)
        assert str(excinfo.value) == f"{pyproject}: cannot be followed ({_LOOP_STRERROR})."

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_module_file_names_a_locked_target(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        (tmp_path / "pyproject.toml").write_text(_HAND_WRITTEN_PYPROJECT)
        package = tmp_path / "src" / "graftpunk_myshop"
        package.mkdir(parents=True)
        module = package / "plugin.py"
        locked = _locked_target(tmp_path_factory, module, is_dir=False, text=_HAND_WRITTEN_MODULE)
        try:
            with pytest.raises(PluginProjectError) as excinfo:
                read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        assert str(excinfo.value) == (
            f"src/graftpunk_myshop/plugin.py: cannot be followed ({_EACCES_STRERROR})."
        )

    def test_module_file_names_a_self_loop(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(_HAND_WRITTEN_PYPROJECT)
        package = tmp_path / "src" / "graftpunk_myshop"
        package.mkdir(parents=True)
        module = package / "plugin.py"
        _loop(module)
        with pytest.raises(PluginProjectError) as excinfo:
            read_project(tmp_path)
        assert str(excinfo.value) == (
            f"src/graftpunk_myshop/plugin.py: cannot be followed ({_LOOP_STRERROR})."
        )

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_module_file_names_a_locked_target_package_directory(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """The package directory itself (an ancestor of every candidate, not
        a candidate's leaf) is the unfollowable symlink here, which
        ``_blocked_path`` folds into ``NOT_A_DIRECTORY`` before ``_module_file``
        sees it; ``_module_file`` re-probes the blocking ancestor so the
        refusal still carries the reason instead of a false "exists but is
        not a directory"."""
        (tmp_path / "pyproject.toml").write_text(_HAND_WRITTEN_PYPROJECT)
        (tmp_path / "src").mkdir()
        package = tmp_path / "src" / "graftpunk_myshop"
        locked = _locked_target(tmp_path_factory, package, is_dir=True)
        try:
            with pytest.raises(PluginProjectError) as excinfo:
                read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        assert (
            str(excinfo.value) == f"src/graftpunk_myshop: cannot be followed ({_EACCES_STRERROR})."
        )

    def test_module_file_names_a_self_loop_package_directory(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(_HAND_WRITTEN_PYPROJECT)
        (tmp_path / "src").mkdir()
        package = tmp_path / "src" / "graftpunk_myshop"
        _loop(package)
        with pytest.raises(PluginProjectError) as excinfo:
            read_project(tmp_path)
        assert str(excinfo.value) == f"src/graftpunk_myshop: cannot be followed ({_LOOP_STRERROR})."

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_read_project_reads_fixtures_tree_present_false_for_a_locked_target(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """The fixtures tree's own ``_probe`` call (the one direct call in
        ``read_project``) can only ever see "absent" or "dir": ``_blocked_path``
        already turns an unfollowable tree into ``fixtures_tree_blocked``
        first. This pins the end-to-end answer that call site depends on."""
        _generate(tmp_path)
        shutil.rmtree(tmp_path / "tests" / "fixtures")
        fixtures = tmp_path / "tests" / "fixtures"
        locked = _locked_target(tmp_path_factory, fixtures, is_dir=True)
        try:
            view = read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        assert view.fixtures_tree_present is False
        assert view.fixtures_tree_blocked == ("tests/fixtures", NOT_A_DIRECTORY)

    def test_read_project_reads_fixtures_tree_present_false_for_a_self_loop(
        self, tmp_path: Path
    ) -> None:
        _generate(tmp_path)
        shutil.rmtree(tmp_path / "tests" / "fixtures")
        fixtures = tmp_path / "tests" / "fixtures"
        _loop(fixtures)
        view = read_project(tmp_path)
        assert view.fixtures_tree_present is False
        assert view.fixtures_tree_blocked == ("tests/fixtures", NOT_A_DIRECTORY)

    @staticmethod
    def _suite_without_member_root(root: Path) -> Path:
        """A suite whose member otherstore has no fixtures root: returns where it was."""
        _generate(root)
        _generate(root, "otherstore")
        member_root = root / "tests" / "fixtures" / "otherstore"
        shutil.rmtree(member_root)
        return member_root

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_root_state_reads_a_locked_first_root_as_blocked(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """The first plugin's declared root is read as a member's is (#201): the
        layout stays the declared one, and the blocked root is a fact check reports."""
        _generate(tmp_path)
        own_root = tmp_path / "tests" / "fixtures" / "myshop"
        shutil.rmtree(own_root)
        locked = _locked_target(tmp_path_factory, own_root, is_dir=True)
        try:
            view = read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        assert view.plugins[0].fixtures_root == "tests/fixtures/myshop/"
        assert view.first_root is not None
        assert (view.first_root.present, view.first_root.blocked) == (
            False,
            ("tests/fixtures/myshop", NOT_A_DIRECTORY),
        )

    def test_root_state_reads_a_self_loop_first_root_as_blocked(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        own_root = tmp_path / "tests" / "fixtures" / "myshop"
        shutil.rmtree(own_root)
        _loop(own_root)
        view = read_project(tmp_path)
        assert view.plugins[0].fixtures_root == "tests/fixtures/myshop/"
        assert view.first_root is not None
        assert view.first_root.blocked == ("tests/fixtures/myshop", NOT_A_DIRECTORY)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_member_roots_reads_a_locked_target_as_blocked(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        member_root = self._suite_without_member_root(tmp_path)
        locked = _locked_target(tmp_path_factory, member_root, is_dir=True)
        try:
            view = read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        (found,) = view.member_roots
        assert (found.present, found.blocked) == (
            False,
            ("tests/fixtures/otherstore", NOT_A_DIRECTORY),
        )

    def test_member_roots_reads_a_self_loop_as_blocked(self, tmp_path: Path) -> None:
        _loop(self._suite_without_member_root(tmp_path))
        (found,) = read_project(tmp_path).member_roots
        assert (found.present, found.blocked) == (
            False,
            ("tests/fixtures/otherstore", NOT_A_DIRECTORY),
        )

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_first_party_packages_skips_a_root_level_locked_target(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        _generate(tmp_path)
        shared = tmp_path / "shared"
        locked = _locked_target(tmp_path_factory, shared, is_dir=True)
        try:
            view = read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        assert "shared" not in view.first_party_packages

    def test_first_party_packages_skips_a_root_level_self_loop(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        shared = tmp_path / "shared"
        _loop(shared)
        view = read_project(tmp_path)
        assert "shared" not in view.first_party_packages

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_read_ruff_file_skips_a_locked_ruff_toml(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """ruff's own settings lookup asks is_file(), which reads a symlink it
        cannot follow as absent, so it moves on to pyproject.toml; so must we."""
        _generate(tmp_path)
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text().replace("[tool.ruff]\n", '[tool.ruff]\nsrc = ["lib"]\n', 1)
        )
        (tmp_path / "lib" / "myshop_shared").mkdir(parents=True)
        locked = _locked_target(
            tmp_path_factory, tmp_path / "ruff.toml", is_dir=False, text='src = ["src"]\n'
        )
        try:
            view = read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        assert view.first_party_packages == frozenset({"myshop_shared"})

    def test_read_ruff_file_skips_a_self_loop_ruff_toml(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text().replace("[tool.ruff]\n", '[tool.ruff]\nsrc = ["lib"]\n', 1)
        )
        (tmp_path / "lib" / "myshop_shared").mkdir(parents=True)
        _loop(tmp_path / "ruff.toml")
        assert read_project(tmp_path).first_party_packages == frozenset({"myshop_shared"})

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_test_markers_skips_a_locked_module(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        _generate(tmp_path)
        link = tmp_path / "tests" / "linked.py"
        locked = _locked_target(
            tmp_path_factory, link, is_dir=False, text="# GP-FILL: unreachable\n"
        )
        try:
            view = read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        assert all(path != "tests/linked.py" for path, _ in view.test_markers)

    def test_test_markers_skips_a_self_loop_module(self, tmp_path: Path) -> None:
        _generate(tmp_path)
        link = tmp_path / "tests" / "linked.py"
        _loop(link)
        view = read_project(tmp_path)
        assert all(path != "tests/linked.py" for path, _ in view.test_markers)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000-mode directory")
    def test_parse_requirement_file_reports_unreadable_for_a_locked_conftest(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """``_blocked_path`` already turns an unfollowable requirement file
        into ``NOT_A_REGULAR_FILE`` before the direct ``_probe`` call in
        ``_parse_requirement_file`` is reached; this pins that end-to-end
        answer, naming the file itself (``blocking`` is ``None``), the same
        as test_plugin_check.py's locked-conftest finding does through
        ``check_project``."""
        _generate(tmp_path)
        conftest = tmp_path / "tests" / "conftest.py"
        conftest.unlink()
        locked = _locked_target(tmp_path_factory, conftest, is_dir=False)
        try:
            view = read_project(tmp_path)
        finally:
            locked.chmod(0o755)
        status = view.requirements["tests/conftest.py:FIXTURES_TREE"]
        assert status == RequirementStatus("unreadable", NOT_A_REGULAR_FILE)

    def test_parse_requirement_file_reports_unreadable_for_a_self_loop_conftest(
        self, tmp_path: Path
    ) -> None:
        _generate(tmp_path)
        conftest = tmp_path / "tests" / "conftest.py"
        conftest.unlink()
        _loop(conftest)
        view = read_project(tmp_path)
        status = view.requirements["tests/conftest.py:FIXTURES_TREE"]
        assert status == RequirementStatus("unreadable", NOT_A_REGULAR_FILE)


def test_a_module_packages_directory_that_is_a_regular_file_names_that_ancestor(
    tmp_path: Path,
) -> None:
    """When no candidate for an entry point's module is ever a file, and one
    is blocked by a non-directory ancestor (here ``src/graftpunk_myshop``
    touched as a plain file after its package directory is removed), the
    refusal names that ancestor instead of the generic "neither ... exists",
    which would read as false once ``ls`` shows the ancestor sitting there."""
    _generate(tmp_path)
    shutil.rmtree(tmp_path / "src" / "graftpunk_myshop")
    (tmp_path / "src" / "graftpunk_myshop").write_text("")
    with pytest.raises(PluginProjectError) as excinfo:
        read_project(tmp_path)
    assert str(excinfo.value) == "src/graftpunk_myshop: exists but is not a directory."


def test_requirement_status_present_is_false_when_an_ancestor_blocks_it(tmp_path: Path) -> None:
    """``present`` must not claim a requirement file exists when an ancestor
    (here ``tests`` itself, replaced with a plain file) blocked the reader
    before it ever reached the file."""
    _generate(tmp_path)
    shutil.rmtree(tmp_path / "tests")
    (tmp_path / "tests").write_text("not a directory")
    view = read_project(tmp_path)
    status = view.requirements["tests/conftest.py:FIXTURES_TREE"]
    assert status == RequirementStatus(
        "unreadable", NOT_A_DIRECTORY, blocking="tests", present=False
    )


class TestShellExpand:
    """``_shell_expand`` follows ruff's ``shellexpand::full`` (shellexpand 3.1.2)."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("lib", "lib"),
            ("${GPX_SET}/x", "set-value/x"),
            ("$GPX_SET/x", "set-value/x"),
            ("${GPX_UNSET:-lib}", "lib"),
            ("${GPX_SET:-lib}", "set-value"),
            ("${GPX_EMPTY:-lib}", ""),
            ("${GPX_UNSET:-$GPX_SET}", "$GPX_SET"),
            ("a$$b", "a$b"),
            ("cost$", "cost$"),
            ("a$-b", "a$-b"),
            ("${unclosed", "${unclosed"),
            ("~/lib", "/home/myshop/lib"),
            ("~", "/home/myshop"),
            ("~other/lib", "~other/lib"),
            ("${GPX_TILDE}/lib", "~/lib"),
        ],
    )
    def test_expands_like_shellexpand(
        self, monkeypatch: pytest.MonkeyPatch, value: str, expected: str
    ) -> None:
        monkeypatch.setenv("HOME", "/home/myshop")
        monkeypatch.setenv("GPX_SET", "set-value")
        monkeypatch.setenv("GPX_EMPTY", "")
        monkeypatch.setenv("GPX_TILDE", "~")
        monkeypatch.delenv("GPX_UNSET", raising=False)
        assert plugin_project_module._shell_expand(value) == expected

    @pytest.mark.parametrize("value", ["${GPX_UNSET}", "$GPX_UNSET/lib", "${:-lib}"])
    def test_an_unset_variable_without_a_default_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.delenv("GPX_UNSET", raising=False)
        with pytest.raises(plugin_project_module._ShellExpandError):
            plugin_project_module._shell_expand(value)
