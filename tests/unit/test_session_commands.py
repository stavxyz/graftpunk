"""Tests for session command Backend/Location display."""

import json
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from graftpunk.cli.session_commands import session_app
from graftpunk.exceptions import StorageError
from tests.unit.cli_harness import strip_ansi

runner = CliRunner()


def _make_session(
    *,
    name: str = "mysite",
    domain: str = "example.com",
    status: str = "active",
    cookie_count: int = 5,
    modified_at: str = "2026-02-11T12:00:00",
    created_at: str = "2026-02-11T10:00:00",
    expires_at: str = "2026-03-11T10:00:00",
    storage_backend: str = "local",
    storage_location: str = "~/.config/graftpunk/sessions",
    cookie_domains: list[str] | None = None,
    account_identifier: str | None = None,
) -> dict:
    """Build a session metadata dict with sensible defaults."""
    return {
        "name": name,
        "domain": domain,
        "status": status,
        "cookie_count": cookie_count,
        "modified_at": modified_at,
        "created_at": created_at,
        "expires_at": expires_at,
        "storage_backend": storage_backend,
        "storage_location": storage_location,
        "cookie_domains": cookie_domains or [],
        "account_identifier": account_identifier,
    }


class TestSessionListDisplay:
    """Tests for Backend/Location columns in session list output."""

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_list_shows_backend_column(self, mock_list) -> None:
        """Backend column header and value appear in table output."""
        mock_list.return_value = [_make_session(storage_backend="local")]

        result = runner.invoke(session_app, ["list"])

        assert result.exit_code == 0
        output = strip_ansi(result.output)
        assert "Backend" in output
        assert "local" in output

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_list_shows_location_column(self, mock_list) -> None:
        """Location column header and value appear in table output."""
        mock_list.return_value = [
            _make_session(storage_location="s3://b"),
        ]

        result = runner.invoke(session_app, ["list"], env={"COLUMNS": "200"})

        assert result.exit_code == 0
        output = strip_ansi(result.output)
        assert "Location" in output
        assert "s3://b" in output

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_list_missing_storage_fields_shows_dash(self, mock_list) -> None:
        """Empty storage fields render as em-dash in table output."""
        mock_list.return_value = [
            _make_session(storage_backend="", storage_location=""),
        ]

        result = runner.invoke(session_app, ["list"])

        assert result.exit_code == 0
        output = strip_ansi(result.output)
        # The em-dash character should appear for both missing fields
        assert "\u2014" in output

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_list_json_includes_storage_fields(self, mock_list) -> None:
        """JSON output includes storage_backend and storage_location keys."""
        mock_list.return_value = [
            _make_session(storage_backend="s3", storage_location="s3://my-bucket"),
        ]

        result = runner.invoke(session_app, ["list", "--json"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data[0]["storage_backend"] == "s3"
        assert data[0]["storage_location"] == "s3://my-bucket"


class TestSessionShowDisplay:
    """Tests for Backend/Location fields in session show output."""

    @patch("graftpunk.cli.session_commands.get_session_metadata")
    @patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit",
        side_effect=lambda n, **_: n,
    )
    def test_show_includes_backend_and_location(self, _mock_resolve, mock_get) -> None:
        """Show panel includes backend and location values."""
        mock_get.return_value = _make_session(
            storage_backend="s3",
            storage_location="s3://my-bucket",
        )

        result = runner.invoke(session_app, ["show", "mysite"])

        assert result.exit_code == 0
        output = strip_ansi(result.output)
        assert "Backend" in output
        assert "s3" in output
        assert "Location" in output
        assert "s3://my-bucket" in output

    @patch("graftpunk.cli.session_commands.get_session_metadata")
    @patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit",
        side_effect=lambda n, **_: n,
    )
    def test_show_empty_storage_fields_shows_dash(self, _mock_resolve, mock_get) -> None:
        """Empty storage fields render as em-dash in show output."""
        mock_get.return_value = _make_session(
            storage_backend="",
            storage_location="",
        )

        result = runner.invoke(session_app, ["show", "mysite"])

        assert result.exit_code == 0
        output = strip_ansi(result.output)
        # Count em-dashes: domain has value so we expect dashes for backend and location
        # Plus the existing "—" for other empty fields. Just verify em-dash is present.
        assert "\u2014" in output

    @patch("graftpunk.cli.session_commands.get_session_metadata")
    @patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit",
        side_effect=lambda n, **_: n,
    )
    def test_show_json_includes_storage_fields(self, _mock_resolve, mock_get) -> None:
        """JSON output includes storage_backend and storage_location keys."""
        mock_get.return_value = _make_session(
            storage_backend="supabase",
            storage_location="supabase://project.supabase.co",
        )

        result = runner.invoke(session_app, ["show", "mysite", "--json"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["storage_backend"] == "supabase"
        assert data["storage_location"] == "supabase://project.supabase.co"


class TestStorageBackendFlag:
    """Tests for --storage-backend flag via Typer callback."""

    def test_bare_session_shows_help(self) -> None:
        """Invoking session with no args shows usage help and exits 0."""
        result = runner.invoke(session_app, [])

        assert result.exit_code == 0
        output = strip_ansi(result.output)
        assert "Usage" in output or "session" in output

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_flag_passes_override(self, mock_list) -> None:
        """--storage-backend value is forwarded to backend-using commands."""
        mock_list.return_value = []

        result = runner.invoke(session_app, ["--storage-backend", "s3", "list"])

        assert result.exit_code == 0
        mock_list.assert_called_once_with(backend_override="s3")

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_flag_with_missing_credentials_shows_error(self, mock_list) -> None:
        """ValueError from missing credentials produces friendly error."""
        mock_list.side_effect = ValueError("Missing GRAFTPUNK_S3_BUCKET")

        result = runner.invoke(session_app, ["--storage-backend", "s3", "list"])

        assert result.exit_code == 1
        output = strip_ansi(result.output)
        assert "Storage backend error" in output
        assert "Missing GRAFTPUNK_S3_BUCKET" in output

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_list_storage_error_shows_friendly_message(self, mock_list) -> None:
        """StorageError from backend produces friendly error, not a traceback."""
        mock_list.side_effect = StorageError("S3 connection refused")

        result = runner.invoke(session_app, ["--storage-backend", "s3", "list"])

        assert result.exit_code == 1
        output = strip_ansi(result.output)
        assert "Storage backend error" in output
        assert "S3 connection refused" in output


class TestExportUseBackendOverride:
    """``export`` and ``use`` thread --storage-backend into resolution and load (#178)."""

    @patch("graftpunk.cli.session_commands.load_session")
    @patch("graftpunk.cli.session_commands.resolve_session_name_or_exit")
    def test_export_consults_override_backend(self, mock_resolve, mock_load) -> None:
        """--storage-backend reaches both resolution and the session load."""
        mock_resolve.return_value = "mysite"
        mock_load.return_value.save_httpie_session.return_value = "x.json"

        result = runner.invoke(session_app, ["--storage-backend", "s3", "export", "mysite"])

        assert result.exit_code == 0, result.output
        mock_resolve.assert_called_once_with("mysite", backend_override="s3")
        mock_load.assert_called_once_with("mysite", backend_override="s3")

    @patch("graftpunk.cli.session_commands.load_session")
    @patch("graftpunk.cli.session_commands.resolve_session_name_or_exit")
    def test_export_uses_default_backend_when_no_flag(self, mock_resolve, mock_load) -> None:
        """Without --storage-backend, both calls get backend_override=None."""
        mock_resolve.return_value = "mysite"
        mock_load.return_value.save_httpie_session.return_value = "x.json"

        result = runner.invoke(session_app, ["export", "mysite"])

        assert result.exit_code == 0, result.output
        mock_resolve.assert_called_once_with("mysite", backend_override=None)
        mock_load.assert_called_once_with("mysite", backend_override=None)

    @patch("graftpunk.cli.session_commands.set_active_session")
    @patch("graftpunk.cli.session_commands.resolve_session_name_or_exit")
    def test_use_consults_override_backend(self, mock_resolve, mock_set) -> None:
        """--storage-backend reaches resolution before the active session is set."""
        mock_resolve.return_value = "mysite"
        mock_set.return_value = ".gp-session"

        result = runner.invoke(session_app, ["--storage-backend", "s3", "use", "mysite"])

        assert result.exit_code == 0, result.output
        mock_resolve.assert_called_once_with("mysite", backend_override="s3")
        mock_set.assert_called_once_with("mysite")


class TestShowErrorHandling:
    """Tests for error handling in session show command."""

    @patch("graftpunk.cli.session_commands.get_session_metadata")
    @patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit",
        side_effect=lambda n, **_: n,
    )
    def test_show_value_error_shows_friendly_message(self, _mock_resolve, mock_get) -> None:
        """ValueError from backend produces friendly error."""
        mock_get.side_effect = ValueError("Missing GRAFTPUNK_S3_BUCKET")

        result = runner.invoke(session_app, ["--storage-backend", "s3", "show", "mysite"])

        assert result.exit_code == 1
        output = strip_ansi(result.output)
        assert "Storage backend error" in output

    @patch("graftpunk.cli.session_commands.get_session_metadata")
    @patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit",
        side_effect=lambda n, **_: n,
    )
    def test_show_storage_error_shows_friendly_message(self, _mock_resolve, mock_get) -> None:
        """StorageError from backend produces friendly error."""
        mock_get.side_effect = StorageError("S3 timeout")

        result = runner.invoke(session_app, ["--storage-backend", "s3", "show", "mysite"])

        assert result.exit_code == 1
        output = strip_ansi(result.output)
        assert "Storage backend error" in output
        assert "S3 timeout" in output


