"""The orphaned-Chrome reaper: identification, signalling, and profile cleanup (#96)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from graftpunk import chrome_orphans
from graftpunk.chrome_orphans import (
    OWNER_SWITCH,
    ChromeProcess,
    ProcessOps,
    _default_keychain_missing,
    _pid_alive,
    base_browser_args,
    browser_temp_profile,
    find_orphans,
    list_chrome_processes,
    mock_keychain_args,
    owner_switch,
    reap_orphans,
    remove_browser_temp_profile,
    remove_stale_temp_profiles,
    terminate_nodriver_browser,
)

# A stand-in for Chrome's argv0. The space is deliberate: macOS ships Chrome
# under a path that has one, and the parser must not split the args column on
# it.
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def _row(pid: int, ppid: int, args: str, *, pad: bool = True) -> str:
    """One ``ps -eo pid=,ppid=,args=`` line. macOS and Linux right-align the numbers."""
    if pad:
        return f"{pid:>7} {ppid:>7} {args}"
    return f"{pid} {ppid} {args}"


def _chrome_args(*, port: int = 9222, owner: int | None = None, profile: str | None = None) -> str:
    """A Chrome command line as nodriver builds it."""
    args = f"{CHROME} --test-type --remote-debugging-port={port}"
    if owner is not None:
        args += f" {OWNER_SWITCH}={owner}"
    if profile is not None:
        args += f" --user-data-dir={profile}"
    return args


# A readable process table with no browser in it: the stale sweep's "nothing is
# using a profile" case. A blank table means ps failed, which is a different
# case with a different behaviour, so no sweep test may stand in for it.
_NO_BROWSERS = _row(1, 0, "/sbin/launchd")


def _proc(
    pid: int, ppid: int, *, owner: int | None = None, profile: str | None = None
) -> ChromeProcess:
    return ChromeProcess(
        pid=pid,
        ppid=ppid,
        args=_chrome_args(owner=owner, profile=profile),
        owner_pid=owner,
        user_data_dir=profile,
    )


class FakeKernel:
    """A fake process table, signal delivery and clock, offered as one ProcessOps.

    A signal that would end a process removes its row, so a test asserts on the
    table that is left rather than on which mock was called. The clock moves
    only when the code under test sleeps, or by ``read_costs`` when it reads
    the table, so a three second grace period costs the test nothing and a
    ``ps`` that hangs can be staged exactly.
    """

    def __init__(
        self,
        rows: dict[int, str],
        *,
        alive_pids: frozenset[int] = frozenset(),
        ignores_sigterm: frozenset[int] = frozenset(),
        kill_raises: dict[int, OSError] | None = None,
        sigkill_raises: dict[int, OSError] | None = None,
        read_costs: tuple[float, ...] = (),
    ) -> None:
        self.rows = dict(rows)
        self.alive_pids = alive_pids
        self.ignores_sigterm = ignores_sigterm
        self.kill_raises = kill_raises or {}
        self.sigkill_raises = sigkill_raises or {}
        self.read_costs = read_costs
        self.signals: list[tuple[int, int]] = []
        self.reads = 0
        self.now = 0.0

    @property
    def ops(self) -> ProcessOps:
        return ProcessOps(
            read_table=self.read_table,
            kill=self.kill,
            pid_alive=self.pid_alive,
            sleep=self.sleep,
            monotonic=self.monotonic,
        )

    def read_table(self) -> str:
        self.reads += 1
        if self.read_costs:
            # What this read costs the clock, in order; the last entry repeats.
            self.now += self.read_costs[min(self.reads - 1, len(self.read_costs) - 1)]
        return "\n".join(self.rows.values())

    def pid_alive(self, pid: int) -> bool:
        return pid in self.alive_pids

    def kill(self, pid: int, signum: int) -> None:
        self.signals.append((pid, signum))
        exc = self.sigkill_raises.get(pid) if signum == signal.SIGKILL else None
        if exc is None:
            exc = self.kill_raises.get(pid)
        if exc is not None:
            raise exc
        ends_it = signum == signal.SIGKILL or (
            signum == signal.SIGTERM and pid not in self.ignores_sigterm
        )
        if ends_it:
            self.rows.pop(pid, None)

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


def _ops(table: str) -> ProcessOps:
    """Ops whose only fake is the process table; nothing here signals anything."""
    return ProcessOps(read_table=lambda: table)


def _profile_dir(root: Path, name: str, *, age_seconds: float = 0.0) -> Path:
    """A directory under *root*, optionally backdated so the age guard sees it as stale."""
    path = root / name
    path.mkdir(parents=True)
    if age_seconds:
        old = time.time() - age_seconds
        os.utime(path, (old, old))
    return path


@pytest.fixture()
def armed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-arm the reaper, which the unit suite's autouse fixture disarms.

    Every test that takes this fixture also injects a fake process table or, in
    the one real-process test, a real table filtered to its own children.
    """
    monkeypatch.setattr(chrome_orphans, "_ARMED", True)


@pytest.fixture()
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``tempfile.gettempdir()`` at a sandbox, so no test can delete a real profile."""
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(root))
    return root


class TestBrowserArgs:
    def test_the_marker_defaults_to_this_process(self) -> None:
        assert owner_switch() == f"{OWNER_SWITCH}={os.getpid()}"

    def test_the_marker_names_an_explicit_pid(self) -> None:
        assert owner_switch(4242) == "--graftpunk-owner-pid=4242"

    def test_every_launch_site_starts_from_the_same_switches(self) -> None:
        assert base_browser_args() == ["--test-type", owner_switch()]

    def test_the_caller_gets_a_list_it_may_extend(self) -> None:
        """Each call returns a fresh list, so one site's extras cannot reach the other."""
        first = base_browser_args()
        first.append("--lang=en-US")

        assert base_browser_args() == ["--test-type", owner_switch()]


