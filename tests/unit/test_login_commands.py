"""Tests for graftpunk.cli.login_commands resolve functions."""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

from graftpunk.login_run import resolve_login_callable
from graftpunk.plugins.cli_plugin import LoginConfig, LoginStep, SitePlugin
from graftpunk.plugins.login_fields import resolve_login_fields


class PluginWithLoginMethod(SitePlugin):
    """Plugin with a user-defined login() method (not a CLI command)."""

    site_name = "methlogin"
    session_name = "methlogin"
    help_text = "Method Login"
    base_url = "https://example.com"

    def login(self, credentials: dict[str, str]) -> bool:  # type: ignore[override]
        """Custom login method."""
        return True


class PluginWithDeclarativeLogin(SitePlugin):
    """Plugin with declarative LoginConfig."""

    site_name = "decllogin"
    session_name = "decllogin"
    help_text = "Declarative Login"
    base_url = "https://example.com"
    login_config = LoginConfig(
        steps=[
            LoginStep(
                fields={"username": "#user", "password": "#pass"},
                submit="#submit",
            ),
        ],
        url="/login",
        failure="Bad login.",
    )


class PluginWithNoLogin(SitePlugin):
    """Plugin with no login at all."""

    site_name = "nologin"
    session_name = "nologin"
    help_text = "No Login"
    base_url = "https://example.com"


class PluginWithCustomFields(SitePlugin):
    """Plugin with declarative LoginConfig that has custom fields."""

    site_name = "customfields"
    session_name = "customfields"
    help_text = "Custom Fields"
    base_url = "https://example.com"
    login_config = LoginConfig(
        steps=[
            LoginStep(
                fields={"email": "#email", "token": "#token"},
                submit="#go",
            ),
        ],
        url="/login",
    )


class PluginWithMultiStepLogin(SitePlugin):
    """Plugin with multi-step login (fields across multiple steps)."""

    site_name = "multistep"
    session_name = "multistep"
    help_text = "Multi-Step Login"
    base_url = "https://example.com"
    login_config = LoginConfig(
        steps=[
            LoginStep(
                fields={"username": "#user"},
                submit="#next",
            ),
            LoginStep(
                fields={"password": "#pass"},
                submit="#login",
            ),
            LoginStep(
                fields={"otp": "#otp-input"},
                submit="#verify",
            ),
        ],
        url="/login",
    )


class TestResolveLoginCallable:
    """Tests for resolve_login_callable()."""

    def test_plugin_with_login_method_returns_it(self) -> None:
        """Plugin with a login() method returns that method."""
        plugin = PluginWithLoginMethod()
        result = resolve_login_callable(plugin)
        assert result is not None
        assert callable(result)
        # Should be the actual method on the plugin
        assert result == plugin.login

    @patch("graftpunk.login_run.generate_login_method")
    def test_plugin_with_declarative_login_returns_generated(
        self, mock_generate: MagicMock
    ) -> None:
        """Plugin with declarative LoginConfig returns a generated login method."""
        mock_func = MagicMock()
        mock_generate.return_value = mock_func

        plugin = PluginWithDeclarativeLogin()
        result = resolve_login_callable(plugin)

        assert result is mock_func
        mock_generate.assert_called_once_with(plugin)

    def test_plugin_with_no_login_returns_none(self) -> None:
        """Plugin with no login method or config returns None."""
        plugin = PluginWithNoLogin()
        result = resolve_login_callable(plugin)
        assert result is None

    def test_plugin_with_command_decorated_login_skipped(self) -> None:
        """Plugin where login has _command_meta is NOT treated as a login method."""

        class CommandLogin(SitePlugin):
            site_name = "cmdlogin"
            session_name = "cmdlogin"
            help_text = "Cmd Login"
            base_url = "https://example.com"

            def login(self) -> None:  # type: ignore[override]
                pass

        # Simulate @command decoration on the underlying function
        CommandLogin.login._command_meta = MagicMock()  # type: ignore[attr-defined]
        plugin = CommandLogin()
        result = resolve_login_callable(plugin)
        assert result is None


