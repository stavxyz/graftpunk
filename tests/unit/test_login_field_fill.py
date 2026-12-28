"""Tests for _fill_field: verify-and-retype so typing into a detached node is caught.

Issue #148: on a page that re-renders its login form shortly after load, the
element handle resolved by ``_select_with_retry`` can be detached from the DOM
by the time ``send_keys`` runs. nodriver dispatches the key events happily, the
characters go nowhere, and nothing raises. ``_fill_field`` reads the value back
*by selector* (not via the handle) after a settle delay, and re-selects and
retypes on mismatch.

Read-back protocol: the page-side JS returns ``JSON.stringify({found, value})``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from graftpunk.exceptions import PluginError
from graftpunk.login_run import is_timeout
from graftpunk.plugins import fill_field, login_engine, wait_for_element
from graftpunk.plugins.login_engine import _fill_field, _read_field_value
from graftpunk.plugins.login_ready import TargetProbe

pytestmark = pytest.mark.usefixtures("_fast_login_timings", "_no_target_probe")


@pytest.fixture
def _no_target_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave the page's ``evaluate`` to the read-back these tests script.

    Each fill attempt also asks the page which match to type into (#275); that
    probe has its own tests in test_login_targets.py. Answering it with "cannot
    tell" keeps the engine on the first match, as these tests assume.
    """
    monkeypatch.setattr(
        "graftpunk.plugins.login_engine._probe_target_nodriver", AsyncMock(return_value=None)
    )


N = login_engine._FIELD_FILL_ATTEMPTS


def _rb(value: str) -> str:
    """A read-back result for a present element holding ``value``."""
    return json.dumps({"found": True, "value": value})


_MISSING = json.dumps({"found": False, "value": None})


def _make_element() -> AsyncMock:
    return AsyncMock()


def _make_tab(elements: list[Any], readbacks: list[Any]) -> MagicMock:
    """Tab whose select() yields ``elements`` in order and evaluate() yields ``readbacks``.

    Each attempt reads back twice: once after clearing (must be empty) and
    once after typing (must equal the value); an empty ``value`` skips the
    second read.
    """
    tab = MagicMock()
    tab.select = AsyncMock(side_effect=elements)
    tab.evaluate = AsyncMock(side_effect=readbacks)
    return tab


class TestFillFieldHappyPath:
    @pytest.mark.asyncio
    async def test_value_verified_first_attempt_types_once(self) -> None:
        element = _make_element()
        tab = _make_tab([element], [_rb(""), _rb("alice@example.com")])

        await _fill_field(
            tab, "input[name=email]", "alice@example.com", field_name="email", step_idx=1
        )

        element.click.assert_awaited_once()
        element.clear_input.assert_awaited_once()  # every attempt starts from empty
        element.send_keys.assert_awaited_once_with("alice@example.com")
        assert tab.select.await_count == 1

    @pytest.mark.asyncio
    async def test_readback_queries_dom_by_selector_not_handle(self) -> None:
        """The check must ask the *document* what the field holds, not the stale handle."""
        element = _make_element()
        tab = _make_tab([element], [_rb(""), _rb("secret")])

        await _fill_field(tab, "#pw", "secret", field_name="password", step_idx=1)

        js = tab.evaluate.await_args.args[0]
        assert "querySelector" in js
        assert '"#pw"' in js
        assert "JSON.stringify" in js
        assert tab.evaluate.await_args.kwargs.get("return_by_value") is True

    @pytest.mark.asyncio
    async def test_settle_delay_precedes_verification_readback(self) -> None:
        """Input.dispatchKeyEvent is acked before the DOM updates; read too early and
        even a successful fill looks empty (issue #148 gotcha)."""
        element = _make_element()
        order: list[str] = []
        tab = MagicMock()
        tab.select = AsyncMock(return_value=element)
        reads = iter([_rb(""), _rb("v")])
        tab.evaluate = AsyncMock(side_effect=lambda *a, **k: order.append("read") or next(reads))
        element.send_keys = AsyncMock(side_effect=lambda v: order.append("type"))

        async def fake_sleep(delay: float) -> None:
            order.append(f"sleep:{delay}")

        with patch("graftpunk.plugins.login_engine.asyncio.sleep", side_effect=fake_sleep):
            await _fill_field(tab, "#f", "v", field_name="f", step_idx=1)

        assert order == ["read", "type", f"sleep:{login_engine._FIELD_SETTLE_DELAY}", "read"]

    @pytest.mark.asyncio
    async def test_empty_value_skips_verification(self) -> None:
        element = _make_element()
        tab = _make_tab([element], [_rb("")])

        await _fill_field(tab, "#f", "", field_name="f", step_idx=1)

        element.send_keys.assert_awaited_once_with("")
        assert tab.evaluate.await_count == 1  # only the post-clear check

    @pytest.mark.asyncio
    async def test_prefilled_field_is_cleared_before_typing(self) -> None:
        """A browser-remembered value must not be appended to."""
        element = _make_element()
        tab = _make_tab([element], [_rb(""), _rb("alice")])

        await _fill_field(tab, "#e", "alice", field_name="email", step_idx=1)

        assert element.clear_input.await_count == 1
        assert element.send_keys.await_count == 1


