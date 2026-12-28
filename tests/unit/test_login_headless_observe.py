"""Tests for LoginConfig.headless / ``login --headless`` and ``--observe=full`` on login.

Issue #148 items 3 and 4: declarative login hardcoded ``headless=False`` with no
override, and ``--observe=full`` produced no observe run for ``<plugin> login``.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from graftpunk.exceptions import PluginError
from graftpunk.observe.capture import create_capture_backend as _real_create_capture_backend
from graftpunk.observe.run import Redaction
from graftpunk.plugins.cli_plugin import LoginConfig, LoginStep, SitePlugin
from graftpunk.plugins.login_engine import generate_login_method
from graftpunk.plugins.login_settle import LoginVerdict, recording_login_verdict

pytestmark = pytest.mark.usefixtures("_fast_login_timings")


@pytest.fixture(autouse=True)
def _mock_capture_backend():
    """Default header capture mock; tests that assert on the factory re-patch it."""
    capture = MagicMock()
    capture.start_capture_async = AsyncMock()
    capture.get_header_roles = MagicMock(return_value={})
    with patch("graftpunk.observe.capture.create_capture_backend", return_value=capture):
        yield capture


def _make_plugin(backend: str, *, headless: bool = False) -> SitePlugin:
    class P(SitePlugin):
        site_name = "hl"
        session_name = "hl-session"
        help_text = "t"
        base_url = "https://example.com"

    P.backend = backend  # type: ignore[assignment]
    P.login_config = LoginConfig(
        steps=[LoginStep(fields={"username": "#u", "password": "#p"}, submit="#s")],
        url="/login",
        failure="Bad login.",
        headless=headless,
        timeout=0.05,
        settle=0.0,
    )
    return P()


def _nodriver_session_mock(tab: MagicMock) -> tuple[MagicMock, MagicMock]:
    mock_bs = MagicMock()
    instance = MagicMock()
    mock_bs.return_value = instance
    instance.__aenter__ = AsyncMock(return_value=instance)
    instance.__aexit__ = AsyncMock(return_value=False)
    instance.driver = MagicMock()
    instance.driver.get = AsyncMock(return_value=tab)
    instance.transfer_nodriver_cookies_to_session = AsyncMock()
    return mock_bs, instance


def _nodriver_tab(page: str = "<html>Bad login.</html>") -> MagicMock:
    """Tab with a stateful fake field: send_keys appends, clear_input empties,
    evaluate reads back what the field holds, so _fill_field's verification
    runs for real instead of silently taking the "unverifiable" branch."""
    state = {"value": ""}
    element = AsyncMock()
    element.send_keys = AsyncMock(
        side_effect=lambda v: state.__setitem__("value", state["value"] + v)
    )
    element.clear_input = AsyncMock(side_effect=lambda: state.__setitem__("value", ""))
    tab = MagicMock()
    tab.select = AsyncMock(return_value=element)
    tab.query_selector = tab.select
    tab.evaluate = AsyncMock(
        side_effect=lambda *a, **k: json.dumps({"found": True, "value": state["value"]})
    )
    tab.get_content = AsyncMock(return_value=page)
    return tab


def _selenium_session_mock() -> tuple[MagicMock, MagicMock]:
    mock_bs = MagicMock()
    instance = MagicMock()
    mock_bs.return_value = instance
    instance.__enter__ = MagicMock(return_value=instance)
    instance.__exit__ = MagicMock(return_value=False)
    instance.driver = MagicMock()
    instance.driver.page_source = "<html>Bad login.</html>"
    instance.capture = None
    return mock_bs, instance


# ---------------------------------------------------------------------------
# LoginConfig.headless
# ---------------------------------------------------------------------------


class TestLoginConfigHeadless:
    def test_defaults_to_headful(self) -> None:
        cfg = LoginConfig(steps=[LoginStep(fields={"u": "#u"})])
        assert cfg.headless is False

    def test_accepts_true(self) -> None:
        cfg = LoginConfig(steps=[LoginStep(fields={"u": "#u"})], headless=True)
        assert cfg.headless is True

    def test_rejects_non_bool(self) -> None:
        with pytest.raises(TypeError, match="headless"):
            LoginConfig(steps=[LoginStep(fields={"u": "#u"})], headless="yes")  # type: ignore[arg-type]


class TestYamlHeadless:
    def _parse(self, tmp_path: Path, extra: str) -> Any:
        from graftpunk.plugins.yaml_loader import parse_yaml_plugin

        yaml_file = tmp_path / "p.yaml"
        yaml_file.write_text(
            f"""
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
{extra}
  steps:
    - fields:
        username: "input#email"
      submit: "button"