class TestClearErrorHandling:
    """Tests for error handling in session clear command."""

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_clear_value_error_shows_friendly_message(self, mock_list) -> None:
        """ValueError from backend produces friendly error."""
        mock_list.side_effect = ValueError("Missing GRAFTPUNK_S3_BUCKET")

        result = runner.invoke(session_app, ["--storage-backend", "s3", "clear", "--all"])

        assert result.exit_code == 1
        output = strip_ansi(result.output)
        assert "Storage backend error" in output

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_clear_storage_error_shows_friendly_message(self, mock_list) -> None:
        """StorageError from backend produces friendly error."""
        mock_list.side_effect = StorageError("S3 connection refused")

        result = runner.invoke(session_app, ["--storage-backend", "s3", "clear", "--all"])

        assert result.exit_code == 1
        output = strip_ansi(result.output)
        assert "Storage backend error" in output
        assert "S3 connection refused" in output


class TestJsonOutputIsMachineReadable:
    """--json must be valid JSON regardless of terminal width (#145 sibling)."""

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_list_json_long_values_are_not_wrapped(self, mock_list) -> None:
        long_value = "https://example.com/" + "p" * 300
        mock_list.return_value = [_make_session(name="mysite", storage_location=long_value)]
        result = runner.invoke(session_app, ["list", "--json"], env={"COLUMNS": "80"})
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)[0]["storage_location"] == long_value

    @patch("graftpunk.cli.session_commands.get_session_metadata")
    @patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit",
        side_effect=lambda n, **_: n,
    )
    def test_show_json_long_values_are_not_wrapped(self, _mock_resolve, mock_get) -> None:
        long_value = "https://example.com/" + "p" * 300
        mock_get.return_value = _make_session(name="mysite", storage_location=long_value)
        result = runner.invoke(session_app, ["show", "mysite", "--json"], env={"COLUMNS": "80"})
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["storage_location"] == long_value