class TestFillFieldStaleNodeRecovery:
    @pytest.mark.asyncio
    async def test_stale_handle_is_reselected_and_retyped(self) -> None:
        """First handle was detached (readback empty); second select gets the live node."""
        stale, live = _make_element(), _make_element()
        tab = _make_tab([stale, live], [_rb(""), _rb(""), _rb(""), _rb("alice")])

        await _fill_field(tab, "input[name=email]", "alice", field_name="email", step_idx=1)

        assert tab.select.await_count == 2
        stale.send_keys.assert_awaited_once_with("alice")
        live.send_keys.assert_awaited_once_with("alice")
        live.clear_input.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_partial_value_triggers_retry(self) -> None:
        first, second = _make_element(), _make_element()
        tab = _make_tab([first, second], [_rb(""), _rb("ali"), _rb(""), _rb("alice")])

        await _fill_field(tab, "#e", "alice", field_name="email", step_idx=1)

        second.clear_input.assert_awaited_once()
        second.send_keys.assert_awaited_once_with("alice")

    @pytest.mark.asyncio
    async def test_late_keystrokes_after_clear_are_cleared_again(self) -> None:
        """A previous attempt's characters can flush after the clear; never type on
        top of them (doubled text submits as something that looks deliberate)."""
        element = _make_element()
        tab = _make_tab([element], [_rb("stray"), _rb("alice")])

        await _fill_field(tab, "#e", "alice", field_name="email", step_idx=1)

        assert element.clear_input.await_count == 2
        element.send_keys.assert_awaited_once_with("alice")

    @pytest.mark.asyncio
    async def test_gives_up_with_clear_error_when_value_never_lands(self) -> None:
        elements = [_make_element() for _ in range(N)]
        tab = _make_tab(elements, [_rb("")] * (2 * N))

        with pytest.raises(PluginError) as excinfo:
            await _fill_field(tab, "input[name=email]", "alice", field_name="email", step_idx=2)

        msg = str(excinfo.value)
        assert "Step 2" in msg
        assert "email" in msg
        assert "input[name=email]" in msg
        assert "did not accept input" in msg
        assert "alice" not in msg  # never leak the credential
        assert tab.select.await_count == N

    @pytest.mark.asyncio
    async def test_selector_vanishing_after_select_is_a_failure_not_unverifiable(self) -> None:
        """The form was re-rendered into a shape the selector cannot address: the
        silent empty submit from #148. Must not be accepted."""
        elements = [_make_element() for _ in range(N)]
        tab = _make_tab(elements, [_MISSING] * (2 * N))

        with pytest.raises(PluginError, match="did not accept input"):
            await _fill_field(tab, "#e", "alice", field_name="email", step_idx=1)

    @pytest.mark.asyncio
    async def test_non_empty_but_different_value_proceeds_with_warning(self) -> None:
        """Sites that lowercase, trim or mask input hold a value that differs from
        what was typed; that is not the detached-node bug and must not fail login."""
        elements = [_make_element() for _ in range(N)]
        tab = _make_tab(elements, [_rb(""), _rb("alice")] * N)

        with patch("graftpunk.plugins.login_engine.LOG") as mock_log:
            await _fill_field(tab, "#e", "Alice", field_name="email", step_idx=1)

        events = [c.args[0] for c in mock_log.warning.call_args_list]
        assert events[-1] == "login_field_value_normalized"
        assert tab.select.await_count == N

    @pytest.mark.asyncio
    async def test_interaction_exception_is_retried(self) -> None:
        """click/clear on a detached handle can raise; that is an attempt, not the end."""
        stale, live = _make_element(), _make_element()
        stale.click = AsyncMock(side_effect=RuntimeError("Could not find node with given id"))
        tab = _make_tab([stale, live], [_rb(""), _rb("alice")])

        await _fill_field(tab, "#e", "alice", field_name="email", step_idx=1)

        live.send_keys.assert_awaited_once_with("alice")
        assert tab.select.await_count == 2

    @pytest.mark.asyncio
    async def test_interaction_exception_on_final_attempt_propagates(self) -> None:
        elements = [_make_element() for _ in range(N)]
        for el in elements:
            el.click = AsyncMock(side_effect=RuntimeError("node gone"))
        tab = _make_tab(elements, [])

        with pytest.raises(RuntimeError, match="node gone"):
            await _fill_field(tab, "#e", "alice", field_name="email", step_idx=1)

        assert tab.select.await_count == N

    @pytest.mark.asyncio
    async def test_element_missing_on_first_select_raises_not_found(self) -> None:
        tab = _make_tab([], [])
        tab.select = AsyncMock(return_value=None)

        with pytest.raises(PluginError, match="not found"):
            await _fill_field(tab, "#gone", "x", field_name="user", step_idx=1)

    @pytest.mark.asyncio
    async def test_logs_never_contain_the_value(self) -> None:
        stale, live = _make_element(), _make_element()
        tab = _make_tab([stale, live], [_rb(""), _rb(""), _rb(""), _rb("hunter2")])

        with patch("graftpunk.plugins.login_engine.LOG") as mock_log:
            await _fill_field(tab, "#pw", "hunter2", field_name="password", step_idx=1)

        for call in mock_log.method_calls:
            assert "hunter2" not in repr(call)


