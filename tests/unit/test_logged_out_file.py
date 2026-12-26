"""``logged-out.json``: the writer, the one reader, and the join onto digest rows."""

from __future__ import annotations

import json
import stat
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from graftpunk.contracts import current_schema
from graftpunk.har.logged_out import (
    LOGGED_OUT_FILE,
    Ignored,
    Location,
    LoggedOut,
    LoggedOutEntry,
    ProbeResponse,
    join,
    read_logged_out,
    run_facts,
)
from graftpunk.har.model import RowRef
from graftpunk.observe.probe import write_logged_out
from tests.unit.probe_har import JWT, SESSION_VALUE, write_probe_run
from tests.unit.probe_site import run_probe

_ENTRY = LoggedOutEntry(
    "GET /api/me",
    0,
    "GET",
    False,
    30,
    probe_class="rejected",
    first_status=401,
    final_status=401,
    media_type="application/json",
    body_length=24,
)
_SKIP = LoggedOutEntry("GET /logout", 16, "GET", False, 0, not_probed="logout_url")
_RESP = ProbeResponse(
    401,
    "",
    401,
    "https://myshop.example/api/me",
    "application/json",
    '{"error": "x"}',
    14,
    headers_sent=("User-Agent", "Host", "accept-encoding"),
    proxy_used=False,
)
_FULL = LoggedOutEntry(
    "POST /graphql (Viewer)",
    3,
    "POST",
    True,
    80,
    recorded_status=200,
    recorded_media_type="application/json",
    recorded_json=True,
    host="api.myshop.example",
    withheld_headers=("X-Shop-Client",),
    withheld_unnamed=1,
    probe_class="empty_data",
    first_status=302,
    location=Location("https", "myshop.example", "/login"),
    final_location=Location("https", "myshop.example", "/orders/{order_id}"),
    redirects=1,
    final_status=200,
    final_path="/orders/{order_id}",
    media_type="application/json",
    holds_login_form=True,
    cut=True,
    body_length=40,
    offsite_host="elsewhere.example",
    emptied_paths=("data.viewer",),
    emptied_check="null",
    emptied_lists=("data.orders",),
    emptied_count=2,
)


def test_the_file_round_trips(tmp_path: Path) -> None:
    path = write_logged_out(
        tmp_path, (_ENTRY, _SKIP), run_facts((_RESP,)), now=datetime(2026, 11, 27, tzinfo=UTC)
    )
    assert path == tmp_path / LOGGED_OUT_FILE
    read = read_logged_out(tmp_path / LOGGED_OUT_FILE)
    assert isinstance(read, LoggedOut)
    assert read.entries == (_ENTRY, _SKIP)
    assert read.schema == current_schema("logged_out")
    assert read.probed_at == "2026-11-27T00:00:00+00:00"
    assert {n.lower() for n in read.headers_sent} == {"user-agent", "host", "accept-encoding"}
    assert json.loads(path.read_text())["entries"][0]["class"] == "rejected"


def test_an_entry_with_every_field_set_round_trips(tmp_path: Path) -> None:
    write_logged_out(tmp_path, (_FULL,), run_facts((_RESP,)))
    read = read_logged_out(tmp_path / LOGGED_OUT_FILE)
    assert isinstance(read, LoggedOut)
    assert read.entries == (_FULL,)


def test_every_entry_key_is_always_present(tmp_path: Path) -> None:
    doc = json.loads(write_logged_out(tmp_path, (_SKIP,), run_facts(())).read_text())
    assert set(doc["entries"][0]) == {
        "endpoint_key",
        "entry_index",
        "method",
        "graphql",
        "recorded_size",
        "recorded_status",
        "recorded_media_type",
        "recorded_json",
        "host",
        "withheld_headers",
        "withheld_unnamed",
        "class",
        "login_signal",
        "not_probed",
        "error",
        "first_status",
        "location",
        "final_location",
        "redirects",
        "unfollowed",
        "final_status",
        "final_path",
        "media_type",
        "holds_login_form",
        "cut",
        "body_length",
        "offsite_host",
        "emptied_paths",
        "emptied_check",
        "emptied_lists",
        "emptied_count",
    }


def test_a_failed_requests_error_round_trips(tmp_path: Path) -> None:
    failed = replace(_SKIP, not_probed="request_failed", error="SSLError")
    write_logged_out(tmp_path, (failed,), run_facts(()))
    read = read_logged_out(tmp_path / LOGGED_OUT_FILE)
    assert isinstance(read, LoggedOut)
    assert read.entries == (failed,)


@pytest.mark.parametrize(
    ("reason", "error"), [("logout_url", "SSLError"), ("request_failed", "could not reach x")]
)
def test_an_error_is_a_failed_requests_type_name(reason, error) -> None:
    with pytest.raises(ValueError, match="error"):
        replace(_SKIP, not_probed=reason, error=error)