class TestTheMockKeychain:
    """Without a default keychain, macOS puts a dialog on the screen for Chrome."""

    @pytest.fixture()
    def security(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
        """Put a shell script in place of ``security``."""
        tool = tmp_path / "security"
        monkeypatch.setattr(
            chrome_orphans, "_DEFAULT_KEYCHAIN_ARGV", [str(tool), "default-keychain"]
        )

        def write(body: str) -> None:
            tool.write_text(f"#!/bin/sh\n{body}\n")
            tool.chmod(0o755)

        return write

    def test_the_shared_switches_have_it_only_on_macos_without_a_keychain(
        self, mock_keychain_switches: int
    ) -> None:
        assert mock_keychain_args() == ["--use-mock-keychain"] * mock_keychain_switches
        assert base_browser_args().count("--use-mock-keychain") == mock_keychain_switches

    def test_another_system_is_never_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(chrome_orphans, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(
            chrome_orphans, "_default_keychain_missing", lambda: pytest.fail("asked")
        )

        assert mock_keychain_args() == []

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only: runs a shell script")
    def test_the_answer_follows_home_within_a_process(
        self,
        security: Callable[[str], None],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        security(
            'test -e "$HOME/login.keychain" && exit 0\n'
            "echo 'security: SecKeychainCopyDefault: "
            "A default keychain could not be found.' >&2; exit 1"
        )
        with_keychain = tmp_path / "with"
        without = tmp_path / "without"
        with_keychain.mkdir()
        without.mkdir()
        (with_keychain / "login.keychain").touch()

        answers = []
        with capture_logs() as logs:
            for home in (with_keychain, without, with_keychain):
                monkeypatch.setenv("HOME", str(home))
                answers.append(_default_keychain_missing())

        assert answers == [False, True, False]
        assert logs == []

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only: runs a shell script")
    @pytest.mark.parametrize(
        "body",
        [
            None,
            "exec sleep 30",
            "echo 'security: SecKeychainCopyDefault: Internal error.' >&2; exit 1",
        ],
        ids=["no-such-tool", "times-out", "another-failure"],
    )
    def test_no_answer_counts_as_a_keychain_and_is_logged_once(
        self,
        body: str | None,
        security: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if body is not None:
            security(body)
        if body == "exec sleep 30":
            monkeypatch.setattr(chrome_orphans, "_KEYCHAIN_TIMEOUT_S", 0.2)

        with capture_logs() as logs:
            assert _default_keychain_missing() is False

        assert [(e["event"], e["log_level"]) for e in logs] == [
            ("default_keychain_unknown", "debug")
        ]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only: runs a shell script")
    def test_a_keychain_path_that_does_not_decode_is_a_keychain(
        self, security: Callable[[str], None]
    ) -> None:
        security(r"printf '/Users/\377/login.keychain-db\n'")

        assert _default_keychain_missing() is False

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS only: runs the real security")
    def test_macos_finds_no_keychain_in_an_empty_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "empty"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        assert _default_keychain_missing() is True


class TestIsArmed:
    """The public read of the switch, for the modules that consult it."""

    def test_the_unit_suite_runs_disarmed(self) -> None:
        assert chrome_orphans.is_armed() is False

    def test_it_follows_the_switch(self, armed: None) -> None:
        assert chrome_orphans.is_armed() is True


class TestListChromeProcesses:
    def test_parses_a_padded_table_and_reads_both_switches(self) -> None:
        table = "\n".join(
            [
                _row(1, 0, "/sbin/launchd"),
                _row(4242, 4240, _chrome_args(owner=4240, profile="/var/folders/T/uc_abc")),
            ]
        )

        (proc,) = list_chrome_processes(_ops(table))

        assert (proc.pid, proc.ppid) == (4242, 4240)
        assert proc.owner_pid == 4240
        assert proc.user_data_dir == "/var/folders/T/uc_abc"

    def test_parses_an_unpadded_table(self) -> None:
        (proc,) = list_chrome_processes(_ops(_row(50, 1, _chrome_args(owner=49), pad=False)))

        assert (proc.pid, proc.ppid, proc.owner_pid) == (50, 1, 49)

    def test_keeps_an_argv_that_contains_spaces_whole(self) -> None:
        (proc,) = list_chrome_processes(_ops(_row(4242, 1, _chrome_args())))

        assert proc.args.startswith(CHROME)
        assert "--remote-debugging-port=9222" in proc.args

    def test_a_marked_chromedriver_is_listed_and_an_unmarked_one_is_not(
        self, tmp_path: Path
    ) -> None:
        """chromedriver has no debugging port; a selenium launch in its own
        session gives it the owner marker instead (#335)."""
        uc_driver = tmp_path / "Application Support" / "undetected_chromedriver"
        uc_driver.mkdir(parents=True)
        uc_driver = uc_driver / "undetected_chromedriver"
        uc_driver.write_text("")
        table = "\n".join(
            [
                _row(800, 1, f"{uc_driver} --port=51000 {OWNER_SWITCH}=799"),
                _row(801, 1, "/opt/drivers/chromedriver --port=51001"),
                _row(802, 1, f'sh -c "chromedriver --port=51002 {OWNER_SWITCH}=799"'),
                _row(803, 1, f"/usr/bin/grep -- {OWNER_SWITCH}=799 chromedriver.log"),
                _row(804, 1, f"/opt/drivers/chromedriver --port=51004 {OWNER_SWITCH}=799"),
            ]
        )

        listed = list_chrome_processes(_ops(table))

        assert [(p.pid, p.owner_pid, p.user_data_dir) for p in listed] == [
            (800, 799, None),
            (804, 799, None),
        ]

    def test_a_chromedriver_in_uc_data_dir_is_listed_while_its_binary_is_absent(self) -> None:
        """undetected-chromedriver unlinks its binary and downloads a new one on
        each launch; an orphan of an earlier run still names that path."""
        uc_driver = f"{chrome_orphans._UC_DATA_DIR}/undetected_chromedriver"
        table = "\n".join(
            [
                _row(820, 1, f"{uc_driver}-absent-for-this-test --port=1 {OWNER_SWITCH}=799"),
                _row(821, 1, f"grep {uc_driver} {OWNER_SWITCH}=799"),
                _row(822, 1, f'/bin/sh -c "{uc_driver} {OWNER_SWITCH}=799"'),
            ]
        )

        assert [p.pid for p in list_chrome_processes(_ops(table))] == [820]

    def test_the_uc_data_dir_is_undetected_chromedrivers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Version pin: computed here, so the sweep runs without that library.

        ``Patcher.data_path`` is fixed under whatever HOME was set when some
        test first imported the library, and every test has its own HOME, so
        both paths are compared under the HOME the library used; comparing
        with the module constant passed or failed with test order.
        """
        patcher = pytest.importorskip("undetected_chromedriver.patcher")
        tail = os.path.relpath(chrome_orphans._uc_data_dir(), os.path.expanduser("~"))
        library_path = patcher.Patcher.data_path

        assert library_path.endswith(os.sep + tail)
        monkeypatch.setenv("HOME", library_path[: -len(os.sep + tail)])
        assert chrome_orphans._uc_data_dir() == library_path
        for platform, tail in [
            ("win32", "appdata/roaming/undetected_chromedriver"),
            ("linux", ".local/share/undetected_chromedriver"),
            ("darwin", "Library/Application Support/undetected_chromedriver"),
            ("freebsd14", ".undetected_chromedriver"),
        ]:
            assert chrome_orphans._uc_data_dir(platform).endswith(tail)

    def test_a_command_naming_a_chromedriver_path_is_not_a_chromedriver(
        self, tmp_path: Path
    ) -> None:
        """Only the executable counts: a ``grep`` or a shell whose argument is a
        chromedriver path, followed by the marker, is not chromedriver (#335)."""
        uc_driver = tmp_path / "Application Support" / "undetected_chromedriver"
        uc_driver.mkdir(parents=True)
        uc_driver = uc_driver / "undetected_chromedriver"
        uc_driver.write_text("")
        table = "\n".join(
            [
                _row(810, 1, f"grep {uc_driver} {OWNER_SWITCH}=799"),
                _row(811, 1, f"/usr/bin/grep {uc_driver} {OWNER_SWITCH}=799"),
                _row(812, 1, f'/bin/sh -c "/opt/chromedriver {OWNER_SWITCH}=799"'),
                _row(813, 1, f"/bin/sh -c /opt/chromedriver {OWNER_SWITCH}=799"),
            ]
        )

        assert list_chrome_processes(_ops(table)) == []

    def test_a_browser_without_a_debugging_port_is_not_listed(self) -> None:
        """The user's own Chrome and its renderers. No CDP port, never ours."""
        table = "\n".join([_row(700, 1, CHROME), _row(701, 700, f"{CHROME} --type=renderer")])

        assert list_chrome_processes(_ops(table)) == []

    def test_a_process_without_the_marker_has_no_owner(self) -> None:
        profile = "/var/folders/T/uc_x"

        (proc,) = list_chrome_processes(_ops(_row(4242, 1, _chrome_args(profile=profile))))

        assert proc.owner_pid is None
        assert proc.user_data_dir == profile

    def test_blank_and_short_rows_are_skipped(self) -> None:
        table = "\n\n   \nbroken\n" + _row(4242, 1, _chrome_args())

        assert [p.pid for p in list_chrome_processes(_ops(table))] == [4242]

    def test_a_non_numeric_owner_reads_as_no_owner(self) -> None:
        table = _row(4242, 1, f"{CHROME} --remote-debugging-port=9222 {OWNER_SWITCH}=nonsense")

        (proc,) = list_chrome_processes(_ops(table))

        assert proc.owner_pid is None

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only: the default reader runs ps")
    def test_a_missing_ps_yields_an_empty_table_and_one_warning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*args: object, **kwargs: object) -> None:
            raise FileNotFoundError("ps")

        monkeypatch.setattr("graftpunk.chrome_orphans.subprocess.run", boom)

        with capture_logs() as logs:
            assert list_chrome_processes() == []

        assert [e["event"] for e in logs] == ["chrome_process_table_unavailable"]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only: runs a shell script")
    def test_a_command_line_that_does_not_decode_does_not_hide_the_others(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ps = tmp_path / "ps"
        ps.write_text(
            "#!/bin/sh\n"
            r"printf '7 1 /bin/\377\n4242 1 chrome --remote-debugging-port=9222\n'"
            "\n"
        )
        ps.chmod(0o755)
        monkeypatch.setattr(chrome_orphans, "_PS_ARGV", [str(ps)])

        assert [p.pid for p in list_chrome_processes()] == [4242]


class TestFindOrphans:
    def test_a_marker_naming_a_dead_owner_is_an_orphan(self) -> None:
        proc = _proc(4242, 1, owner=999999)

        assert find_orphans([proc], ops=FakeKernel({}).ops) == [proc]

    def test_a_marker_naming_a_live_owner_is_left_alone(self) -> None:
        proc = _proc(4242, 4240, owner=4240)

        assert find_orphans([proc], ops=FakeKernel({}, alive_pids=frozenset({4240})).ops) == []

    def test_a_reparented_temp_profile_without_a_marker_is_an_orphan(self, temp_root: Path) -> None:
        """The legacy rule: browsers launched before the marker existed."""
        proc = _proc(4242, 1, profile=str(_profile_dir(temp_root, "uc_abc")))

        assert find_orphans([proc], ops=FakeKernel({}).ops) == [proc]

    def test_a_temp_profile_with_a_living_parent_is_left_alone(self, temp_root: Path) -> None:
        proc = _proc(4242, 4240, profile=str(_profile_dir(temp_root, "uc_abc")))

        assert find_orphans([proc], ops=FakeKernel({}).ops) == []

    def test_a_custom_profile_reparented_to_pid_1_is_left_alone(self, tmp_path: Path) -> None:
        """Somebody else's headless Chrome: no marker, no temp profile, not ours."""
        proc = _proc(4242, 1, profile=str(tmp_path / "chrome-profile"))

        assert find_orphans([proc], ops=FakeKernel({}).ops) == []

    def test_a_live_marker_beats_the_legacy_rule(self, temp_root: Path) -> None:
        """A deliberately detached run: ppid 1 and a temp profile, but its owner is alive."""
        proc = _proc(4242, 1, owner=4240, profile=str(_profile_dir(temp_root, "uc_abc")))

        assert find_orphans([proc], ops=FakeKernel({}, alive_pids=frozenset({4240})).ops) == []

    def test_the_matching_rule_is_logged_with_the_process(self, captured_logs) -> None:
        find_orphans([_proc(4242, 1, owner=999999)], ops=FakeKernel({}).ops)

        (event,) = [e for e in captured_logs if e["event"] == "chrome_orphan_found"]
        assert event["pid"] == 4242
        assert event["owner_pid"] == 999999
        assert event["rule"] == "owner_dead"


class TestReapOrphans:
    def test_a_disarmed_reaper_signals_nothing(self) -> None:
        """The unit suite's guard, asserted at the origin rather than trusted."""
        kernel = FakeKernel({4242: _row(4242, 1, _chrome_args(owner=999999))})

        assert reap_orphans(ops=kernel.ops) == []
        assert kernel.signals == []
        assert list(kernel.rows) == [4242]

    def test_nothing_to_do_sends_no_signals(self, armed: None) -> None:
        kernel = FakeKernel(
            {4242: _row(4242, 4240, _chrome_args(owner=4240))},
            alive_pids=frozenset({4240}),
        )

        assert reap_orphans(ops=kernel.ops) == []
        assert kernel.signals == []
        assert list(kernel.rows) == [4242]

    def test_an_orphan_that_exits_on_sigterm_is_never_killed(self, armed: None) -> None:
        kernel = FakeKernel({4242: _row(4242, 1, _chrome_args(owner=999999))})

        reaped = reap_orphans(ops=kernel.ops)

        assert [p.pid for p in reaped] == [4242]
        assert kernel.signals == [(4242, signal.SIGTERM)]
        assert kernel.rows == {}

    def test_an_orphan_that_ignores_sigterm_is_killed_after_the_grace(self, armed: None) -> None:
        kernel = FakeKernel(
            {4242: _row(4242, 1, _chrome_args(owner=999999))},
            ignores_sigterm=frozenset({4242}),
        )

        reaped = reap_orphans(grace_seconds=0.3, poll_interval=0.1, ops=kernel.ops)

        assert [p.pid for p in reaped] == [4242]
        assert kernel.signals == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
        assert kernel.rows == {}
        assert kernel.now == pytest.approx(0.3)

    def test_the_default_grace_reads_the_table_seven_times(self, armed: None) -> None:
        """Three seconds at half a second per poll: one scan and six checks, not thirty."""
        kernel = FakeKernel(
            {4242: _row(4242, 1, _chrome_args(owner=999999))},
            ignores_sigterm=frozenset({4242}),
        )

        reap_orphans(ops=kernel.ops)

        assert kernel.reads == 7
        assert kernel.now == pytest.approx(3.0)

    def test_a_process_that_vanished_is_logged_and_the_pass_continues(
        self, armed: None, captured_logs
    ) -> None:
        """A pid can exit between the scan and the signal. The next orphan still gets one."""
        kernel = FakeKernel(
            {
                4242: _row(4242, 1, _chrome_args(owner=999999)),
                4243: _row(4243, 1, _chrome_args(owner=999999)),
            },
            kill_raises={4242: ProcessLookupError(3, "No such process")},
        )

        reaped = reap_orphans(ops=kernel.ops)

        assert [p.pid for p in reaped] == [4243]
        assert (4243, signal.SIGTERM) in kernel.signals
        assert list(kernel.rows) == [4242]
        assert any(
            e["event"] == "chrome_orphan_cleanup_failed" and e["pid"] == 4242 for e in captured_logs
        ), captured_logs

    def test_a_kill_that_is_refused_is_logged_and_the_pass_continues(self, armed: None) -> None:
        kernel = FakeKernel(
            {4242: _row(4242, 1, _chrome_args(owner=999999))},
            kill_raises={4242: PermissionError(1, "Operation not permitted")},
        )

        with capture_logs() as logs:
            reaped = reap_orphans(ops=kernel.ops)

        assert reaped == []
        assert list(kernel.rows) == [4242]
        assert any(
            e["event"] == "chrome_orphan_cleanup_failed" and e["log_level"] == "warning"
            for e in logs
        ), logs

    def test_the_orphans_temp_profile_is_removed(self, armed: None, temp_root: Path) -> None:
        profile = _profile_dir(temp_root, "uc_dead")
        (profile / "Default").mkdir()
        kernel = FakeKernel({4242: _row(4242, 1, _chrome_args(owner=999999, profile=str(profile)))})

        reap_orphans(ops=kernel.ops)

        assert not profile.exists()

    def test_a_profile_outside_the_temp_dir_is_left(
        self, armed: None, tmp_path: Path, temp_root: Path
    ) -> None:
        """A plugin's persistent profile_dir is not ours to delete, uc_ name or not."""
        outside = _profile_dir(tmp_path / "persistent", "uc_keep")
        kernel = FakeKernel({4242: _row(4242, 1, _chrome_args(owner=999999, profile=str(outside)))})

        reaped = reap_orphans(ops=kernel.ops)

        assert [p.pid for p in reaped] == [4242]
        assert outside.exists()

    def test_a_killed_orphans_profile_is_removed(self, armed: None, temp_root: Path) -> None:
        """The SIGKILL path ends it too, so its directory goes with it."""
        profile = _profile_dir(temp_root, "uc_stubborn")
        kernel = FakeKernel(
            {4242: _row(4242, 1, _chrome_args(owner=999999, profile=str(profile)))},
            ignores_sigterm=frozenset({4242}),
        )

        reap_orphans(grace_seconds=0.3, poll_interval=0.1, ops=kernel.ops)

        assert kernel.signals == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
        assert not profile.exists()

    def test_a_refused_kill_leaves_the_orphans_profile_alone(
        self, armed: None, temp_root: Path
    ) -> None:
        """It is still running and may still be writing there. The stale sweep can have it."""
        profile = _profile_dir(temp_root, "uc_unkillable")
        kernel = FakeKernel(
            {4242: _row(4242, 1, _chrome_args(owner=999999, profile=str(profile)))},
            ignores_sigterm=frozenset({4242}),
            sigkill_raises={4242: PermissionError(1, "Operation not permitted")},
        )

        reaped = reap_orphans(grace_seconds=0.3, poll_interval=0.1, ops=kernel.ops)

        assert [p.pid for p in reaped] == [4242]
        assert profile.exists()

    def test_a_pid_reused_during_the_grace_is_not_killed(self, armed: None) -> None:
        """The orphan exits, the kernel hands its pid on, and the newcomer is not ours."""
        rows = {4242: _row(4242, 1, _chrome_args(owner=999999))}
        sent: list[tuple[int, int]] = []
        clock = {"now": 0.0}

        def kill(pid: int, signum: int) -> None:
            sent.append((pid, signum))
            if signum == signal.SIGTERM:
                rows[pid] = _row(pid, 1, f"{CHROME} --remote-debugging-port=9333")

        def tick(seconds: float) -> None:
            clock["now"] += seconds

        ops = ProcessOps(
            read_table=lambda: "\n".join(rows.values()),
            kill=kill,
            pid_alive=lambda pid: False,
            sleep=tick,
            monotonic=lambda: clock["now"],
        )

        reaped = reap_orphans(grace_seconds=0.3, poll_interval=0.1, ops=ops)

        assert [p.pid for p in reaped] == [4242]
        assert sent == [(4242, signal.SIGTERM)]

    def test_a_slow_process_table_ends_the_pass_at_its_budget(self, armed: None) -> None:
        """The whole pass gets the grace plus one ps timeout, not one per poll.

        The first read costs seven seconds here, which is what a ``ps`` that
        hangs to its own timeout costs a real pass. The polling that follows
        stops at the budget instead of running the grace period out on top of
        it.
        """
        kernel = FakeKernel(
            {4242: _row(4242, 1, _chrome_args(owner=999999))},
            ignores_sigterm=frozenset({4242}),
            read_costs=(7.0, 0.0),
        )

        reaped = reap_orphans(grace_seconds=3.0, poll_interval=0.5, ops=kernel.ops)

        assert [p.pid for p in reaped] == [4242]
        assert (4242, signal.SIGKILL) in kernel.signals
        # 3.0 of grace + the 5.0 ps timeout, measured from the start of the
        # pass: two polls after the slow first read, not six.
        assert kernel.now == pytest.approx(8.0)
        assert kernel.reads == 3

    def test_a_live_owners_chrome_is_never_signalled(self, armed: None) -> None:
        """Two rows, one orphan. The live owner's browser keeps running."""
        kernel = FakeKernel(
            {
                4242: _row(4242, 1, _chrome_args(owner=999999)),
                4243: _row(4243, 4240, _chrome_args(owner=4240)),
            },
            alive_pids=frozenset({4240}),
        )

        reap_orphans(ops=kernel.ops)

        assert [pid for pid, _ in kernel.signals] == [4242]
        assert list(kernel.rows) == [4243]


class TestRemoveStaleTempProfiles:
    def test_a_disarmed_sweep_deletes_nothing(self, temp_root: Path) -> None:
        stale = _profile_dir(temp_root, "uc_stale", age_seconds=7200)

        assert remove_stale_temp_profiles(ops=_ops(_NO_BROWSERS)) == []
        assert stale.exists()

    def test_an_old_unreferenced_profile_is_removed(self, armed: None, temp_root: Path) -> None:
        stale = _profile_dir(temp_root, "uc_stale", age_seconds=7200)

        removed = remove_stale_temp_profiles(ops=_ops(_NO_BROWSERS))

        assert removed == [stale]
        assert not stale.exists()

    def test_a_temp_root_with_whitespace_skips_the_sweep(
        self, armed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live --user-data-dir would truncate at the space; nothing is safe to delete."""
        spaced_root = tmp_path / "tmp dir"
        spaced_root.mkdir()
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(spaced_root))
        stale = _profile_dir(spaced_root, "uc_stale", age_seconds=7200)

        assert remove_stale_temp_profiles(ops=_ops(_NO_BROWSERS)) == []
        assert stale.exists()

    @pytest.mark.parametrize("shown", ["M-CM-)", "\ufffd\ufffd"], ids=["escaped", "undecodable"])
    def test_a_live_profile_is_kept_when_ps_garbles_the_temp_root(
        self, shown: str, armed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In the C locale ``ps`` prints an e acute as ``M-CM-)``."""
        root = tmp_path / "tmp_\u00e9"
        root.mkdir()
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(root))
        live = _profile_dir(root, "uc_live", age_seconds=7200)
        stale = _profile_dir(root, "uc_stale", age_seconds=7200)
        listed = str(live).replace("\u00e9", shown)
        table = _row(4242, 1, _chrome_args(owner=os.getpid(), profile=listed))

        assert remove_stale_temp_profiles(ops=_ops(table)) == [stale]
        assert live.exists()

    def test_an_unavailable_process_table_skips_the_sweep(
        self, armed: None, temp_root: Path
    ) -> None:
        """A blank table is ``ps`` failing, not a machine with no browsers running.

        Read as the latter it says every profile on the machine is unused, and
        the sweep deletes the profiles of live browsers.
        """
        stale = _profile_dir(temp_root, "uc_stale", age_seconds=7200)

        assert remove_stale_temp_profiles(ops=_ops("")) == []
        assert stale.exists()

    def test_a_live_profile_under_a_symlinked_temp_root_is_kept(
        self, armed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """macOS: ``gettempdir()`` says /var/..., the browser's argv says /private/var/...."""
        real_root = tmp_path / "private" / "tmp"
        real_root.mkdir(parents=True)
        link_root = tmp_path / "tmp"
        link_root.symlink_to(real_root, target_is_directory=True)
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(link_root))
        live = _profile_dir(real_root, "uc_live", age_seconds=7200)
        table = _row(4242, 1, _chrome_args(owner=os.getpid(), profile=str(live)))

        assert remove_stale_temp_profiles(ops=_ops(table)) == []
        assert live.exists()

    def test_a_fresh_profile_is_kept(self, armed: None, temp_root: Path) -> None:
        """Another process may have made it seconds ago, before its Chrome reached ps."""
        fresh = _profile_dir(temp_root, "uc_fresh")

        assert remove_stale_temp_profiles(ops=_ops(_NO_BROWSERS)) == []
        assert fresh.exists()

    def test_a_profile_a_live_browser_names_is_kept_however_old(
        self, armed: None, temp_root: Path
    ) -> None:
        """In use is decided from the parsed --user-data-dir, not a substring of the table."""
        live = _profile_dir(temp_root, "uc_live", age_seconds=7200)
        table = _row(4242, 1, _chrome_args(owner=os.getpid(), profile=str(live)))

        assert remove_stale_temp_profiles(ops=_ops(table)) == []
        assert live.exists()

    def test_a_profile_merely_mentioned_in_the_table_is_still_removed(
        self, armed: None, temp_root: Path
    ) -> None:
        """A path in some unrelated process's argv is not a browser using it."""
        stale = _profile_dir(temp_root, "uc_stale", age_seconds=7200)
        table = _row(4242, 1, f"/bin/cat {stale}")

        assert remove_stale_temp_profiles(ops=_ops(table)) == [stale]
        assert not stale.exists()

    def test_a_directory_that_is_not_a_profile_is_never_touched(
        self, armed: None, temp_root: Path
    ) -> None:
        other = _profile_dir(temp_root, "pytest-of-alice", age_seconds=7200)

        assert remove_stale_temp_profiles(ops=_ops(_NO_BROWSERS)) == []
        assert other.exists()

    def test_a_file_named_like_a_profile_is_not_removed(self, armed: None, temp_root: Path) -> None:
        path = temp_root / "uc_notadir"
        path.write_text("x")
        old = time.time() - 7200
        os.utime(path, (old, old))

        assert remove_stale_temp_profiles(ops=_ops(_NO_BROWSERS)) == []
        assert path.exists()


class TestTerminateNodriverBrowser:
    """The bounded sequence a signal handler is allowed to run (#96)."""

    @staticmethod
    def _browser(pid: int | None, profile: Path | None = None) -> SimpleNamespace:
        """A stand-in for a nodriver Browser: a subprocess handle and a config."""
        process = SimpleNamespace(pid=pid) if pid is not None else None
        config = SimpleNamespace(
            uses_custom_data_dir=False,
            user_data_dir=str(profile) if profile is not None else None,
        )
        return SimpleNamespace(_process=process, config=config)

    def test_a_disarmed_process_signals_nothing(self) -> None:
        kernel = FakeKernel({})

        terminate_nodriver_browser(self._browser(4242), ops=kernel.ops)

        assert kernel.signals == []

    def test_it_sends_one_sigterm(self, armed: None) -> None:
        kernel = FakeKernel({})

        terminate_nodriver_browser(self._browser(4242), ops=kernel.ops)

        assert kernel.signals == [(4242, signal.SIGTERM)]

    def test_it_leaves_the_temp_profile_for_the_stale_sweep(
        self, armed: None, temp_root: Path
    ) -> None:
        """Bounded work only: no rmtree between the signal and the process exiting."""
        profile = _profile_dir(temp_root, "uc_live")
        kernel = FakeKernel({})

        terminate_nodriver_browser(self._browser(4242, profile), ops=kernel.ops)

        assert profile.exists()

    def test_a_process_that_already_exited_is_not_an_error(self, armed: None) -> None:
        kernel = FakeKernel({}, kill_raises={4242: ProcessLookupError(3, "No such process")})

        terminate_nodriver_browser(self._browser(4242), ops=kernel.ops)

        assert kernel.signals == [(4242, signal.SIGTERM)]

    def test_a_refused_signal_is_not_an_error(self, armed: None) -> None:
        kernel = FakeKernel({}, kill_raises={4242: PermissionError(1, "Operation not permitted")})

        terminate_nodriver_browser(self._browser(4242), ops=kernel.ops)

        assert kernel.signals == [(4242, signal.SIGTERM)]

    def test_a_browser_with_no_subprocess_is_a_no_op(self, armed: None) -> None:
        kernel = FakeKernel({})

        terminate_nodriver_browser(self._browser(None), ops=kernel.ops)

        assert kernel.signals == []

    def test_it_reports_whether_the_signal_was_delivered(self, armed: None) -> None:
        """A caller that waits for the exit needs to know a signal went out."""
        kernel = FakeKernel({}, kill_raises={4343: ProcessLookupError(3, "No such process")})

        assert terminate_nodriver_browser(self._browser(4242), ops=kernel.ops) is True
        assert terminate_nodriver_browser(self._browser(4343), ops=kernel.ops) is False
        assert terminate_nodriver_browser(self._browser(None), ops=kernel.ops) is False

    def test_a_disarmed_process_reports_no_signal(self) -> None:
        kernel = FakeKernel({})

        assert terminate_nodriver_browser(self._browser(4242), ops=kernel.ops) is False


class TestBrowserTempProfile:
    """What nodriver made for a browser, and whether it is ours to touch."""

    @staticmethod
    def _browser(*, custom: bool, user_data_dir: str | None) -> SimpleNamespace:
        return SimpleNamespace(
            config=SimpleNamespace(uses_custom_data_dir=custom, user_data_dir=user_data_dir)
        )

    def test_a_custom_data_dir_is_never_reported(self, tmp_path: Path) -> None:
        browser = self._browser(custom=True, user_data_dir=str(tmp_path / "profile_dir"))

        assert browser_temp_profile(browser) is None

    def test_a_nodriver_made_dir_is_reported(self, temp_root: Path) -> None:
        profile = _profile_dir(temp_root, "uc_abc")
        browser = self._browser(custom=False, user_data_dir=str(profile))

        assert browser_temp_profile(browser) == profile

    def test_a_config_that_raises_is_reported_as_no_profile(self) -> None:
        class BoomConfig:
            @property
            def uses_custom_data_dir(self) -> bool:
                raise AttributeError("no such attribute")

        assert browser_temp_profile(SimpleNamespace(config=BoomConfig())) is None


class TestRemoveBrowserTempProfile:
    """The rmtree call that runs after a browser has already stopped, outside _ARMED."""

    @staticmethod
    def _browser(*, custom: bool, user_data_dir: str) -> SimpleNamespace:
        return SimpleNamespace(
            config=SimpleNamespace(uses_custom_data_dir=custom, user_data_dir=user_data_dir)
        )

    def test_a_temp_profile_under_the_temp_root_is_removed(self, temp_root: Path) -> None:
        profile = _profile_dir(temp_root, "uc_live")
        browser = self._browser(custom=False, user_data_dir=str(profile))

        removed = remove_browser_temp_profile(browser)

        assert removed == profile
        assert not profile.exists()

    def test_a_temp_profile_outside_the_temp_root_survives(
        self, tmp_path: Path, temp_root: Path
    ) -> None:
        outside = _profile_dir(tmp_path / "persistent", "uc_keep")
        browser = self._browser(custom=False, user_data_dir=str(outside))

        assert remove_browser_temp_profile(browser) is None
        assert outside.exists()

    def test_a_custom_profile_dir_survives_however_it_is_named(self, temp_root: Path) -> None:
        """The custom flag protects it before the name or location is ever checked."""
        custom = _profile_dir(temp_root, "uc_custom")
        browser = self._browser(custom=True, user_data_dir=str(custom))

        assert remove_browser_temp_profile(browser) is None
        assert custom.exists()

    def test_a_profile_a_dying_chrome_writes_again_is_removed_on_a_retry(
        self, temp_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Chrome writes Local State on its way out, after the first rmtree."""
        import shutil

        profile = _profile_dir(temp_root, "uc_dying")
        browser = self._browser(custom=False, user_data_dir=str(profile))
        real_rmtree = shutil.rmtree
        calls: list[Path] = []

        def rmtree_then_chrome_writes(path: Path, **kwargs: object) -> None:
            real_rmtree(path, **kwargs)
            calls.append(path)
            if len(calls) == 1:
                profile.mkdir()
                (profile / "Local State").write_text("{}")

        monkeypatch.setattr(chrome_orphans.shutil, "rmtree", rmtree_then_chrome_writes)

        assert remove_browser_temp_profile(browser) is None
        assert profile.exists()

        calls.clear()
        assert remove_browser_temp_profile(browser, attempts=3, retry_delay_s=0) == profile
        assert len(calls) == 2
        assert not profile.exists()


def _ps_rows(pids: set[int]) -> str:
    """One ``ps`` table, cut down to *pids*.

    A ``ps`` that exits non-zero fails the test with its exit status and
    stderr. The table is the reaper's only evidence, so a failed read must not
    pass for a table that lists nothing.
    """
    result = subprocess.run(  # noqa: S603 - PATH lookup of ps is intentional
        chrome_orphans._PS_ARGV,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(f"ps failed: exit {result.returncode}, {result.stderr.strip()!r}")
    wanted = {str(pid) for pid in pids}
    rows = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(maxsplit=1)
        if fields and fields[0] in wanted:
            rows.append(line)
    return "\n".join(rows)


def _ps_limited_to(pids: set[int], reads: list[str] | None = None) -> ProcessOps:
    """Real ops, but a table cut down to the pids this test spawned.

    Real ps and real os.kill, and nothing else on this machine can match: a
    genuine orphan from a real session must survive a test run untouched.

    The argv is the module's own, so this table is the table the code reads: a
    switch added there (``-ww``, which stops ps truncating the args column)
    reaches this test rather than being silently dropped from it.

    Each table read is appended to *reads* when given, so a failing assertion
    can show what the reaper saw.
    """

    def table() -> str:
        rows = _ps_rows(pids)
        if reads is not None:
            reads.append(rows)
        return rows

    return ProcessOps(read_table=table)


def _a_pid_that_is_gone() -> int:
    """A pid that has exited and been reaped, so ``os.kill(pid, 0)`` raises."""
    done = subprocess.Popen([sys.executable, "-c", ""])  # noqa: S603
    done.wait(timeout=30)
    try:
        os.kill(done.pid, 0)
    except ProcessLookupError:
        return done.pid
    pytest.skip("the pid was reused before the test could use it")


def _wait_until_listed(owners: dict[int, int]) -> None:
    """Return once one ``ps`` table lists every pid in *owners* with its owner marker.

    Until a child has exec'd, ``ps`` shows the parent's argv, which carries no
    switches. Waiting for the marker the reaper reads, with the owner pid it
    will judge, is waiting for the observable condition the reaper needs.
    Bounded at 10 seconds; the caller ends the children if this fails.
    """
    deadline = time.monotonic() + 10.0
    seen: dict[int, int | None] = {}
    while time.monotonic() < deadline:
        seen = {p.pid: p.owner_pid for p in list_chrome_processes(_ps_limited_to(set(owners)))}
        if all(seen.get(pid) == owner for pid, owner in owners.items()):
            return
        time.sleep(0.05)
    pytest.fail(f"the sleepers never appeared in ps with their markers: want {owners}, saw {seen}")


def _spawn_sleeper(owner_pid: int) -> subprocess.Popen:
    """A harmless stand-in for a Chrome: a sleeping python wearing Chrome's switches.

    No test starts a browser. The argv is all the reaper matches on, so a
    sleeper carrying --remote-debugging-port and the owner marker is
    indistinguishable to it from a real orphan.
    """
    return subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            "--remote-debugging-port=0",
            f"{OWNER_SWITCH}={owner_pid}",
        ]
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX only: no ps, no SIGTERM semantics")
class TestRealProcesses:
    """The one place real signals are sent, and only ever to this test's own children."""

    def test_this_process_is_alive(self) -> None:
        assert _pid_alive(os.getpid()) is True

    def test_a_reaped_child_is_not_alive(self) -> None:
        assert _pid_alive(_a_pid_that_is_gone()) is False

    def test_a_non_positive_pid_is_reported_alive_without_asking_the_kernel(self) -> None:
        """0 and negative pids name a process group, not one process; never signal one."""
        assert _pid_alive(0) is True
        assert _pid_alive(-1) is True

    def test_a_real_orphan_is_ended_and_a_live_owners_browser_is_not(self, armed: None) -> None:
        procs: list[subprocess.Popen] = []
        try:
            gone = _a_pid_that_is_gone()
            orphan = _spawn_sleeper(gone)
            procs.append(orphan)
            mine = _spawn_sleeper(os.getpid())
            procs.append(mine)
            _wait_until_listed({orphan.pid: gone, mine.pid: os.getpid()})
            reads: list[str] = []

            reaped = reap_orphans(ops=_ps_limited_to({orphan.pid, mine.pid}, reads))

            assert [p.pid for p in reaped] == [orphan.pid], (
                f"tables read: {reads!r}; owner {gone} alive: {_pid_alive(gone)}; "
                f"orphan exit status: {orphan.poll()}"
            )
            assert orphan.wait(timeout=10) == -signal.SIGTERM
            assert mine.poll() is None
        finally:
            for proc in procs:
                proc.kill()
                proc.wait(timeout=10)
