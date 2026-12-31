"""scripts/session_compat.py, run against the working tree's graftpunk.

The script's real use installs a release from PyPI; these tests pass this
interpreter instead, so they need no network and check that the child half
still runs on today's code.
"""

import importlib.util
import json
import pickle
import shutil
import sys
from pathlib import Path

import pytest
import requests

from graftpunk.encryption import decrypt_data
from tests.unit.session_compat_cases import EXPECTED_KIND, TEST_KEY

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "session_compat.py"
_spec = importlib.util.spec_from_file_location("session_compat", SCRIPT)
assert _spec is not None and _spec.loader is not None
session_compat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(session_compat)


def test_the_script_and_the_cases_agree_on_the_case_list():
    assert set(session_compat.CASES) == set(EXPECTED_KIND)


def test_generate_writes_every_case_and_removes_its_store(tmp_path):
    out = tmp_path / "out"
    session_compat.generate("working-tree", out, TEST_KEY, python=sys.executable)
    written = {p.name for p in out.iterdir()}
    for case in EXPECTED_KIND:
        assert {f"{case}.enc", f"{case}.expected.json"} <= written
        assert (f"{case}.metadata.json" in written) is (case != "flatfile")
    assert session_compat.STORE_DIRNAME not in written
    metadata = json.loads((out / "account.metadata.json").read_text())
    assert metadata["name"] == "myshop@alice"
    assert metadata["storage_location"].startswith(session_compat.PLACEHOLDER_CONFIG_DIR)


def test_generate_refuses_a_directory_that_holds_files(tmp_path):
    out = tmp_path / "1.44.0"
    out.mkdir()
    (out / "nodriver.enc").write_bytes(b"frozen")
    with pytest.raises(session_compat.CompatError, match="not an empty directory"):
        session_compat.generate("working-tree", out, TEST_KEY, python=sys.executable)
    assert [p.name for p in out.iterdir()] == ["nodriver.enc"]
    assert (out / "nodriver.enc").read_bytes() == b"frozen"


def _failing_child() -> str:
    false = shutil.which("false")
    assert false is not None
    return false  # ignores its arguments and exits 1, as a crashed child would


@pytest.mark.parametrize("existing", [False, True], ids=["new", "empty"])
def test_a_failed_generate_leaves_nothing_and_a_rerun_works(tmp_path, existing):
    parent = tmp_path / "fixtures"
    parent.mkdir()
    out = parent / "1.44.0"
    if existing:
        out.mkdir()
    with pytest.raises(session_compat.CompatError, match="failed"):
        session_compat.generate("working-tree", out, TEST_KEY, python=_failing_child())
    assert [p.name for p in parent.iterdir()] == (["1.44.0"] if existing else [])
    assert not existing or list(out.iterdir()) == []
    session_compat.generate("working-tree", out, TEST_KEY, python=sys.executable)
    assert [p.name for p in parent.iterdir()] == ["1.44.0"]
    assert (out / "nodriver.enc").exists()


def test_read_removes_the_key_it_wrote(session_store, capfd):
    session_store.seed("pickle")
    (session_store.root / ".session_key").unlink()
    status = session_compat.read(
        "working-tree", session_store.root, "myshop", TEST_KEY, python=sys.executable
    )
    assert status == 0
    assert capfd.readouterr().out.splitlines()[0] == "cookies: pref sid"
    assert not (session_store.root / ".session_key").exists()


def test_read_keeps_a_key_it_did_not_write(session_store, capfd):
    session_store.seed("pickle")
    session_compat.read(
        "working-tree", session_store.root, "myshop", TEST_KEY, python=sys.executable
    )
    capfd.readouterr()
    assert (session_store.root / ".session_key").read_bytes() == TEST_KEY


def test_read_reports_cookies_and_tokens(session_store, capfd):
    session_store.seed("pickle")
    status = session_compat.read(
        "working-tree", session_store.root, "myshop", TEST_KEY, python=sys.executable
    )
    assert status == 0
    assert capfd.readouterr().out.splitlines() == [
        "cookies: pref sid",
        "tokens: bearer csrf",
        "roles: xhr",
        "origins: xhr=https://myshop.example",
    ]


def test_read_exits_3_with_the_exception_name(session_store, capfd):
    status = session_compat.read(
        "working-tree", session_store.root, "nothing-here", TEST_KEY, python=sys.executable
    )
    assert status == session_compat.READ_FAILED
    assert capfd.readouterr().out.strip() == "SessionNotFoundError"


def test_read_refuses_to_replace_a_different_key(session_store):
    other = b"A" * 43 + b"="
    with pytest.raises(session_compat.CompatError, match="different key"):
        session_compat.read(
            "working-tree", session_store.root, "myshop", other, python=sys.executable
        )
    assert (session_store.root / ".session_key").read_bytes() == TEST_KEY