commands:
  search:
    url: "/api/search"
"""
        )
        config, _, _ = parse_yaml_plugin(yaml_file)
        return config

    def test_headless_true(self, tmp_path: Path) -> None:
        config = self._parse(tmp_path, "  headless: true")
        assert config.login_config.headless is True

    def test_headless_defaults_false(self, tmp_path: Path) -> None:
        config = self._parse(tmp_path, "")
        assert config.login_config.headless is False

    def test_headless_non_bool_is_plugin_error(self, tmp_path: Path) -> None:
        with pytest.raises(PluginError, match="headless"):
            self._parse(tmp_path, '  headless: "yes"')


# ---------------------------------------------------------------------------
# Engine honours headless
# ---------------------------------------------------------------------------


class TestEngineHeadless:
    @pytest.mark.asyncio
    async def test_nodriver_default_is_headful(self) -> None:
        tab = _nodriver_tab()
        mock_bs, _ = _nodriver_session_mock(tab)
        login = generate_login_method(_make_plugin("nodriver"))

        with patch("graftpunk.BrowserSession", mock_bs):
            await login({"username": "u", "password": "p"})

        assert mock_bs.call_args.kwargs["headless"] is False

    @pytest.mark.asyncio
    async def test_nodriver_config_headless(self) -> None:
        tab = _nodriver_tab()
        mock_bs, _ = _nodriver_session_mock(tab)
        login = generate_login_method(_make_plugin("nodriver", headless=True))

        with patch("graftpunk.BrowserSession", mock_bs):
            await login({"username": "u", "password": "p"})

        assert mock_bs.call_args.kwargs["headless"] is True

    @pytest.mark.asyncio
    async def test_nodriver_call_override_beats_config(self) -> None:
        tab = _nodriver_tab()
        mock_bs, _ = _nodriver_session_mock(tab)
        login = generate_login_method(_make_plugin("nodriver", headless=False))

        with patch("graftpunk.BrowserSession", mock_bs):
            await login({"username": "u", "password": "p"}, headless=True)

        assert mock_bs.call_args.kwargs["headless"] is True

    def test_selenium_config_headless(self) -> None:
        mock_bs, _ = _selenium_session_mock()
        login = generate_login_method(_make_plugin("selenium", headless=True))

        with (
            patch("graftpunk.BrowserSession", mock_bs),
            patch("graftpunk.plugins.login_engine.time.sleep"),
        ):
            login({"username": "u", "password": "p"})

        assert mock_bs.call_args.kwargs["headless"] is True

    def test_selenium_call_override(self) -> None:
        mock_bs, _ = _selenium_session_mock()
        login = generate_login_method(_make_plugin("selenium", headless=False))

        with (
            patch("graftpunk.BrowserSession", mock_bs),
            patch("graftpunk.plugins.login_engine.time.sleep"),
        ):
            login({"username": "u", "password": "p"}, headless=True)

        assert mock_bs.call_args.kwargs["headless"] is True


# ---------------------------------------------------------------------------
# --observe=full covers login
# ---------------------------------------------------------------------------


class TestEngineObserve:
    @pytest.mark.asyncio
    async def test_nodriver_observe_off_creates_no_run(self, tmp_path: Path) -> None:
        tab = _nodriver_tab()
        mock_bs, _ = _nodriver_session_mock(tab)
        login = generate_login_method(_make_plugin("nodriver"))

        with (
            patch("graftpunk.BrowserSession", mock_bs),
            patch("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path),
            patch("graftpunk.observe.run.save_observe_run", new_callable=AsyncMock) as save,
        ):
            await login({"username": "u", "password": "p"})

        save.assert_not_awaited()
        assert not (tmp_path / "hl-session").exists()

    @pytest.mark.asyncio
    async def test_nodriver_observe_full_saves_run_even_on_failed_login(
        self, tmp_path: Path
    ) -> None:
        """A failed login is exactly the run worth capturing."""
        tab = _nodriver_tab("<html>Bad login.</html>")
        mock_bs, _ = _nodriver_session_mock(tab)
        login = generate_login_method(_make_plugin("nodriver"))
        mock_capture = MagicMock()
        mock_capture.start_capture_async = AsyncMock()
        mock_capture.get_header_roles = MagicMock(return_value={})

        with (
            patch("graftpunk.BrowserSession", mock_bs),
            patch("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path),
            patch(
                "graftpunk.observe.capture.create_capture_backend", return_value=mock_capture
            ) as ccb,
            patch("graftpunk.observe.run.save_observe_run", new_callable=AsyncMock) as save,
        ):
            result = await login({"username": "u", "password": "p"}, observe_mode="full")

        assert result is False
        save.assert_awaited_once()
        storage, backend, label = save.await_args.args
        assert backend is mock_capture
        assert label == "login"
        assert storage.run_dir.parent.parent == tmp_path
        assert storage.run_dir.parent.name == "hl-session"
        # Credentials are scrubbed from the HAR, and the run dir is shown to the user.
        assert save.await_args.kwargs["redact"] == Redaction(secrets=("p",), identifiers=("u",))
        assert save.await_args.kwargs["console"] is not None
        # Full capture: bodies go to the run dir, not the header-only capture.
        assert ccb.call_args.kwargs["bodies_dir"] == storage.run_dir / "bodies"

    @pytest.mark.asyncio
    async def test_nodriver_observe_full_saves_run_on_exception(self, tmp_path: Path) -> None:
        tab = _nodriver_tab()
        tab.select = AsyncMock(return_value=None)  # field never found -> PluginError
        mock_bs, _ = _nodriver_session_mock(tab)
        login = generate_login_method(_make_plugin("nodriver"))
        page = "<input name='password' value='hunter2-pass'>"
        capture = SimpleNamespace(
            start_capture_async=AsyncMock(),
            stop_capture_async=AsyncMock(),
            take_screenshot=AsyncMock(return_value=None),
            get_page_source=AsyncMock(return_value=page),
            get_har_entries=lambda: [
                {
                    "request": {
                        "url": "https://hl.example/in",
                        "postData": {"text": "p=hunter2-pass"},
                    }
                }
            ],
            get_console_logs=lambda: [{"level": "log", "args": ["sent hunter2-pass"]}],
        )

        with (
            patch("graftpunk.BrowserSession", mock_bs),
            patch("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path),
            patch("graftpunk.observe.capture.create_capture_backend", return_value=capture),
            pytest.raises(PluginError),
        ):
            await login({"username": "u", "password": "hunter2-pass"}, observe_mode="full")

        (run_dir,) = (tmp_path / "hl-session").iterdir()
        for name in ("network.har", "console.jsonl", "page-source.html"):
            written = (run_dir / name).read_text()
            assert "***REDACTED***" in written, name
            assert "hunter2-pass" not in written, name

    def test_selenium_observe_full_uses_session_capture(self, tmp_path: Path) -> None:
        """Selenium: BrowserSession owns observe (perf-log drain is single-consumer),
        so login must pass observe_mode through and reuse the session's capture for
        header roles rather than starting a second one."""
        mock_bs, instance = _selenium_session_mock()
        session_capture = MagicMock()
        session_capture.get_header_roles = MagicMock(return_value={"x": {}})
        instance.capture = session_capture
        login = generate_login_method(_make_plugin("selenium"))

        with (
            patch("graftpunk.BrowserSession", mock_bs),
            patch("graftpunk.plugins.login_engine.time.sleep"),
            patch("graftpunk.observe.capture.create_capture_backend") as ccb,
        ):
            login({"username": "u", "password": "p"}, observe_mode="full")

        assert mock_bs.call_args.kwargs["observe_mode"] == "full"
        assert instance.session_name == "hl-session"
        # The observe HAR carries the login POST; the credentials are scrubbed.
        assert instance.observe_redact == Redaction(secrets=("p",), identifiers=("u",))
        ccb.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_failure_does_not_mask_login_outcome(self, tmp_path: Path) -> None:
        tab = _nodriver_tab("<html>Bad login.</html>")
        mock_bs, _ = _nodriver_session_mock(tab)
        login = generate_login_method(_make_plugin("nodriver"))

        with (
            patch("graftpunk.BrowserSession", mock_bs),
            patch("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path),
            patch(
                "graftpunk.observe.run.save_observe_run",
                new_callable=AsyncMock,
                side_effect=OSError("disk full"),
            ),
            patch("graftpunk.plugins.login_engine.LOG") as mock_log,
        ):
            result = await login({"username": "u", "password": "p"}, observe_mode="full")

        assert result is False
        assert mock_log.error.call_args.args[0] == "login_observe_save_failed"

    def test_start_login_capture_builds_real_full_backend(self, tmp_path: Path) -> None:
        """No factory mock: the real backend receives bodies_dir under the run dir."""
        from graftpunk.observe import capture as capture_mod
        from graftpunk.observe.capture import NodriverCaptureBackend
        from graftpunk.plugins.login_engine import _start_login_capture

        plugin = _make_plugin("nodriver")
        with (
            patch("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path),
            patch.object(capture_mod, "create_capture_backend", _real_create_capture_backend),
        ):
            capture, storage = _start_login_capture(
                plugin, "nodriver", MagicMock(), "full", get_tab=lambda: None
            )

        assert isinstance(capture, NodriverCaptureBackend)
        assert storage is not None
        assert capture._bodies_dir == storage.run_dir / "bodies"
        assert storage.run_dir.parent == tmp_path / "hl-session"

    @pytest.mark.parametrize("headless", [True, False])
    def test_a_headless_login_recording_answers_dialogs(
        self, tmp_path: Path, headless: bool
    ) -> None:
        """#320: nobody can answer a page's alert in a headless login."""
        from graftpunk.observe import capture as capture_mod
        from graftpunk.plugins.login_engine import _start_login_capture

        plugin = _make_plugin("nodriver")
        with (
            patch("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path),
            patch.object(capture_mod, "create_capture_backend", _real_create_capture_backend),
        ):
            capture, _storage = _start_login_capture(
                plugin, "nodriver", MagicMock(), "full", get_tab=lambda: None, headless=headless
            )

        assert capture._answer_dialogs is headless

    def test_start_login_capture_slugifies_session_name(self, tmp_path: Path) -> None:
        from graftpunk.plugins.login_engine import _start_login_capture

        plugin = _make_plugin("nodriver")
        type(plugin).session_name = "My Bank"  # type: ignore[assignment]
        with patch("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path):
            _, storage = _start_login_capture(plugin, "nodriver", MagicMock(), "full")

        assert storage is not None
        assert storage.run_dir.parent == tmp_path / "my-bank"

    def test_start_login_capture_uses_the_explicit_operating_name(self, tmp_path: Path) -> None:
        """The CLI's account-qualified name wins over the plugin's base name (#151)."""
        from graftpunk.plugins.login_engine import _start_login_capture

        plugin = _make_plugin("nodriver")
        with patch("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path):
            _, storage = _start_login_capture(
                plugin, "nodriver", MagicMock(), "full", session_name="myshop@alice"
            )

        assert storage is not None
        assert storage.run_dir.parent == tmp_path / "myshop-alice"

    def test_start_login_capture_storage_error_falls_back_to_header_capture(
        self, tmp_path: Path
    ) -> None:
        """An observe request must never break the login it is observing."""
        from graftpunk.plugins.login_engine import _start_login_capture

        plugin = _make_plugin("nodriver")
        with (
            patch("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path),
            patch("graftpunk.observe.storage.ObserveStorage", side_effect=OSError("read-only fs")),
            recording_login_verdict(LoginVerdict()) as verdict,
            patch("graftpunk.plugins.login_capture.LOG") as mock_log,
        ):
            capture, storage = _start_login_capture(plugin, "nodriver", MagicMock(), "full")

        assert storage is None
        assert capture is not None
        assert mock_log.warning.call_args.args[0] == "login_observe_unavailable"
        (advisory,) = verdict.advisories
        assert "read-only fs" in advisory


# ---------------------------------------------------------------------------
# CLI plumbing
# ---------------------------------------------------------------------------


class TestLoginCommandPlumbing:
    def test_generated_login_exposes_headless_and_headful_flags(self) -> None:
        from graftpunk.cli.login_commands import create_login_fn

        plugin = _make_plugin("nodriver")
        fn = create_login_fn(plugin, generate_login_method(plugin), {"username": "#u"})
        params = [p for p in inspect.signature(fn).parameters if p != "ctx"]
        # --as is offered by every login command; the browser flags only by
        # callables that can honour them.
        assert params == ["as_label", "headless", "headful"]

    def test_generated_login_help_names_the_site_not_the_engine(self) -> None:
        from graftpunk.cli.login_commands import create_login_fn

        plugin = _make_plugin("nodriver")
        fn = create_login_fn(plugin, generate_login_method(plugin), {"username": "#u"})
        assert fn.__doc__ == "Log in to hl"

    def test_hand_written_login_gets_no_flags_it_cannot_honour(self) -> None:
        from graftpunk.cli.login_commands import create_login_fn

        plugin = _make_plugin("nodriver")

        def login(credentials: dict[str, str]) -> bool:
            """Sign in to Example."""
            return True

        fn = create_login_fn(plugin, login, {"username": "#u"})
        params = [p for p in inspect.signature(fn).parameters if p != "ctx"]
        # No browser flags it cannot honour -- but --as is the CLI's own
        # option (it names the cached session), so it is still offered.
        assert params == ["as_label"]
        assert fn.__doc__ == "Sign in to Example."

    def _run_body(self, login: Any, ctx: Any, **kwargs: Any) -> None:
        from graftpunk.cli.login_commands import make_login_body

        body = make_login_body(
            SimpleNamespace(site_name="acme", session_name="acme"), login, {"username": "#u"}
        )
        body(ctx, **kwargs)

    @staticmethod
    def _recording_login(seen: dict[str, Any]) -> Any:
        def login(
            credentials: dict[str, str], *, headless: bool | None = None, observe_mode: str = "off"
        ) -> bool:
            seen.update(headless=headless, observe_mode=observe_mode)
            return True

        return login

    def test_passes_headless_and_observe_to_declarative_login(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("ACME_USERNAME", "u")
        seen: dict[str, Any] = {}
        root = SimpleNamespace(obj={"observe_mode": "full"})
        ctx = SimpleNamespace(find_root=lambda: root)

        self._run_body(self._recording_login(seen), ctx, headless=True, headful=False)

        assert seen == {"headless": True, "observe_mode": "full"}

    def test_headful_forces_a_window(self, monkeypatch: Any) -> None:
        """A plugin with headless: true still needs an escape hatch for CAPTCHA/2FA."""
        monkeypatch.setenv("ACME_USERNAME", "u")
        seen: dict[str, Any] = {}
        ctx = SimpleNamespace(find_root=lambda: SimpleNamespace(obj={}))

        self._run_body(self._recording_login(seen), ctx, headless=False, headful=True)

        assert seen["headless"] is False

    def test_no_flag_means_use_config(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("ACME_USERNAME", "u")
        seen: dict[str, Any] = {}
        ctx = SimpleNamespace(find_root=lambda: SimpleNamespace(obj={}))

        self._run_body(self._recording_login(seen), ctx, headless=False, headful=False)

        assert seen == {"headless": None, "observe_mode": "off"}

    def test_both_flags_is_a_usage_error(self, monkeypatch: Any) -> None:
        import typer

        monkeypatch.setenv("ACME_USERNAME", "u")
        ctx = SimpleNamespace(find_root=lambda: SimpleNamespace(obj={}))

        with pytest.raises(typer.BadParameter):
            self._run_body(self._recording_login({}), ctx, headless=True, headful=True)

    def test_user_defined_login_without_kwargs_still_works(self, monkeypatch: Any) -> None:
        """A plugin's own login(credentials) must not receive kwargs it never declared."""
        monkeypatch.setenv("ACME_USERNAME", "u")
        calls: list[dict[str, str]] = []

        def login(credentials: dict[str, str]) -> bool:
            calls.append(credentials)
            return True

        root = SimpleNamespace(obj={"observe_mode": "full"})
        ctx = SimpleNamespace(find_root=lambda: root)
        self._run_body(login, ctx)

        assert calls == [{"username": "u"}]

    def test_required_positional_of_same_name_is_not_fed_the_flag(self) -> None:
        from graftpunk.login_run import _accepted_login_kwargs

        def login(credentials: dict[str, str], headless: bool) -> bool:
            return True

        assert _accepted_login_kwargs(login, headless=None, observe_mode="off") == {}

    def test_var_keyword_accepts_everything(self) -> None:
        from graftpunk.login_run import _accepted_login_kwargs

        def login(credentials: dict[str, str], **kw: Any) -> bool:
            return True

        assert _accepted_login_kwargs(login, headless=None, observe_mode="off") == {
            "headless": None,
            "observe_mode": "off",
        }


# ---------------------------------------------------------------------------
# save_observe_run
# ---------------------------------------------------------------------------


class TestSaveObserveRun:
    @pytest.mark.asyncio
    async def test_writes_screenshot_source_har_and_console(self, tmp_path: Path) -> None:
        from graftpunk.observe.run import save_observe_run
        from graftpunk.observe.storage import ObserveStorage

        storage = ObserveStorage(tmp_path, "sess", "run1")
        backend = MagicMock()
        backend.take_screenshot = AsyncMock(return_value=b"\\x89PNG")
        backend.get_page_source = AsyncMock(return_value="<html/>")
        backend.stop_capture_async = AsyncMock()
        backend.get_har_entries = MagicMock(return_value=[{"request": {}, "response": {}}])
        backend.get_console_logs = MagicMock(return_value=[{"level": "log"}])

        await save_observe_run(storage, backend, "login")

        backend.stop_capture_async.assert_awaited_once()
        assert (storage.run_dir / "page-source.html").read_text() == "<html/>"
        assert list((storage.run_dir / "screenshots").glob("*login*.png"))
        assert any(p.suffix == ".har" for p in storage.run_dir.iterdir())