class TestNamesAreNotMarkup:
    """Session names, domains and backends are data; Rich must not parse them (#166)."""

    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_list_renders_bracketed_values_verbatim(self, mock_list) -> None:
        mock_list.return_value = [
            _make_session(name="evil [bold]", domain="[red]x.example", storage_backend="s3 [/x]")
        ]
        result = runner.invoke(session_app, ["list"], env={"COLUMNS": "200"})
        assert result.exit_code == 0, result.output
        for literal in ("evil [bold]", "[red]x.example", "s3 [/x]"):
            assert literal in result.stdout

    @patch("graftpunk.cli.session_commands.get_session_metadata")
    @patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit",
        side_effect=lambda n, **_: n,
    )
    def test_show_renders_bracketed_values_verbatim(self, _mock_resolve, mock_get) -> None:
        mock_get.return_value = _make_session(
            name="evil [bold]", domain="[red]x.example", cookie_domains=["a [/y].example"]
        )
        result = runner.invoke(session_app, ["show", "evil [bold]"], env={"COLUMNS": "200"})
        assert result.exit_code == 0, result.output
        for literal in ("evil [bold]", "[red]x.example", "a [/y].example"):
            assert literal in result.stdout

    @patch("graftpunk.cli.session_commands.get_session_metadata", return_value=None)
    @patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit",
        side_effect=lambda n, **_: n,
    )
    def test_show_not_found_message_keeps_name_verbatim(self, _mock_resolve, _mock_get) -> None:
        result = runner.invoke(session_app, ["show", "nope [/z]"])
        assert result.exit_code != 0
        assert "nope [/z]" in strip_ansi(result.output)

    @patch("graftpunk.cli.session_commands.remove_session_objects", return_value=["metadata.json"])
    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_clear_all_summary_keeps_names_verbatim(self, mock_list, _mock_clear) -> None:
        mock_list.return_value = [_make_session(name="evil [/x]", domain="[red]x.example")]
        result = runner.invoke(session_app, ["clear", "--all", "--force"])
        assert result.exit_code == 0, result.output
        output = strip_ansi(result.output)
        assert "evil [/x]" in output and "[red]x.example" in output

    @patch("graftpunk.cli.session_commands.load_session")
    @patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit",
        side_effect=lambda n, **_: n,
    )
    def test_export_usage_hint_keeps_path_verbatim(self, _mock_resolve, mock_load) -> None:
        mock_load.return_value.save_httpie_session.return_value = "evil [/x].json"
        result = runner.invoke(session_app, ["export", "evil"])
        assert result.exit_code == 0, result.output
        assert "http --session='evil [/x].json'" in strip_ansi(result.output)