class TestResolveLoginFields:
    """Tests for resolve_login_fields()."""

    def test_declarative_login_returns_fields_dict(self) -> None:
        """Plugin with LoginConfig returns its fields dict."""
        plugin = PluginWithCustomFields()
        result = resolve_login_fields(plugin)
        assert result == {"email": "#email", "token": "#token"}

    def test_no_login_config_returns_default(self) -> None:
        """Plugin with no login_config returns default username/password."""
        plugin = PluginWithNoLogin()
        result = resolve_login_fields(plugin)
        assert result == {"username": "", "password": ""}

    def test_login_method_plugin_returns_default(self) -> None:
        """Plugin with login() method but no LoginConfig returns default fields."""
        plugin = PluginWithLoginMethod()
        result = resolve_login_fields(plugin)
        assert result == {"username": "", "password": ""}

    def test_declarative_login_with_standard_fields(self) -> None:
        """Plugin with standard username/password LoginConfig returns those fields."""
        plugin = PluginWithDeclarativeLogin()
        result = resolve_login_fields(plugin)
        assert result == {"username": "#user", "password": "#pass"}

    def test_multi_step_login_aggregates_fields(self) -> None:
        """Plugin with multi-step login returns aggregated fields from all steps."""
        plugin = PluginWithMultiStepLogin()
        result = resolve_login_fields(plugin)
        assert result == {"username": "#user", "password": "#pass", "otp": "#otp-input"}

    def test_overlapping_field_names_later_step_wins(self) -> None:
        """When steps have overlapping field names, later steps take precedence."""

        class OverlappingFields(SitePlugin):
            site_name = "overlap"
            session_name = "overlap"
            help_text = "Overlap test"
            base_url = "https://example.com"
            login_config = LoginConfig(
                steps=[
                    LoginStep(fields={"password": "#pass-step1"}, submit="#next"),
                    LoginStep(fields={"password": "#pass-step2"}, submit="#login"),
                ],
                url="/login",
            )

        plugin = OverlappingFields()
        result = resolve_login_fields(plugin)
        # Later step wins
        assert result == {"password": "#pass-step2"}


class TestObserveModeReachesThePlugin:
    """``--observe`` must reach ``SitePlugin.browser_session()`` (#411).

    The CLI cannot pass ``observe_mode`` to a hand-written ``login(credentials)``
    (``_accepted_login_kwargs`` drops what the signature does not declare), so it
    sets it on the plugin INSTANCE instead. Nothing else asserts that wiring:
    with the assignment removed or its guard inverted, every other test in this
    repository still passes and ``--observe full`` silently writes no run.
    """

    @staticmethod
    def _ctx(mode: str) -> MagicMock:
        ctx = MagicMock()
        ctx.find_root.return_value.obj = {"observe_mode": mode}
        return ctx

    def _mode_seen_by_login(self, mode: str, monkeypatch: pytest.MonkeyPatch) -> str:
        from graftpunk import login_run
        from graftpunk.cli import login_commands

        plugin = PluginWithLoginMethod()
        seen: dict[str, str] = {}

        def login(credentials: dict[str, str], **_kwargs: object) -> bool:
            # Read at call time: the assignment must already have happened.
            seen["mode"] = plugin.observe_mode
            return True

        monkeypatch.setenv("METHLOGIN_USERNAME", "u")
        monkeypatch.setenv("METHLOGIN_PASSWORD", "p")

        body = login_commands.make_login_body(plugin, login, resolve_login_fields(plugin))
        with (
            patch.object(login_run, "read_session_metadata", return_value=None),
            # The login call is what this asserts on; whatever the body does
            # afterwards (session caching, metadata) is not under test here.
            contextlib.suppress(Exception),
        ):
            body(self._ctx(mode))
        return seen.get("mode", "<login never ran>")

    def test_observe_full_is_on_the_plugin_before_the_login_runs(self, monkeypatch: object) -> None:
        assert self._mode_seen_by_login("full", monkeypatch) == "full"

    def test_observe_off_is_carried_too_rather_than_left_unset(self, monkeypatch: object) -> None:
        # Not merely "not full": a stale mode from a previous run on a reused
        # plugin instance would make a later login record when it must not.
        assert self._mode_seen_by_login("off", monkeypatch) == "off"