def test_a_count_of_withheld_headers_is_never_negative() -> None:
    with pytest.raises(ValueError, match="withheld"):
        replace(_SKIP, withheld_unnamed=-1)


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"), KeyboardInterrupt()])
@pytest.mark.parametrize("step", ["fchmod", "replace"])
def test_a_write_that_does_not_finish_leaves_the_earlier_file(
    tmp_path: Path, monkeypatch, error, step
) -> None:
    path = write_logged_out(tmp_path, (_ENTRY,), run_facts((_RESP,)))
    before = path.read_bytes()

    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(f"graftpunk.observe.storage.os.{step}", fail)
    with pytest.raises(type(error)):
        write_logged_out(tmp_path, (_SKIP,), run_facts(()))
    assert path.read_bytes() == before
    assert list(tmp_path.glob("*logged-out*")) == [path]


def test_the_file_is_private(tmp_path: Path) -> None:
    mode = write_logged_out(tmp_path, (_ENTRY,), run_facts((_RESP,))).stat().st_mode
    assert stat.S_IMODE(mode) == 0o600


def test_no_file_reads_as_none(tmp_path: Path) -> None:
    assert read_logged_out(tmp_path / LOGGED_OUT_FILE) is None


def _document(tmp_path: Path) -> dict[str, object]:
    return json.loads(write_logged_out(tmp_path, (_ENTRY,), run_facts((_RESP,))).read_text())


@pytest.mark.parametrize(
    "schema",
    [{}, {"schema": 0}, {"schema": 2}, {"schema": "1"}],
    ids=["missing", "zero", "newer", "text"],
)
def test_an_unknown_schema_is_ignored_with_one_line(
    tmp_path: Path, schema: dict[str, object]
) -> None:
    doc = _document(tmp_path)
    del doc["schema"]
    (tmp_path / LOGGED_OUT_FILE).write_text(json.dumps({**doc, **schema}))
    read = read_logged_out(tmp_path / LOGGED_OUT_FILE)
    assert isinstance(read, Ignored)
    assert read.line == (
        "logged-out.json is ignored: its schema is missing or not one this graftpunk reads "
        "(a newer graftpunk wrote it, or it was edited); run gp observe probe again to replace it."
    )


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        '{"schema": 1, "entries": [{"class": "sideways"}]}',
        '{"schema": 1}',
        "[]",
        "",
        '{"schema": 1, "probed_at": "x", "headers_sent": [], "proxy_used": false, "entries": 5}',
    ],
)
def test_a_file_that_does_not_read_is_ignored(tmp_path: Path, text: str) -> None:
    (tmp_path / LOGGED_OUT_FILE).write_text(text)
    read = read_logged_out(tmp_path / LOGGED_OUT_FILE)
    assert isinstance(read, Ignored)
    assert read.line.startswith(
        "logged-out.json is ignored: it cannot be read as a logged-out probe ("
    )
    assert read.line.endswith("); run gp observe probe again to replace it.")


def _entry_document(tmp_path: Path, **changes: object) -> dict[str, object]:
    doc = _document(tmp_path)
    entries = doc["entries"]
    assert isinstance(entries, list)
    entries[0] = {**entries[0], **changes}
    return doc