@pytest.mark.parametrize("fmt", ["pickle", "record"])
def test_write_stores_the_tokens_session_in_the_requested_format(tmp_path, capfd, fmt):
    store = tmp_path / "store"
    session_compat.write(store, "myshop", fmt, TEST_KEY, python=sys.executable)
    status = session_compat.read("working-tree", store, "myshop", TEST_KEY, python=sys.executable)
    assert status == 0
    assert capfd.readouterr().out.splitlines() == [
        "cookies: pref sid",
        "tokens: bearer csrf",
        "roles: xhr",
        "origins: xhr=https://myshop.example",
    ]
    plain = decrypt_data(
        (store / "sessions" / "myshop" / "session.pickle").read_bytes(), key=TEST_KEY
    )
    assert plain.startswith(b"{") is (fmt == "record")


@pytest.mark.parametrize("fmt", ["pickle", "record"])
def test_an_api_session_with_roles_is_written_read_and_written_back(tmp_path, capfd, fmt):
    store = tmp_path / "store"
    session_compat.write(store, "myshop", fmt, TEST_KEY, case="api-roles", python=sys.executable)
    assert session_compat.read(None, store, "myshop", TEST_KEY, write_back=True) == 0
    assert session_compat.read(None, store, "myshop", TEST_KEY) == 0
    assert capfd.readouterr().out.splitlines() == 2 * [
        "cookies: pref sid written_back",
        "tokens: ",
        "roles: xhr",
        "origins: xhr=https://myshop.example",
    ]


def test_a_write_back_that_stores_nothing_is_not_reported_as_kept(
    session_store, monkeypatch, capfd
):
    session_store.seed("pickle")
    assert session_compat.child_read("myshop", write_back=True) == 0
    capfd.readouterr()
    monkeypatch.setattr("graftpunk.cache.update_session_cookies", lambda *_: None)
    assert session_compat.child_read("myshop", write_back=True) == session_compat.READ_FAILED
    assert capfd.readouterr().out.splitlines() == ["write-back not stored"]


def test_write_refuses_a_slot_that_exists(session_store):
    before = session_store.seed("pickle")
    with pytest.raises(session_compat.CompatError, match="refusing to replace"):
        session_compat.write(
            session_store.root, "myshop", "record", TEST_KEY, python=sys.executable
        )
    assert session_store.raw("myshop") == before


def test_write_without_a_format_leaves_the_setting_unset_whatever_the_caller_has(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GRAFTPUNK_SESSION_FORMAT", "record")
    store = tmp_path / "store"
    session_compat.write(store, "myshop", None, TEST_KEY, python=sys.executable)
    plain = decrypt_data(
        (store / "sessions" / "myshop" / "session.pickle").read_bytes(), key=TEST_KEY
    )
    assert not plain.startswith(b"{")


def _two_fixtures(tmp_path):
    """One release directory with a slot case and the flat-file case."""
    fixtures = tmp_path / "fixtures"
    release = fixtures / "1.44.0"
    release.mkdir(parents=True)
    for name in ("nodriver.enc", "nodriver.metadata.json", "flatfile.enc"):
        shutil.copy(session_compat.DEFAULT_FIXTURES / "1.44.0" / name, release / name)
    (fixtures / "legacy").mkdir()  # not a release directory: never read
    return fixtures


def test_compare_finds_no_difference_between_two_runs_of_the_same_code(tmp_path, capfd):
    status = session_compat.compare(
        "working-tree", _two_fixtures(tmp_path), TEST_KEY, release_python=sys.executable
    )
    out = capfd.readouterr().out.splitlines()
    assert status == 0
    assert out[0].startswith("release: dill ")
    assert out[1] == "tree: " + out[0].split(": ", 1)[1]
    assert out[2:] == ["no differences from graftpunk working-tree: 2 fixtures"]


_NAMED_RAISES = (
    "results['fixtures']['1.44.0/nodriver']['named'] = {'raised': 'SessionExpiredError'}"
)


def _release_that_reads_differently(tmp_path, change: str = _NAMED_RAISES) -> str:
    """A stand-in release: runs the child, then changes one recorded value."""
    fake = tmp_path / "fake-release"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "subprocess.run([sys.executable, *args], check=True)\n"
        "out = Path(args[args.index('--out') + 1])\n"
        "results = json.loads(out.read_text())\n"
        f"{change}\n"
        "out.write_text(json.dumps(results))\n"
    )
    fake.chmod(0o755)
    return str(fake)


def test_compare_prints_each_differing_value_and_exits_1(tmp_path, capfd):
    status = session_compat.compare(
        "9.9.9",
        _two_fixtures(tmp_path),
        TEST_KEY,
        release_python=_release_that_reads_differently(tmp_path),
    )
    out = capfd.readouterr().out.splitlines()
    assert status == session_compat.COMPARE_DIFFERS
    # Two version lines, the differing values, and the count.
    assert out[-1] == f"{len(out) - 3} values differ from graftpunk 9.9.9"
    expected = 'fixtures/1.44.0/nodriver/named/raised: graftpunk 9.9.9 "SessionExpiredError"'
    assert f"{expected} | working tree <absent>" in out
    assert not [line for line in out if "flatfile" in line]


