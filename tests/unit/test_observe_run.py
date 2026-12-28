"""Tests for graftpunk.observe.run: run ids, HAR redaction, guarded run saves."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console

from graftpunk.logging import log_secrets
from graftpunk.observe.run import (
    REDACTED,
    Redaction,
    make_run_id,
    redact_har_entries,
    save_observe_run,
    write_capture_data,
)
from graftpunk.observe.storage import _SAFE_NAME_RE, ObserveStorage


def _entry(**overrides: object) -> dict:
    e: dict = {
        "request": {
            "url": "https://example.com/login?next=%2F",
            "headers": [{"name": "Authorization", "value": "Basic dXNlcjpodW50ZXIy"}],
            "postData": {
                "mimeType": "application/x-www-form-urlencoded",
                "text": "u=alice&p=hunter2",
            },
        },
        "response": {"headers": [], "content": {"text": '{"echo":"hunter2"}'}},
    }
    e.update(overrides)
    return e


class TestMakeRunId:
    def test_shape(self) -> None:
        rid = make_run_id()
        assert _SAFE_NAME_RE.match(rid)
        assert rid.count("-") == 2


class TestRedactHarEntries:
    def test_raw_value_in_post_body_and_response(self) -> None:
        out = redact_har_entries([_entry()], ["hunter2"])
        assert out[0]["request"]["postData"]["text"] == f"u=alice&p={REDACTED}"
        assert out[0]["response"]["content"]["text"] == f'{{"echo":"{REDACTED}"}}'

    def test_url_encoded_and_json_escaped_forms(self) -> None:
        secret = "p@ss w/ëird"  # noqa: S105 — test fixture, not a credential
        e = _entry()
        e["request"]["postData"]["text"] = "p=p%40ss+w%2F%C3%ABird&q=p%40ss%20w%2F%C3%ABird"
        e["response"]["content"]["text"] = json.dumps({"pw": secret})
        out = redact_har_entries([e], [secret])
        assert secret not in json.dumps(out)
        assert "p%40ss" not in json.dumps(out)
        assert out[0]["request"]["postData"]["text"] == f"p={REDACTED}&q={REDACTED}"

    def test_base64_form(self) -> None:
        b64 = base64.b64encode(b"hunter2").decode()
        e = _entry()
        e["request"]["headers"] = [{"name": "X-Token", "value": b64}]
        out = redact_har_entries([e], ["hunter2"])
        assert out[0]["request"]["headers"][0]["value"] == REDACTED

    def test_short_or_empty_secrets_are_skipped(self) -> None:
        e = _entry()
        out = redact_har_entries([e], ["", "ab"])
        assert out == [e]

    def test_does_not_mutate_input(self) -> None:
        e = _entry()
        before = json.dumps(e)
        redact_har_entries([e], ["hunter2"])
        assert json.dumps(e) == before

    def test_no_secrets_returns_entries_unchanged(self) -> None:
        e = [_entry()]
        assert redact_har_entries(e, []) is e


def _backend(har: list | None = None) -> MagicMock:
    b = MagicMock()
    b.take_screenshot = AsyncMock(return_value=b"\x89PNG")
    b.get_page_source = AsyncMock(return_value="<html/>")
    b.stop_capture_async = AsyncMock()
    b.get_har_entries = MagicMock(return_value=har if har is not None else [_entry()])
    b.get_console_logs = MagicMock(return_value=[{"level": "log"}])
    return b


class _Unscrubbable(dict):
    """Raises when it is looked into, as nesting deeper than Python can follow does."""

    def items(self) -> Any:
        raise RecursionError("too deep")


class TestSaveObserveRun:
    @pytest.mark.asyncio
    async def test_writes_everything_and_redacts_har(self, tmp_path: Path) -> None:
        storage = ObserveStorage(tmp_path, "sess", "run1")
        backend = _backend()

        await save_observe_run(storage, backend, "login", redact=["hunter2"])

        backend.stop_capture_async.assert_awaited_once()
        assert (storage.run_dir / "page-source.html").read_text() == "<html/>"
        assert list((storage.run_dir / "screenshots").glob("*login*.png"))
        har = json.loads((storage.run_dir / "network.har").read_text())
        assert "hunter2" not in json.dumps(har)
        assert REDACTED in json.dumps(har)

    @pytest.mark.parametrize("written_by", ["save_observe_run", "write_capture_data"])
    @pytest.mark.asyncio
    async def test_console_logs_are_scrubbed_as_the_har_is(
        self, written_by: str, tmp_path: Path
    ) -> None:
        storage = ObserveStorage(tmp_path, "sess", "run1")
        backend = _backend()
        logged = {"level": "log", "args": ["sent hunter2", {"pin": "hunter2"}], "timestamp": 1.5}
        backend.get_console_logs.return_value = [logged]

        if written_by == "save_observe_run":
            await save_observe_run(storage, backend, "login", redact=["hunter2"])
        else:
            write_capture_data(storage, backend, ["hunter2"])

        assert json.loads((storage.run_dir / "console.jsonl").read_text()) == {
            "level": "log",
            "args": [f"sent {REDACTED}", {"pin": REDACTED}],
            "timestamp": 1.5,
        }

    @pytest.mark.parametrize("unscrubbable", ["network.har", "console.jsonl"])
    @pytest.mark.asyncio
    async def test_a_scrub_that_raises_loses_only_its_own_file(
        self, unscrubbable: str, tmp_path: Path
    ) -> None:
        storage = ObserveStorage(tmp_path, "sess", "run1")
        entry, logged = _entry(), {"level": "log", "args": ["sent hunter2"]}
        (storage.run_dir / "bodies").mkdir()
        body = storage.run_dir / "bodies" / "sent.txt"
        body.write_text("p=hunter2")
        entry["request"]["_postDataFile"] = "bodies/sent.txt"
        (entry if unscrubbable == "network.har" else logged)["odd"] = _Unscrubbable()
        backend = _backend([entry])
        backend.get_console_logs.return_value = [logged]

        with pytest.raises(ValueError, match="the login's own"):
            try:
                raise ValueError("the login's own")
            finally:
                await save_observe_run(storage, backend, "login", redact=["hunter2"])

        files = {"network.har", "console.jsonl", "page-source.html"}
        written = {name for name in files if (storage.run_dir / name).exists()}
        assert written == files - {unscrubbable}
        assert body.read_text() == f"p={REDACTED}"

    def test_a_har_scrub_that_raises_still_scrubs_the_request_bodies(self, tmp_path: Path) -> None:
        storage = ObserveStorage(tmp_path, "sess", "run1")
        (storage.run_dir / "bodies").mkdir()
        body = storage.run_dir / "bodies" / "sent.txt"
        body.write_text("p=hunter2")
        entry = _entry()
        entry["request"]["_postDataFile"] = "bodies/sent.txt"
        entry["odd"] = _Unscrubbable()

        write_capture_data(storage, _backend([entry]), ["hunter2"])

        assert not (storage.run_dir / "network.har").exists()
        assert body.read_text() == f"p={REDACTED}"

    @pytest.mark.asyncio
    async def test_the_page_source_is_scrubbed_as_the_har_is(self, tmp_path: Path) -> None:
        storage = ObserveStorage(tmp_path, "sess", "run1")
        backend = _backend()
        backend.get_page_source.return_value = "<input name=pin value='hunter2'><p>bob, bobsled</p>"
        redact = Redaction(secrets=("hunter2",), identifiers=("bob",))

        await save_observe_run(storage, backend, "login", redact=redact)

        assert (storage.run_dir / "page-source.html").read_text() == (
            f"<input name=pin value='{REDACTED}'><p>{REDACTED}, bobsled</p>"
        )

    @pytest.mark.asyncio
    async def test_one_failed_write_does_not_stop_the_others_or_raise(self, tmp_path: Path) -> None:
        storage = ObserveStorage(tmp_path, "sess", "run2")
        backend = _backend()
        console = MagicMock()

        with (
            patch.object(storage, "write_har", side_effect=OSError("disk full")),
            patch("graftpunk.observe.run.LOG") as mock_log,
        ):
            await save_observe_run(storage, backend, "go", console=console)

        # HAR failed, logged; console logs and page source still landed.
        assert any(
            c.args[0] == "observe_run_write_failed" and c.kwargs["step"] == "HAR"
            for c in mock_log.error.call_args_list
        )
        assert (storage.run_dir / "console.jsonl").exists()
        assert (storage.run_dir / "page-source.html").exists()
        printed = " ".join(str(c.args[0]) for c in console.print.call_args_list)
        assert "HAR failed" in printed
        assert "Observe run:" in printed

    @pytest.mark.parametrize(
        ("error", "shown"),
        [
            ("could not write red", f"HAR failed: could not write {REDACTED}"),
            ("no [/tmp/x] and no [bold]", "HAR failed: no [/tmp/x] and no [bold]"),
        ],
        ids=["a secret that is also a style", "text that looks like markup"],
    )
    @pytest.mark.asyncio
    async def test_a_failed_write_is_shown_as_text(
        self, error: str, shown: str, tmp_path: Path
    ) -> None:
        storage = ObserveStorage(tmp_path, "sess", "run2b")
        out = io.StringIO()

        with (
            log_secrets(["red"]),
            patch.object(storage, "write_har", side_effect=OSError(error)),
            patch("graftpunk.observe.run.LOG"),
        ):
            await save_observe_run(
                storage, _backend(), "go", console=Console(file=out, width=200, color_system=None)
            )

        assert shown in out.getvalue().splitlines()

    @pytest.mark.asyncio
    async def test_stop_capture_failure_still_writes_har(self, tmp_path: Path) -> None:
        storage = ObserveStorage(tmp_path, "sess", "run3")
        backend = _backend()
        backend.stop_capture_async = AsyncMock(side_effect=ConnectionError("browser gone"))

        await save_observe_run(storage, backend, "go")

        assert (storage.run_dir / "network.har").exists()

    @pytest.mark.asyncio
    async def test_the_saved_line_counts_the_dialogs_answered(self, tmp_path: Path) -> None:
        """#320: a headless nodriver recording says how many dialogs it answered."""
        from structlog.testing import capture_logs

        storage = ObserveStorage(tmp_path, "sess", "run5")
        backend = _backend()
        backend.dialogs_answered = 3

        with capture_logs() as logs:
            await save_observe_run(storage, backend, "go")

        (saved,) = [e for e in logs if e["event"] == "observe_run_saved"]
        assert saved["dialogs_answered"] == 3

    @pytest.mark.asyncio
    async def test_console_none_is_silent(self, tmp_path: Path) -> None:
        storage = ObserveStorage(tmp_path, "sess", "run4")
        await save_observe_run(storage, _backend(), "go")  # no console -> no error