@pytest.mark.parametrize(
    "changes",
    [
        {"class": None},
        {"class": "rejected", "not_probed": "logout_url"},
        {"login_signal": "login_form"},
        {"not_probed": "nonsense", "class": None},
        {"graphql": "yes"},
        {"entry_index": "0"},
        {"recorded_size": True},
        {"location": {"scheme": "https"}},
        {"emptied_paths": "data.viewer"},
        {"first_status": "401"},
        {"cut": 1},
        {"recorded_json": None},
        {"emptied_check": "sometimes"},
        {"class": None, "not_probed": "method", "cut": True},
    ],
    ids=[
        "no class or reason",
        "both",
        "stray signal",
        "unknown reason",
        "graphql text",
        "index text",
        "size bool",
        "partial location",
        "paths text",
        "status text",
        "cut number",
        "json null",
        "unknown check",
        "cut and not probed",
    ],
)
def test_an_entry_that_breaks_a_rule_ignores_the_file(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    (tmp_path / LOGGED_OUT_FILE).write_text(json.dumps(_entry_document(tmp_path, **changes)))
    assert isinstance(read_logged_out(tmp_path / LOGGED_OUT_FILE), Ignored)


def test_an_ignored_line_never_echoes_file_content(tmp_path: Path) -> None:
    (tmp_path / LOGGED_OUT_FILE).write_text(
        json.dumps(_entry_document(tmp_path, **{"class": "hunter2-sideways"}))
    )
    read = read_logged_out(tmp_path / LOGGED_OUT_FILE)
    assert isinstance(read, Ignored)
    assert "hunter2" not in read.line


def test_deep_nesting_is_ignored_not_raised(tmp_path: Path) -> None:
    (tmp_path / LOGGED_OUT_FILE).write_text("[" * 100000)
    assert isinstance(read_logged_out(tmp_path / LOGGED_OUT_FILE), Ignored)


def test_a_file_that_is_not_text_is_ignored(tmp_path: Path) -> None:
    (tmp_path / LOGGED_OUT_FILE).write_bytes(b"\xff\xfe\x00")
    assert isinstance(read_logged_out(tmp_path / LOGGED_OUT_FILE), Ignored)


def test_join_by_har_index_then_key() -> None:
    rows = [
        RowRef(0, 0, "GET /api/me"),
        RowRef(1, 7, "GET /api/catalog"),
        RowRef(2, None, "GET /api/x"),
    ]
    moved = replace(_ENTRY, endpoint_key="GET /api/me/v2")
    by_key = replace(_ENTRY, entry_index=99, endpoint_key="GET /api/catalog")
    lost = replace(_ENTRY, entry_index=98, endpoint_key="GET /gone")
    joined, unjoined = join([moved, by_key, lost], rows)
    assert joined == {0: moved, 1: by_key}
    assert unjoined == 1


def test_an_entry_without_an_index_joins_by_key_only() -> None:
    rows = [RowRef(0, None, "GET /api/me"), RowRef(1, None, "GET /api/x")]
    entry = replace(_ENTRY, entry_index=None)
    joined, unjoined = join([entry], rows)
    assert joined == {0: entry}
    assert unjoined == 0


def test_an_entry_goes_to_every_row_sharing_its_index() -> None:
    rows = [RowRef(0, 4, "GET /a"), RowRef(1, 4, "GET /b")]
    entry = replace(_ENTRY, entry_index=4, endpoint_key="GET /zzz")
    assert join([entry], rows) == ({0: entry, 1: entry}, 0)


def test_an_index_hit_beats_a_key_hit_whatever_the_order() -> None:
    rows = [RowRef(0, 0, "GET /api/me")]
    by_index = replace(_ENTRY, entry_index=0, endpoint_key="GET /api/old")
    by_key = replace(_ENTRY, entry_index=99, endpoint_key="GET /api/me", final_status=500)
    assert join([by_index, by_key], rows) == ({0: by_index}, 0)
    assert join([by_key, by_index], rows) == ({0: by_index}, 0)


def test_two_entries_in_one_tier_keep_the_later() -> None:
    rows = [RowRef(0, 0, "GET /api/me")]
    first = replace(_SKIP, entry_index=0)
    later = replace(_ENTRY, entry_index=0)
    assert join([first, later], rows) == ({0: later}, 0)
    first_key = replace(_SKIP, entry_index=None, endpoint_key="GET /api/me")
    later_key = replace(_ENTRY, entry_index=None, endpoint_key="GET /api/me")
    assert join([first_key, later_key], rows) == ({0: later_key}, 0)


def test_the_file_holds_no_body_cookie_header_value_or_proxy_url(
    tmp_path: Path, probe_site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://ada:hunter2@proxy.myshop.example:3128")
    run_dir = write_probe_run(tmp_path)
    result = run_probe(run_dir, probe_site)
    text = write_logged_out(run_dir, result.entries, run_facts(result.outcomes)).read_text()
    for needle in (
        SESSION_VALUE,
        JWT,
        "web-7",
        "login required",
        "Print preview",
        "Ada",
        "proxy.myshop.example",
        "hunter2",
        "ref=promo",
        "Mozilla/5.0",
    ):
        assert needle not in text, needle
    assert json.loads(text)["proxy_used"] is True


def test_the_listed_headers_are_the_ones_the_server_saw(tmp_path: Path, probe_site) -> None:
    run_dir = write_probe_run(tmp_path)
    result = run_probe(run_dir, probe_site)
    listed = json.loads(
        write_logged_out(run_dir, result.entries, run_facts(result.outcomes)).read_text()
    )["headers_sent"]
    assert {n.lower() for n in listed} == {
        n.lower() for r in probe_site.received for n, _ in r.headers
    }


def test_the_reader_opens_the_file_it_is_given(tmp_path: Path) -> None:
    moved = write_logged_out(tmp_path, (_ENTRY,), run_facts(())).rename(tmp_path / "other.json")
    read = read_logged_out(moved)
    assert isinstance(read, LoggedOut) and read.entries == (_ENTRY,)
