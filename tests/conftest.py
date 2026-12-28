"""Pytest configuration for graftpunk tests."""

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest
import structlog
from structlog._config import BoundLoggerLazyProxy
from structlog.testing import capture_logs

# Add src directory to sys.path for test imports
src_dir = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(src_dir))

# MODULE SCOPE, not a fixture: this root conftest.py is imported before ANY
# test module, at collection time — before per-test fixtures ever run.
# graftpunk.cli.main runs workstation_env.ensure_bootstrap() at ITS module
# scope too, so merely collecting a test module that imports (directly or
# transitively) graftpunk.cli.main triggers bootstrap against whatever
# GRAFTPUNK_CONFIG_DIR is live in the real process environment — which, on a
# developer machine with a populated ~/.config/graftpunk/env, means real
# statics (e.g. GRAFTPUNK_BROWSER_EXECUTABLE_PATH) get injected into
# os.environ. ensure_bootstrap()/inject_static() are idempotent-once-per-
# process, so that leak is permanent for the rest of the pytest run and
# contaminates unrelated tests (isolated_config's per-test monkeypatch runs
# far too late to prevent it). Point GRAFTPUNK_CONFIG_DIR at a fresh, empty
# temp directory (no `env` file in it) before collection can import anything,
# so collection-time bootstrap reads an absent file instead of the real one.
# setdefault (not setenv) so an operator/CI override of GRAFTPUNK_CONFIG_DIR
# still wins.
os.environ.setdefault(
    "GRAFTPUNK_CONFIG_DIR",
    tempfile.mkdtemp(prefix="graftpunk-test-config-"),
)

# MODULE SCOPE too, for the same reason, and for every subprocess a test starts
# with this process's environment (a generated project's own pytest, a
# `python -c`, gp): graftpunk reads the home directory (the observe storage
# under ~/.local/share/graftpunk, ~/.config/graftpunk) and no XDG variable, so
# HOME (USERPROFILE on Windows) points at an empty directory for the session,
# and _isolated_home moves it under each test's tmp_path. uv finds its cache
# and its managed Pythons through HOME, so those stay where they were, or a
# test that runs `uv build` would download into an empty cache.
_REAL_HOME = Path.home()
os.environ.setdefault(
    "UV_CACHE_DIR",
    str(Path(os.environ.get("XDG_CACHE_HOME") or _REAL_HOME / ".cache") / "uv"),
)
os.environ.setdefault(
    "UV_PYTHON_INSTALL_DIR",
    str(Path(os.environ.get("XDG_DATA_HOME") or _REAL_HOME / ".local" / "share") / "uv" / "python"),
)
_SESSION_HOME = tempfile.mkdtemp(prefix="graftpunk-test-home-")
os.environ["HOME"] = _SESSION_HOME
os.environ["USERPROFILE"] = _SESSION_HOME