class TestWhatTheCommandPrints:
    @pytest.fixture(autouse=True)
    def _acme(self, fresh_backend: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("GRAFTPUNK_SESSION", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("ACME_USERPIN", "pin4417q")
        monkeypatch.setenv("ACME_USER_ID", "alice")

    @staticmethod
    def _run(login: Any, *field_names: str) -> None:
        from graftpunk.cli.login_commands import make_login_body

        fields = {name: f"#{name}" for name in field_names}

        class Plugin(SitePlugin):
            site_name = "acme"
            session_name = "acme"
            base_url = "https://acme.example"
            login_config = LoginConfig(steps=[LoginStep(fields=fields, submit="#go")])

            def login(self, credentials: dict[str, str]) -> Any:
                return login(self)

        plugin = Plugin()
        root = SimpleNamespace(obj={"observe_mode": "off"})
        ctx: Any = SimpleNamespace(find_root=lambda: root, command_path="gp acme login")
        make_login_body(plugin, plugin.login, fields)(ctx)

    @staticmethod
    def _cache_slot_named_after_the_pin() -> None:
        """A slot as graftpunk 1.24.0 left it: named and recorded after the PIN."""
        from graftpunk.cache import cache_session
        from tests.unit.cli_harness import cacheable_browser_session

        cache_session(cacheable_browser_session("pin4417q"), "acme@pin4417q", account_rule=None)

    def test_messages_keep_their_order(self, capsys: pytest.CaptureFixture[str]) -> None:
        from graftpunk.plugins import cache_login_session
        from graftpunk.plugins.login_engine import _warn_missing_login_tokens
        from graftpunk.tokens import Token, TokenConfig
        from tests.unit.login_doubles import session

        self._cache_slot_named_after_the_pin()
        before = ""

        def login(plugin: SitePlugin) -> bool:
            nonlocal before
            before = capsys.readouterr().err
            tokens = TokenConfig(tokens=(Token.from_cookie("xsrf", "X-XSRF"),))
            _warn_missing_login_tokens(plugin, tokens, {}, {})
            cache_login_session(plugin, session("fresh"))
            return True

        self._run(login, "userPin")

        assert "Renamed this account's earlier session to 'acme'" in before
        assert "Logged in to" not in before
        after = capsys.readouterr().err
        found = [
            after.index("The login succeeded but did not read token(s) X-XSRF"),
            after.index("Logged in to acme"),
            after.index("Session name: acme"),
        ]
        assert found == sorted(found)

    @pytest.mark.parametrize(
        ("ending", "error"),
        [(False, "Login did not complete for acme"), (RuntimeError("boom"), "Login failed: boom")],
        ids=["refused", "raised"],
    )
    def test_a_token_warning_comes_before_the_error(
        self, ending: Any, error: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from graftpunk.plugins.login_engine import _warn_missing_login_tokens
        from graftpunk.tokens import Token, TokenConfig

        def login(plugin: SitePlugin) -> bool:
            tokens = TokenConfig(tokens=(Token.from_cookie("xsrf", "X-XSRF"),))
            _warn_missing_login_tokens(plugin, tokens, {}, {})
            if isinstance(ending, Exception):
                raise ending
            return ending

        with capture_logs(), pytest.raises(SystemExit):
            self._run(login, "user_id")

        err = capsys.readouterr().err
        assert err.index("The login succeeded but did not read token(s) X-XSRF") < err.index(error)

    @pytest.mark.parametrize("raises", [True, False], ids=["raised", "refused"])
    def test_a_failure_shows_no_secret(
        self, raises: bool, capfd: pytest.CaptureFixture[str]
    ) -> None:
        from graftpunk.plugins.login_settle import note_login_failure, note_login_url

        def login(_plugin: SitePlugin) -> bool:
            note_login_url(lambda: "https://acme.example/in?userPin=pin4417q")
            if raises:
                raise RuntimeError("typed pin4417q for alice")
            note_login_failure("the page refused pin4417q for alice")
            return False

        with pytest.raises(SystemExit) as exit_info:
            self._run(login, "user_id", "userPin")

        assert exit_info.value.code == 1
        captured = capfd.readouterr()
        assert "pin4417q" not in captured.out + captured.err
        assert "***REDACTED*** for alice" in captured.err
        assert "userPin=***REDACTED***" in captured.err

    def test_a_slot_the_login_supersedes_is_reported_after_the_session_name(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from graftpunk.cache import list_sessions
        from graftpunk.plugins import cache_login_session
        from tests.unit.login_doubles import session

        self._cache_slot_named_after_the_pin()

        def login(plugin: SitePlugin) -> bool:
            assert list_sessions() == ["acme@pin4417q"]
            cache_login_session(plugin, session("fresh"))
            return True

        self._run(login, "userPin", "user_id")

        assert list_sessions() == ["acme@alice"]
        err = capsys.readouterr().err
        found = [
            err.index("Logged in to acme"),
            err.index("Session name: acme@alice"),
            err.index("Removed this account's earlier session"),
        ]
        assert found == sorted(found)

    def test_the_spinner_has_stopped_before_a_failure_is_logged(self) -> None:
        """gp's log lines go straight to stderr, so one written while the spinner
        turns lands on the spinner's own line."""
        while_spinning: list[str] = []

        def login(_plugin: SitePlugin) -> bool:
            raise RuntimeError("boom")

        with capture_logs() as logs, patch("graftpunk.cli.login_commands.Status") as status:
            status.return_value.__exit__.side_effect = lambda *_: while_spinning.extend(
                e["event"] for e in logs
            )
            with pytest.raises(SystemExit):
                self._run(login, "user_id")

        status.return_value.__exit__.assert_called_once()
        assert "plugin_login_failed" in [e["event"] for e in logs]
        assert "plugin_login_failed" not in while_spinning