def test_compare_refuses_a_directory_with_no_release_fixtures(tmp_path):
    (tmp_path / "legacy").mkdir()
    with pytest.raises(session_compat.CompatError, match="holds no <version>/ directories"):
        session_compat.compare("1.44.0", tmp_path, TEST_KEY, release_python=sys.executable)


def test_differences_names_the_path_of_each_changed_or_missing_value():
    old = {"a/x": {"named": {"type": "S", "n": 1}}, "gone": {"k": 1}}
    new = {"a/x": {"named": {"type": "S", "n": 2}}}
    assert session_compat.differences(old, new, old_label="1.44.0") == [
        "a/x/named/n: graftpunk 1.44.0 1 | working tree 2",
        "gone/k: graftpunk 1.44.0 1 | working tree <absent>",
    ]
    assert session_compat.differences(old, old, old_label="1.44.0") == []


def test_compare_reports_a_dependency_version_that_differs(tmp_path, capfd):
    """graftpunk's own version is printed and not compared; another library's is."""
    change = (
        "results['environment']['requests'] = '0.0.1'; "
        "results['environment']['graftpunk'] = '9.9.9'"
    )
    status = session_compat.compare(
        "9.9.9",
        _two_fixtures(tmp_path),
        TEST_KEY,
        release_python=_release_that_reads_differently(tmp_path, change),
    )
    out = capfd.readouterr().out.splitlines()
    assert status == session_compat.COMPARE_DIFFERS
    assert "graftpunk 9.9.9" in out[0]
    assert len(out) == 4
    assert out[2].startswith('environment/requests: graftpunk 9.9.9 "0.0.1" | working tree "')


def test_the_release_is_pinned_to_the_locked_versions(tmp_path):
    import tomllib

    lock = tomllib.loads((session_compat.REPO_ROOT / "uv.lock").read_text())
    locked = {p["name"]: p["version"] for p in lock["package"]}
    constraints = session_compat._locked_constraints(tmp_path).read_text().splitlines()
    for name in ("requests", "dill", "urllib3"):
        assert any(line.startswith(f"{name}=={locked[name]}") for line in constraints), name
    assert not any(line.startswith(("graftpunk==", "-e")) for line in constraints)


def _bad_payload_lines(out: str) -> dict[tuple[str, str], str]:
    lines = {}
    for line in out.splitlines()[:-1]:
        _mark, case, reader, _rest = line.split(" ", 3)
        lines[case, reader.rstrip(":")] = line
    return lines


def test_bad_payloads_reads_every_case_with_every_reader(capfd):
    status = session_compat.bad_payloads("working-tree", TEST_KEY, release_python=sys.executable)
    out = capfd.readouterr().out
    total = len(session_compat.BAD_PAYLOADS) * len(session_compat.BAD_PAYLOAD_READERS)
    assert status == 0
    assert out.splitlines()[-1] == f"0 of {total} outcomes differ from graftpunk working-tree"
    lines = _bad_payload_lines(out)
    assert len(lines) == total
    assert all(line.startswith("= ") for line in lines.values())
    tree = {key: line.split(" | working tree: ", 1)[1] for key, line in lines.items()}
    assert tree["empty", "load_session"] == (
        "raises SessionExpiredError [error failed_to_load_session]"
    )
    assert tree["cookies_not_a_jar", "load_session"] == "returns BrowserSession"
    assert tree["cookies_not_a_jar", "load_session_for_api_from_bytes"] == (
        "raises SessionExpiredError"
    )
    assert tree["raises_graftpunk_error", "load_session_for_api"] == "raises BrowserError"
    assert tree["newer_record", "update_session_cookies"] == (
        "returns [warning session_save_skipped_load_failed]"
    )


def test_bad_payloads_marks_an_outcome_that_differs(tmp_path, capfd):
    change = (
        "results['payloads']['empty']['load_session'] = {'outcome': 'raises EOFError', 'logs': []}"
    )
    status = session_compat.bad_payloads(
        "1.0.0", TEST_KEY, release_python=_release_that_reads_differently(tmp_path, change)
    )
    out = capfd.readouterr().out
    assert status == 0
    differing = [line for line in out.splitlines() if line.startswith("! ")]
    assert differing == [
        "! empty load_session: 1.0.0: raises EOFError | working tree: "
        "raises SessionExpiredError [error failed_to_load_session]"
    ]
    assert out.splitlines()[-1].startswith("1 of ")


def test_payload_content_ignores_which_equal_strings_are_one_object():
    shared = "/a/path"
    copied = "".join(["/a/", "path"])
    one, two = pickle.dumps([shared, shared]), pickle.dumps([shared, copied])
    assert one != two
    assert session_compat.payload_content(one) == session_compat.payload_content(two)


def test_payload_content_differs_when_a_cookie_does():
    def stored(value: str) -> str:
        session = requests.Session()
        session.cookies.set("sid", value, domain="shop.test", path="/")
        return session_compat.payload_content(pickle.dumps(session))

    assert stored("1") == stored("1") != stored("2")
    assert "requests.sessions.Session" in stored("1") and "'sid'" in stored("1")