def pytest_unconfigure(config: pytest.Config) -> None:
    """Remove the session HOME. pytest runs this hook in the controller and in
    each xdist worker, each of which made its own."""
    shutil.rmtree(_SESSION_HOME, ignore_errors=True)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate each test with its own config directory.

    This fixture:
    - Creates a temporary config directory for each test
    - Sets GRAFTPUNK_CONFIG_DIR to the temp directory
    - Resets the global settings instance before each test
    - Invalidates workstation_env's process-global cache/bootstrap flag so
      load() re-reads from THIS test's config dir instead of whatever was
      cached under a previous config dir (collection-time or another test's)
    """
    # Dot-prefixed: plugin_project.first_party_packages now scans tmp_path's
    # own top-level entries to match ruff's first-party detection, and a
    # sibling directory literally named "graftpunk" would be misread as the
    # project's own first-party package instead of the installed dependency
    # by any test that builds a scratch project directly in tmp_path.
    config_dir = tmp_path / ".graftpunk-test-config"
    config_dir.mkdir(parents=True, exist_ok=True)

    # Set environment variable for config directory
    monkeypatch.setenv("GRAFTPUNK_CONFIG_DIR", str(config_dir))
    # It would name the developer's own accounts file, outside that directory.
    monkeypatch.delenv("GRAFTPUNK_ACCOUNTS_FILE", raising=False)

    from graftpunk import workstation_env
    from graftpunk.config import reset_settings

    # Reset global settings to pick up new config
    reset_settings()
    # Retire the per-file autouse _invalidate_cache() fixtures' reason for
    # existing: this single call, at this single seam, makes every test see
    # its own config_dir's workstation env file (or lack of one).
    workstation_env._invalidate_cache()
    # Each bare name is checked for labelled siblings once per process (#197);
    # each test is its own process as far as that check is concerned.
    monkeypatch.setattr("graftpunk.cache._bare_slot_sibling_checked", set())

    yield config_dir

    workstation_env._invalidate_cache()


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """HOME (and USERPROFILE) at an empty directory under the test's own
    tmp_path, so neither the test nor a subprocess it starts with this
    process's environment reads the developer's home (the module-scope note
    above says why). Dot-prefixed, as isolated_config's directory is."""
    home = tmp_path / ".graftpunk-test-home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


@pytest.fixture(autouse=True)
def _isolated_observe_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the observe storage directory a caller reads at call time
    (``graftpunk.observe.OBSERVE_BASE_DIR``) at an empty directory of the test's own.

    The fixtures check looks up a schema 4 sidecar's observe run there, and a
    test must never find, or read, a run under the developer's real
    ``~/.local/share/graftpunk``. A test that wants a run patches it again."""
    monkeypatch.setattr("graftpunk.observe.OBSERVE_BASE_DIR", tmp_path / ".graftpunk-test-observe")


@pytest.fixture(autouse=True)
def _reset_structlog():
    """Reset structlog after each test to prevent closed file handle errors.

    CliRunner captures stderr with a temporary file. When configure_logging()
    runs inside CliRunner, structlog binds loggers to that temp file. After
    the test, CliRunner closes the file. We reset structlog to prevent stale
    references.

    It also resets before each test: importing ``graftpunk.cli.main`` runs
    ``configure_logging()``, so without this the first test on each xdist
    worker sees the CLI's configuration while every later test sees an
    unconfigured structlog, and a test that reads log output passes or fails by
    which worker ran it first. It imports ``graftpunk.cli.main`` before the
    reset because collection does not always do so (a run of one test module
    that never imports it), and the unit suite's ``_wide_consoles`` fixture,
    which runs after this one, would otherwise import it inside the test.
    Unconfigured, graftpunk's own loggers write WARNING and above to stderr
    (graftpunk.logging.get_logger).

    Note: With cache_logger_on_first_use=False (our current setting), the
    bind-cache clearing loop below is no longer strictly necessary, but we
    keep it as defense-in-depth in case caching is re-enabled.
    """
    import graftpunk.cli.main  # noqa: F401

    structlog.reset_defaults()
    yield
    structlog.reset_defaults()
    for module in list(sys.modules.values()):
        for attr in getattr(module, "__dict__", {}).values():
            if isinstance(attr, BoundLoggerLazyProxy):
                attr.__dict__.pop("bind", None)


@pytest.fixture
def gp_logging() -> None:
    """Configure logging the way the gp CLI does before any command runs.

    Opt-in, for a test that invokes a command without main.py's bootstrap (a
    sub-app built directly, or the real app under CliRunner) and asserts on its
    exact output. Without it, structlog is unconfigured (_reset_structlog above
    restores structlog's own defaults), so graftpunk's loggers use their quiet
    stderr fallback rather than the CLI's configuration. _reset_structlog stays
    as it is because other tests rely on that unconfigured library-consumer
    state, or configure DEBUG themselves; it resets this configuration after the
    test too.
    """
    from graftpunk.logging import configure_logging

    configure_logging(level="WARNING")


@pytest.fixture
def captured_logs():  # noqa: ANN201
    """``capture_logs()`` over structlog's unfiltered defaults, so INFO is captured.

    ``capture_logs`` replaces only the processors and keeps the wrapper class,
    so a WARNING filter installed by ``configure_logging()`` (the CLI, or the
    ``gp_logging`` fixture) would drop INFO events before the capture.
    ``reset_defaults()`` restores structlog's unfiltered builtins first (the
    autouse ``_reset_structlog`` fixture does the same after every test, so
    this changes nothing for its neighbours). Inside the block structlog is
    configured, so graftpunk's loggers log through it.
    """
    structlog.reset_defaults()
    with capture_logs() as logs:
        yield logs