class TestReadFieldValue:
    @pytest.mark.asyncio
    async def test_present_element_returns_value(self) -> None:
        tab = MagicMock()
        tab.evaluate = AsyncMock(return_value=_rb("alice"))
        assert await _read_field_value(tab, "#e") == "alice"

    @pytest.mark.asyncio
    async def test_empty_value_is_empty_string_not_none(self) -> None:
        tab = MagicMock()
        tab.evaluate = AsyncMock(return_value=_rb(""))
        assert await _read_field_value(tab, "#e") == ""

    @pytest.mark.asyncio
    async def test_missing_element_is_empty_string(self) -> None:
        tab = MagicMock()
        tab.evaluate = AsyncMock(return_value=_MISSING)
        assert await _read_field_value(tab, "#e") == ""

    @pytest.mark.asyncio
    async def test_evaluate_raising_is_none(self) -> None:
        tab = MagicMock()
        tab.evaluate = AsyncMock(side_effect=RuntimeError("evaluate unavailable"))
        assert await _read_field_value(tab, "#e") is None

    @pytest.mark.asyncio
    async def test_exception_details_object_is_none_and_logged(self) -> None:
        """nodriver returns an ExceptionDetails object (not a str) when the JS throws."""
        details = MagicMock()
        details.text = "Uncaught"
        tab = MagicMock()
        tab.evaluate = AsyncMock(return_value=details)

        with patch("graftpunk.plugins.login_engine.LOG") as mock_log:
            assert await _read_field_value(tab, "#e") is None

        assert mock_log.debug.call_args.args[0] == "login_field_readback_unparseable"
        assert mock_log.debug.call_args.kwargs["detail"] == "Uncaught"

    @pytest.mark.asyncio
    async def test_unparseable_string_is_none(self) -> None:
        tab = MagicMock()
        tab.evaluate = AsyncMock(return_value="not json")
        assert await _read_field_value(tab, "#e") is None