class TestAccountColumn:
    @patch("graftpunk.cli.session_commands.list_sessions_with_metadata")
    def test_list_shows_account(self, mock_list) -> None:  # noqa: ANN001
        mock_list.return_value = [
            _make_session(name="myshop@alice", account_identifier="alice@example.com"),
            _make_session(name="myshop"),
        ]
        result = runner.invoke(session_app, ["list"], env={"COLUMNS": "220"})
        assert result.exit_code == 0, result.output
        assert "Account" in result.output
        assert "alice@example.com" in result.output

    def test_list_shows_account_from_the_real_data_path(self, fresh_backend) -> None:  # noqa: ANN001
        """No mocks: cache on the real local backend, list through production code."""
        import requests

        from graftpunk.cache import cache_session
        from graftpunk.session_identity import GP_ACCOUNT_ATTR

        s = requests.Session()
        setattr(s, GP_ACCOUNT_ATTR, "alice@example.com")
        cache_session(s, "myshop@alice")
        result = runner.invoke(session_app, ["list"], env={"COLUMNS": "220"})
        assert result.exit_code == 0, result.output
        assert "alice@example.com" in result.output


def _list_at(width: int, monkeypatch, sessions, *args: str) -> str:  # noqa: ANN001
    import importlib

    from tests.unit.conftest import _CONSOLE_LOCATIONS

    for module_name, attr in _CONSOLE_LOCATIONS:
        console_obj = getattr(importlib.import_module(module_name), attr)
        monkeypatch.setattr(console_obj, "width", width)
    with patch(
        "graftpunk.cli.session_commands.list_sessions_with_metadata",
        return_value=[dict(s) for s in sessions],
    ):
        result = runner.invoke(session_app, ["list", *args])
    assert result.exit_code == 0, result.output
    return strip_ansi(result.output)


def _columns(output: str) -> list[str]:
    """Each column of the rendered table's body, its cell pieces joined across
    every line, so a value folded onto several lines reads whole."""
    body = [
        line.strip()[1:-1]
        for line in output.splitlines()
        if line.strip().startswith("│") and line.strip().endswith("│")
    ]
    cells = [line.split("│") for line in body]
    return ["".join(row[i].strip() for row in cells) for i in range(len(cells[0]))]