class TestFillFieldUnverifiable:
    @pytest.mark.asyncio
    async def test_readback_error_is_best_effort_no_retry(self) -> None:
        """If the value cannot be read back (evaluate raises), keep the single fill."""
        element = _make_element()
        tab = _make_tab([element], [RuntimeError("no"), RuntimeError("no")])

        await _fill_field(tab, "#f", "v", field_name="f", step_idx=1)

        assert tab.select.await_count == 1
        element.send_keys.assert_awaited_once_with("v")


class TestPublicFillField:
    """``graftpunk.plugins.fill_field``: the same fill, for a hand-written login()."""

    @pytest.mark.asyncio
    async def test_retypes_when_the_page_replaced_the_field(self) -> None:
        stale, live = _make_element(), _make_element()
        tab = _make_tab([stale, live], [_rb(""), _rb(""), _rb(""), _rb("alice")])

        await fill_field(tab, "#user", "alice")

        live.send_keys.assert_awaited_once_with("alice")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("name", "called"), [("", "#pw"), ("password", "password")])
    async def test_a_field_that_stays_empty_raises_without_a_step(
        self, name: str, called: str
    ) -> None:
        tab = _make_tab([_make_element() for _ in range(N)], [_rb("")] * (2 * N))

        with pytest.raises(PluginError, match="did not accept input") as excinfo:
            await fill_field(tab, "#pw", "hunter2", name=name)

        said = str(excinfo.value)
        assert said.startswith(f"Field '{called}'")
        assert "step" not in said.lower()
        assert "hunter2" not in said
        assert "could not be filled" not in said

    @pytest.mark.asyncio
    async def test_a_missing_field_is_named(self) -> None:
        tab = _make_tab([], [])
        tab.select = AsyncMock(return_value=None)

        missing = r"^Field 'user' not found using selector '#gone'"
        with pytest.raises(PluginError, match=missing) as excinfo:
            await fill_field(tab, "#gone", "x", name="user")
        assert is_timeout(excinfo.value)

    @pytest.mark.asyncio
    async def test_a_browser_error_reaches_the_plugin_as_one_type(self) -> None:
        elements = [_make_element() for _ in range(N)]
        for el in elements:
            el.click = AsyncMock(side_effect=RuntimeError("node gone"))

        with pytest.raises(PluginError, match="could not be filled: node gone") as excinfo:
            await fill_field(_make_tab(elements, []), "#user", "alice")

        assert isinstance(excinfo.value.__cause__, RuntimeError)

    @pytest.mark.asyncio
    async def test_no_log_gives_the_length_of_a_value(self) -> None:
        """Retried, then accepted as something else: every warning the fill can log."""
        tab = _make_tab([_make_element() for _ in range(N)], [_rb("left"), _rb("HUNTER")] * N)

        with patch("graftpunk.plugins.login_engine.LOG") as log:
            await fill_field(tab, "#pw", "hunter", name="password")

        calls = [*log.debug.call_args_list, *log.info.call_args_list, *log.warning.call_args_list]
        assert [c.args[0] for c in calls].count("login_field_value_mismatch") == N
        logged = [v for c in calls for v in c.kwargs.values()]
        assert not {6, 4, "6", "4", "hunter", "HUNTER", "left"} & set(logged)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("left", "held"), [("", "nothing"), ("bob", "something else")])
    async def test_the_warning_says_what_the_field_held(self, left: str, held: str) -> None:
        tab = _make_tab([_make_element(), _make_element()], [_rb(""), _rb(left)] + [_rb("al")] * 2)

        with patch("graftpunk.plugins.login_engine.LOG") as log:
            await fill_field(tab, "#user", "al")

        (warning,) = log.warning.call_args_list
        assert warning.args[0] == "login_field_value_mismatch"
        assert warning.kwargs["held"] == held

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "probe",
        [
            TargetProbe(count=1, visible=(True,), disabled=(True,)),
            TargetProbe(count=2, visible=(False, False), disabled=(False, False)),
        ],
        ids=["disabled", "all-hidden"],
    )
    async def test_a_field_nobody_could_use_gets_advice_without_a_step(
        self, probe: TargetProbe, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(login_engine, "_probe_target_nodriver", AsyncMock(return_value=probe))
        monkeypatch.setattr(login_engine, "_ELEMENT_WAIT_TIMEOUT", 0.01)

        with pytest.raises(PluginError, match="wait_for_element") as excinfo:
            await fill_field(_make_tab([_make_element()], []), "#user", "alice")

        assert "step" not in str(excinfo.value)


class TestPublicWaitForElement:
    """``graftpunk.plugins.wait_for_element``, over a tab whose looks are scripted."""

    @pytest.mark.asyncio
    async def test_a_navigation_does_not_end_the_wait(self) -> None:
        """Even with a timeout shorter than the pause between looks."""
        from nodriver.core.connection import ProtocolException

        found = _make_element()
        tab = MagicMock()
        tab.query_selector = AsyncMock(side_effect=[ProtocolException("no node"), None, found])

        with patch.object(login_engine, "_PUBLIC_WAIT_INTERVAL", 0.01):
            assert await wait_for_element(tab, "#account", timeout=5) is found

    @pytest.mark.asyncio
    async def test_it_looks_once_more_when_the_time_is_up(self) -> None:
        found = _make_element()
        tab = MagicMock()
        tab.query_selector = AsyncMock(side_effect=[None, found])

        # Under the interval between looks (0.5 s), with room for a slow first look.
        assert await wait_for_element(tab, "#account", timeout=0.4) is found

    @pytest.mark.asyncio
    async def test_an_element_that_never_appears_raises(self) -> None:
        tab = MagicMock()
        tab.query_selector = AsyncMock(return_value=None)

        with pytest.raises(PluginError) as excinfo:
            await wait_for_element(tab, "#account", timeout=0.05)

        assert str(excinfo.value) == "Nothing matched '#account' within 0.05s."

    @pytest.mark.asyncio
    async def test_a_browser_that_never_answers_does_not_hold_the_wait(self) -> None:
        async def silent(_selector: str) -> None:
            await asyncio.Event().wait()

        tab = MagicMock()
        tab.query_selector = silent

        with pytest.raises(PluginError, match="had not answered"):
            # The outer limit only ends a wait that ignores its own timeout.
            await asyncio.wait_for(wait_for_element(tab, "#account", timeout=0.05), 10)

    @pytest.mark.asyncio
    async def test_the_last_browser_error_is_in_the_message(self) -> None:
        tab = MagicMock()
        tab.query_selector = AsyncMock(side_effect=ConnectionError("Connection closed"))

        with pytest.raises(PluginError, match="last look failed: Connection closed") as excinfo:
            await wait_for_element(tab, "#account", timeout=0.05)

        assert isinstance(excinfo.value.__cause__, ConnectionError)

    @pytest.mark.asyncio
    async def test_a_timeout_of_nothing_is_refused(self) -> None:
        with pytest.raises(ValueError, match="more than 0"):
            await wait_for_element(MagicMock(), "#account", timeout=0)

    def test_the_default_timeout_is_the_documented_one(self) -> None:
        assert inspect.signature(wait_for_element).parameters["timeout"].default == 30