def _headers(output: str) -> list[str]:
    line = next(line for line in output.splitlines() if "Session" in line and "┃" in line)
    return [cell.strip() for cell in line.strip().strip("┃").split("┃")]


def _value_lines(output: str, value: str) -> list[str]:
    """The table body lines that hold *value* whole, as a cell of its own."""
    return [line for line in output.splitlines() if f"│ {value} " in line]


class TestSessionListNarrowTerminal:
    """A narrow `gp session list` keeps every column it shows usable (#179):
    Session and Domain stay whole on one line (a session name is what --session
    takes), Status is never cut, Account is the column that folds, no value is
    cut to an ellipsis, and columns are left out in a documented order.

    The suite pins consoles wide via the autouse ``_wide_consoles`` fixture
    (see conftest.py); these tests set the width they test.
    """

    _SHORT = (
        _make_session(
            name="myshop@alice",
            domain="myshop.example",
            account_identifier="alice@myshop.example",
            storage_location="~/.config/graftpunk/sessions",
        ),
        _make_session(name="myshop@bob", status="logged_out", account_identifier="bob@example.com"),
    )
    # A short session name and domain beside a long account: giving Account the
    # spare width first folded the name mid-name.
    _LONG_ACCOUNT = (
        _make_session(
            name="myshop@alice",
            domain="accounts.myshop.example",
            account_identifier="firstname.lastname.department@corporate-example.example",
        ),
        _make_session(
            name="myshop@work",
            domain="example.com",
            status="logged_out",
            account_identifier="bob@example.com",
        ),
    )
    _LONG_EVERYTHING = (
        _make_session(
            name="anotherlongpluginname@work-account",
            domain="accounts.longdomain.myshop.example",
            status="logged_out",
            account_identifier="firstname.lastname.department@corporate-example.example",
        ),
        _make_session(name="myshop@alice", account_identifier="alice@myshop.example"),
    )

    @staticmethod
    def _assert_usable(output: str, width: int, sessions: tuple[dict, ...]) -> None:
        assert max(len(line) for line in output.splitlines()) <= width
        assert "…" not in output
        headers = _headers(output)
        assert "Session" in headers and "Account" in headers and "Status" in headers
        for session in sessions:
            assert _value_lines(output, session["name"]), session["name"]
            if "Domain" in headers:
                assert _value_lines(output, session["domain"]), session["domain"]
        columns = dict(zip(headers, _columns(output), strict=True))
        assert columns["Account"] == "".join(s["account_identifier"] for s in sessions)
        assert columns["Status"] == "".join(
            "● active" if s["status"] == "active" else "○ logged out" for s in sessions
        )

    def test_short_values_keep_domain_and_one_line_accounts_at_100_columns(
        self,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        output = _list_at(100, monkeypatch, self._SHORT)

        self._assert_usable(output, 100, self._SHORT)
        assert _headers(output) == ["Session", "Domain", "Account", "Status", "Modified"]
        assert _value_lines(output, "alice@myshop.example")
        assert "Cookies, Backend and Location are left out at this width" in output

    def test_a_long_account_folds_and_the_short_name_and_domain_do_not_at_100_columns(
        self,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        output = _list_at(100, monkeypatch, self._LONG_ACCOUNT)

        self._assert_usable(output, 100, self._LONG_ACCOUNT)
        assert _headers(output) == ["Session", "Domain", "Account", "Status", "Modified"]
        assert not _value_lines(output, "firstname.lastname.department@corporate-example.example")

    @pytest.mark.parametrize("sessions", ["_LONG_ACCOUNT", "_LONG_EVERYTHING"])
    def test_at_80_columns_domain_is_left_out_before_a_name_folds(
        self,
        monkeypatch,  # noqa: ANN001
        sessions: str,
    ) -> None:
        data = getattr(self, sessions)
        output = _list_at(80, monkeypatch, data)

        self._assert_usable(output, 80, data)
        assert _headers(output) == ["Session", "Account", "Status", "Modified"]
        assert "Cookies, Backend, Location and Domain are left out at this width" in output

    def test_long_values_at_100_columns(self, monkeypatch) -> None:  # noqa: ANN001
        output = _list_at(100, monkeypatch, self._LONG_EVERYTHING)

        self._assert_usable(output, 100, self._LONG_EVERYTHING)

    def test_every_column_at_220_columns(self, monkeypatch) -> None:  # noqa: ANN001
        output = _list_at(220, monkeypatch, self._LONG_EVERYTHING)

        assert _headers(output) == [
            "Session",
            "Domain",
            "Account",
            "Status",
            "Cookies",
            "Last Modified",
            "Backend",
            "Location",
        ]
        for session in self._LONG_EVERYTHING:
            for key in ("name", "domain", "account_identifier"):
                assert _value_lines(output, session[key]), session[key]
        assert "left out at this width" not in output

    def test_wide_keeps_every_column_and_cuts_no_value_at_80_columns(
        self,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        output = _list_at(80, monkeypatch, self._SHORT, "--wide")

        assert max(len(line) for line in output.splitlines()) <= 80
        assert "…" not in output
        assert "left out at this width" not in output
        columns = _columns(output)
        assert len(columns) == 8
        assert columns[7] == "~/.config/graftpunk/sessions~/.config/graftpunk/sessions"
        assert columns[2] == "alice@myshop.examplebob@example.com"


class TestSessionShowPassThroughValidation:
    """`gp session show <name>` validates an unregistered name before storage (#151).

    ``resolve_session_name_or_exit`` is exercised for real here (not mocked
    like the display tests above), since it's the exact boundary under test.
    """

    def test_invalid_charset_exits_with_invalid_name_message(self) -> None:
        result = runner.invoke(session_app, ["show", "MyShop@Alice"])

        assert result.exit_code == 1
        assert "Invalid session name" in strip_ansi(result.output)

    @patch("graftpunk.cli.session_commands.get_session_metadata")
    def test_valid_full_name_still_passes_through(self, mock_get) -> None:  # noqa: ANN001
        mock_get.return_value = _make_session(name="myshop@alice")

        result = runner.invoke(session_app, ["show", "myshop@alice"])

        assert result.exit_code == 0, result.output
        assert mock_get.call_args.args[0] == "myshop@alice"


def test_render_ambiguous_session_is_a_pure_formatter() -> None:
    """The console renderer formats data handed to it — no storage reads."""
    import io

    from rich.console import Console

    from graftpunk import console as gp_console

    buf = Console(file=io.StringIO(), width=200)
    gp_console.render_ambiguous_session(
        "myshop",
        [("myshop", None), ("myshop@alice", "alice@example.com")],
        console=buf,
    )
    out = buf.file.getvalue()
    for expected in (
        "myshop@alice",
        "alice@example.com",
        "--session",
        "GRAFTPUNK_SESSION",
        "gp session use",
    ):
        assert expected in out


def test_exit_ambiguous_session_enriches_per_candidate_and_exits(monkeypatch) -> None:  # noqa: ANN001
    """The CLI boundary owns the identifier lookups, one per candidate."""
    import pytest

    from graftpunk.cli import errors as cli_errors
    from graftpunk.exceptions import AmbiguousSessionError

    fetched = []

    def fake_meta(name, backend_override=None):  # noqa: ANN001, ANN202
        fetched.append((name, backend_override))
        return {"account_identifier": f"{name}@example.com"}

    monkeypatch.setattr(cli_errors, "get_session_metadata", fake_meta)
    exc = AmbiguousSessionError("myshop", ["myshop@alice", "myshop@bob"])
    with pytest.raises(SystemExit):
        cli_errors.exit_ambiguous_session(exc, backend_override="s3")
    # The identifiers come from the same backend the candidates came from.
    assert fetched == [("myshop@alice", "s3"), ("myshop@bob", "s3")]


def test_a_slot_an_old_release_named_after_a_secret_is_an_ordinary_slot(
    fresh_backend,  # noqa: ANN001
) -> None:
    """graftpunk 1.24.0 could name a slot after a login secret (#293). It is listed,
    shown and cleared by its name."""
    from graftpunk.cache import cache_session, list_sessions
    from tests.unit.cli_harness import cacheable_browser_session

    cache_session(cacheable_browser_session("4417"), "myshop@4417", account_rule=None)
    cache_session(cacheable_browser_session(), "myshop")

    listed = runner.invoke(session_app, ["list", "--json"])
    assert listed.exit_code == 0, listed.output
    assert sorted(s["name"] for s in json.loads(listed.output)) == ["myshop", "myshop@4417"]

    shown = runner.invoke(session_app, ["show", "myshop@4417", "--json"])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output)["account_identifier"] == "4417"

    cleared = runner.invoke(session_app, ["clear", "myshop@4417", "--force"])
    assert cleared.exit_code == 0, cleared.output
    assert list_sessions() == ["myshop"]


@pytest.mark.usefixtures("fresh_backend")
@pytest.mark.parametrize(
    "damage", ["no metadata", "invalid metadata", "damaged session", "expired"]
)
def test_the_hint_of_a_session_that_cannot_be_loaded_removes_it(tmp_path, damage: str) -> None:
    """The error names a command, and the command works on that session."""
    import re
    import shlex
    from datetime import UTC, datetime, timedelta

    import requests

    from graftpunk.cache import cache_session, load_session
    from graftpunk.cli.main import app
    from graftpunk.exceptions import SessionExpiredError

    cache_session(requests.Session(), "myshop@work")
    slot = tmp_path / "sessions" / "myshop@work"
    metadata = slot / "metadata.json"
    if damage == "no metadata":
        metadata.unlink()
    elif damage == "invalid metadata":
        metadata.write_text("{not json")
    elif damage == "damaged session":
        (slot / "session.pickle").write_bytes(b"damaged")
    else:
        stored = json.loads(metadata.read_text())
        stored["expires_at"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        metadata.write_text(json.dumps(stored))

    with pytest.raises(SessionExpiredError) as caught:
        load_session("myshop@work")

    hint = re.search(r"Log in again, or remove it with 'gp (.+)'\.$", str(caught.value))
    assert hint is not None, str(caught.value)
    result = runner.invoke(app, [*shlex.split(hint.group(1)), "--force"])
    assert result.exit_code == 0, result.output
    assert not (slot / "session.pickle").exists()


@pytest.mark.parametrize("name", ["my shop", "-old", "o'brien", "old.example"])
def test_the_hint_names_no_command_that_would_not_take_the_name(name: str) -> None:
    from graftpunk.storage.base import log_in_again

    assert log_in_again(name) == "Log in again."


@pytest.mark.usefixtures("fresh_backend")
def test_a_session_saved_with_another_key_is_not_first_told_to_be_removed() -> None:
    """Putting the key back is enough, and removing the session would lose it."""
    import requests
    from cryptography.fernet import Fernet

    from graftpunk.cache import cache_session, load_session
    from graftpunk.exceptions import SessionExpiredError

    key = Fernet.generate_key()
    cache_session(requests.Session(), "myshop", key=key)
    with pytest.raises(SessionExpiredError) as caught:
        load_session("myshop", key=Fernet.generate_key())

    text = str(caught.value)
    assert 0 < text.index("put the earlier one back") < text.index("gp session clear myshop")
    assert load_session("myshop", key=key) is not None


def test_an_export_from_another_backend_names_it_in_the_advice() -> None:
    from graftpunk.exceptions import SessionExpiredError
    from graftpunk.storage.base import log_in_again

    failing = patch(
        "graftpunk.cli.session_commands.load_session",
        side_effect=SessionExpiredError(f"It expired. {log_in_again('myshop')}"),
    )
    resolving = patch(
        "graftpunk.cli.session_commands.resolve_session_name_or_exit", return_value="myshop"
    )
    with failing, resolving:
        other = runner.invoke(session_app, ["--storage-backend", "s3", "export", "myshop"])
        default = runner.invoke(session_app, ["export", "myshop"])
    assert (other.exit_code, default.exit_code) == (1, 1)
    shown = [" ".join(strip_ansi(result.output).split()) for result in (other, default)]
    assert "'gp session --storage-backend s3 clear myshop'" in shown[0]
    assert "'gp session clear myshop'" in shown[1]
