"""Tests for browser-based token extraction."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

from graftpunk.tokens import (
    Token,
    TokenConfig,
    _poll_for_tokens,
    prepare_session,
)


class _AwaitableMock(MagicMock):
    """MagicMock subclass that simulates nodriver Tab (awaitable + async sleep)."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.sleep = AsyncMock()  # nodriver tab.sleep() is async

    def __await__(self):  # type: ignore[override]
        return iter([])


class TestExtractTokensBrowser:
    """Tests for _extract_tokens_browser async function."""

    @pytest.mark.asyncio
    async def test_extracts_single_token_from_page(self) -> None:
        from graftpunk.tokens import _extract_tokens_browser

        session = requests.Session()
        session.cookies.set("sid", "abc", domain="example.com")
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/dashboard",
            extraction="browser",
        )

        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(return_value='<html>var csrf = "tok123";</html>')

        mock_browser = AsyncMock()
        mock_browser._process = None  # no subprocess for the stop to reap
        mock_browser.get = AsyncMock(return_value=mock_tab)
        mock_browser.stop = MagicMock()
        mock_browser.main_tab = mock_tab

        with (
            patch("graftpunk.tokens.nodriver_start", return_value=mock_browser),
            patch(
                "graftpunk.session.inject_cookies_to_nodriver",
                new_callable=AsyncMock,
                return_value=(1, 0),
            ),
            patch("graftpunk.tokens._deregister_nodriver_browser"),
        ):
            results = await _extract_tokens_browser(session, [token], "https://example.com")

        assert results == {"X-CSRF": "tok123"}

    @pytest.mark.asyncio
    async def test_groups_tokens_by_url(self) -> None:
        """Two tokens from same page_url should share one navigation."""
        from graftpunk.tokens import _extract_tokens_browser

        session = requests.Session()
        token1 = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/app",
            extraction="browser",
        )
        token2 = Token(
            name="X-Nonce",
            source="page",
            pattern=r'nonce = "([^"]+)"',
            page_url="/app",
            extraction="browser",
        )

        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(return_value='csrf = "aaa"; nonce = "bbb";')
        mock_browser = AsyncMock()
        mock_browser._process = None  # no subprocess for the stop to reap
        mock_browser.get = AsyncMock(return_value=mock_tab)
        mock_browser.stop = MagicMock()
        mock_browser.main_tab = mock_tab

        with (
            patch("graftpunk.tokens.nodriver_start", return_value=mock_browser),
            patch(
                "graftpunk.session.inject_cookies_to_nodriver",
                new_callable=AsyncMock,
                return_value=(1, 0),
            ),
            patch("graftpunk.tokens._deregister_nodriver_browser"),
        ):
            results = await _extract_tokens_browser(
                session, [token1, token2], "https://example.com"
            )

        assert results == {"X-CSRF": "aaa", "X-Nonce": "bbb"}
        mock_browser.get.assert_called_once()

    @pytest.mark.asyncio
    async def test_partial_failure_url_a_succeeds_url_b_fails(self) -> None:
        from graftpunk.tokens import _extract_tokens_browser

        session = requests.Session()
        token_a = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/good",
            extraction="browser",
        )
        token_b = Token(
            name="X-Nonce",
            source="page",
            pattern=r'nonce = "([^"]+)"',
            page_url="/bad",
            extraction="browser",
        )

        mock_tab_good = _AwaitableMock()
        mock_tab_good.get_content = AsyncMock(return_value='csrf = "val1";')

        mock_browser = AsyncMock()
        mock_browser._process = None  # no subprocess for the stop to reap
        mock_browser.get = AsyncMock(side_effect=[mock_tab_good, RuntimeError("Navigation failed")])
        mock_browser.stop = MagicMock()
        mock_browser.main_tab = _AwaitableMock()

        with (
            patch("graftpunk.tokens.nodriver_start", return_value=mock_browser),
            patch(
                "graftpunk.session.inject_cookies_to_nodriver",
                new_callable=AsyncMock,
                return_value=(1, 0),
            ),
            patch("graftpunk.tokens._deregister_nodriver_browser"),
        ):
            results = await _extract_tokens_browser(
                session, [token_a, token_b], "https://example.com"
            )

        assert results == {"X-CSRF": "val1"}
        assert "X-Nonce" not in results

    @pytest.mark.asyncio
    async def test_timeout_skips_url_and_continues(self) -> None:
        """Per-URL timeout skips the timed-out URL, extracts remaining."""
        import asyncio

        from graftpunk.tokens import _extract_tokens_browser

        session = requests.Session()
        token_slow = Token(
            name="X-Slow",
            source="page",
            pattern=r'slow = "([^"]+)"',
            page_url="/slow",
            extraction="browser",
        )
        token_fast = Token(
            name="X-Fast",
            source="page",
            pattern=r'fast = "([^"]+)"',
            page_url="/fast",
            extraction="browser",
        )

        mock_tab_fast = _AwaitableMock()
        mock_tab_fast.get_content = AsyncMock(return_value='fast = "val1";')

        async def _side_effect(url):
            if "/slow" in url:
                await asyncio.sleep(999)
            return mock_tab_fast

        mock_browser = AsyncMock()
        mock_browser._process = None  # no subprocess for the stop to reap
        mock_browser.get = _side_effect
        mock_browser.stop = MagicMock()
        mock_browser.main_tab = _AwaitableMock()

        with (
            patch("graftpunk.tokens.nodriver_start", return_value=mock_browser),
            patch(
                "graftpunk.session.inject_cookies_to_nodriver",
                new_callable=AsyncMock,
                return_value=(0, 0),
            ),
            patch("graftpunk.tokens._deregister_nodriver_browser"),
            patch("graftpunk.tokens._TOKEN_NAV_TIMEOUT", 0.05),
        ):
            results = await _extract_tokens_browser(
                session, [token_slow, token_fast], "https://example.com"
            )

        assert "X-Slow" not in results
        assert results == {"X-Fast": "val1"}

    @pytest.mark.asyncio
    async def test_pattern_not_found_excluded_from_results(self) -> None:
        from graftpunk.tokens import _extract_tokens_browser

        session = requests.Session()
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/page",
            extraction="browser",
        )

        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(return_value="<html>no token here</html>")
        mock_browser = AsyncMock()
        mock_browser._process = None  # no subprocess for the stop to reap
        mock_browser.get = AsyncMock(return_value=mock_tab)
        mock_browser.stop = MagicMock()
        mock_browser.main_tab = mock_tab

        with (
            patch("graftpunk.tokens.nodriver_start", return_value=mock_browser),
            patch(
                "graftpunk.session.inject_cookies_to_nodriver",
                new_callable=AsyncMock,
                return_value=(1, 0),
            ),
            patch("graftpunk.tokens._deregister_nodriver_browser"),
        ):
            results = await _extract_tokens_browser(session, [token], "https://example.com")

        assert results == {}

    @pytest.mark.asyncio
    async def test_injects_session_cookies(self) -> None:
        from graftpunk.tokens import _extract_tokens_browser

        session = requests.Session()
        session.cookies.set("sid", "abc", domain="example.com")
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/",
            extraction="browser",
        )

        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(return_value='csrf = "v1";')
        mock_browser = AsyncMock()
        mock_browser._process = None  # no subprocess for the stop to reap
        mock_browser.get = AsyncMock(return_value=mock_tab)
        mock_browser.stop = MagicMock()
        mock_browser.main_tab = mock_tab

        mock_inject = AsyncMock(return_value=(1, 0))

        with (
            patch("graftpunk.tokens.nodriver_start", return_value=mock_browser),
            patch("graftpunk.session.inject_cookies_to_nodriver", mock_inject),
            patch("graftpunk.tokens._deregister_nodriver_browser"),
        ):
            await _extract_tokens_browser(session, [token], "https://example.com")

        mock_inject.assert_called_once_with(mock_tab, session.cookies)

    @pytest.mark.asyncio
    async def test_browser_always_stopped_on_error(self) -> None:
        """Browser must be stopped even if cookie injection fails."""
        from graftpunk.tokens import _extract_tokens_browser

        session = requests.Session()
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/",
            extraction="browser",
        )

        mock_browser = AsyncMock()
        mock_browser._process = None  # no subprocess for the stop to reap
        mock_browser.stop = MagicMock()
        mock_browser.main_tab = _AwaitableMock()

        with (
            patch("graftpunk.tokens.nodriver_start", return_value=mock_browser),
            patch(
                "graftpunk.session.inject_cookies_to_nodriver",
                new_callable=AsyncMock,
                side_effect=RuntimeError("CDP fail"),
            ),
            patch("graftpunk.tokens._deregister_nodriver_browser"),
            pytest.raises(RuntimeError, match="CDP fail"),
        ):
            await _extract_tokens_browser(session, [token], "https://example.com")

        mock_browser.stop.assert_called_once()


class TestPrepareSessionBrowserFallback:
    """Tests for prepare_session with browser extraction fallback."""

    def test_auto_token_falls_back_to_browser(self) -> None:
        """extraction='auto' token that fails HTTP gets extracted via browser."""
        session = requests.Session()
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/app",
            extraction="auto",
        )
        config = TokenConfig(tokens=(token,))

        with (
            patch.object(session, "get", side_effect=requests.exceptions.ReadTimeout("timeout")),
            patch(
                "graftpunk.tokens._run_browser_extraction",
                return_value={"X-CSRF": "browser_val"},
            ) as mock_browser,
        ):
            prepare_session(session, config, "https://example.com")

        csrf_tokens = getattr(session, "_gp_csrf_tokens", {})
        assert csrf_tokens["X-CSRF"] == "browser_val"
        mock_browser.assert_called_once()

    def test_browser_token_skips_http(self) -> None:
        """extraction='browser' token goes directly to browser batch."""
        session = requests.Session()
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/app",
            extraction="browser",
        )
        config = TokenConfig(tokens=(token,))

        with patch(
            "graftpunk.tokens._run_browser_extraction",
            return_value={"X-CSRF": "browser_val"},
        ) as mock_browser:
            prepare_session(session, config, "https://example.com")

        csrf_tokens = getattr(session, "_gp_csrf_tokens", {})
        assert csrf_tokens["X-CSRF"] == "browser_val"
        mock_browser.assert_called_once()

    def test_mixed_tokens_cookie_and_browser(self) -> None:
        """Cookie token resolves immediately; browser token batched."""
        session = requests.Session()
        session.cookies.set("sid", "cookie_val")
        cookie_token = Token(name="X-Session", source="cookie", cookie_name="sid")
        browser_token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/app",
            extraction="browser",
        )
        config = TokenConfig(tokens=(cookie_token, browser_token))

        with patch(
            "graftpunk.tokens._run_browser_extraction",
            return_value={"X-CSRF": "browser_val"},
        ):
            prepare_session(session, config, "https://example.com")

        csrf_tokens = getattr(session, "_gp_csrf_tokens", {})
        assert csrf_tokens["X-Session"] == "cookie_val"
        assert csrf_tokens["X-CSRF"] == "browser_val"

    def test_browser_extraction_missing_token_raises(self) -> None:
        """If browser extraction returns empty dict, raise ValueError."""
        session = requests.Session()
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/app",
            extraction="browser",
        )
        config = TokenConfig(tokens=(token,))

        with (
            patch("graftpunk.tokens._run_browser_extraction", return_value={}),
            pytest.raises(ValueError, match="Browser extraction failed for token 'X-CSRF'"),
        ):
            prepare_session(session, config, "https://example.com")

    def test_no_browser_tokens_skips_browser(self) -> None:
        """All-cookie config never calls browser extraction."""
        session = requests.Session()
        session.cookies.set("csrf", "val")
        token = Token(name="X-CSRF", source="cookie", cookie_name="csrf")
        config = TokenConfig(tokens=(token,))

        with patch("graftpunk.tokens._run_browser_extraction") as mock_browser:
            prepare_session(session, config, "https://example.com")

        mock_browser.assert_not_called()
        csrf_tokens = getattr(session, "_gp_csrf_tokens", {})
        assert csrf_tokens["X-CSRF"] == "val"

    def test_browser_tokens_are_cached(self) -> None:
        """Browser-extracted tokens are cached in the session."""
        session = requests.Session()
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/app",
            extraction="browser",
            cache_duration=300,
        )
        config = TokenConfig(tokens=(token,))

        with patch(
            "graftpunk.tokens._run_browser_extraction",
            return_value={"X-CSRF": "browser_val"},
        ):
            prepare_session(session, config, "https://example.com")

        # Second call should use cache, not browser
        with patch("graftpunk.tokens._run_browser_extraction") as mock_browser:
            prepare_session(session, config, "https://example.com")
            mock_browser.assert_not_called()

        csrf_tokens = getattr(session, "_gp_csrf_tokens", {})
        assert csrf_tokens["X-CSRF"] == "browser_val"


class TestExtractTokensFromTab:
    """Tests for extract_tokens_from_tab async function."""

    @pytest.mark.asyncio
    async def test_extracts_token_from_existing_tab(self) -> None:
        """Extracts tokens using an already-open browser tab."""
        from graftpunk.tokens import Token, extract_tokens_from_tab

        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/dashboard",
            extraction="browser",
        )

        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(return_value='<html>var csrf = "tok123";</html>')
        mock_browser = MagicMock()
        mock_browser.get = AsyncMock(return_value=mock_tab)
        mock_tab.browser = mock_browser

        results = await extract_tokens_from_tab(mock_tab, [token], "https://example.com")
        assert results == {"X-CSRF": "tok123"}

    @pytest.mark.asyncio
    async def test_reads_meta_and_hidden_input_tokens_as_the_digest_does(self) -> None:
        """from_meta_tag and from_hidden_input read the rendered page through
        graftpunk.page_values: attributes in any order, the value decoded, the first
        of a name, nothing inside a script."""
        from graftpunk.tokens import Token, extract_tokens_from_tab

        tokens = [
            Token.from_meta_tag("csrf-token", "X-CSRF", extraction="browser"),
            Token.from_hidden_input("csrf", "X-Form", extraction="browser"),
        ]
        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(
            return_value=(
                '<html><head><meta content="meta&#43;Value1" name="csrf-token"></head><body>'
                "<script>'<input type=hidden name=csrf value=scriptValue1>'</script>"
                '<input value="formValue1" type="hidden" name="csrf">'
                '<input type="hidden" name="csrf" value="laterValue1"></body></html>'
            )
        )
        mock_browser = MagicMock()
        mock_browser.get = AsyncMock(return_value=mock_tab)
        mock_tab.browser = mock_browser

        results = await extract_tokens_from_tab(mock_tab, tokens, "https://example.com")
        assert results == {"X-CSRF": "meta+Value1", "X-Form": "formValue1"}
        mock_browser.get.assert_awaited_once_with("https://example.com/")

    @pytest.mark.asyncio
    async def test_no_browser_started(self) -> None:
        """extract_tokens_from_tab does NOT start a new browser."""
        from graftpunk.tokens import Token, extract_tokens_from_tab

        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/",
            extraction="browser",
        )

        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(return_value='csrf = "v1";')
        mock_browser = MagicMock()
        mock_browser.get = AsyncMock(return_value=mock_tab)
        mock_tab.browser = mock_browser

        with patch("graftpunk.tokens.nodriver_start") as mock_start:
            await extract_tokens_from_tab(mock_tab, [token], "https://example.com")

        mock_start.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_non_page_tokens(self) -> None:
        """Cookie-source tokens are skipped (not page-extractable)."""
        from graftpunk.tokens import Token, extract_tokens_from_tab

        token = Token(name="X-Session", source="cookie", cookie_name="sid")

        mock_tab = _AwaitableMock()
        mock_tab.browser = MagicMock()

        results = await extract_tokens_from_tab(mock_tab, [token], "https://example.com")
        assert results == {}

    @pytest.mark.asyncio
    async def test_timeout_skips_url_and_continues(self) -> None:
        """Per-URL timeout skips the timed-out URL without crashing."""
        import asyncio

        from graftpunk.tokens import Token, extract_tokens_from_tab

        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf = "([^"]+)"',
            page_url="/slow",
            extraction="browser",
        )

        async def _hang(*_args, **_kwargs):
            await asyncio.sleep(999)

        mock_tab = _AwaitableMock()
        mock_browser = MagicMock()
        mock_browser.get = _hang
        mock_tab.browser = mock_browser

        with patch("graftpunk.tokens._TOKEN_NAV_TIMEOUT", 0.05):
            results = await extract_tokens_from_tab(mock_tab, [token], "https://example.com")

        assert results == {}


def _far() -> float:
    """An end for _poll_for_tokens that no test here reaches."""
    return asyncio.get_running_loop().time() + 60.0


class TestPollForTokens:
    """Direct tests for _poll_for_tokens retry logic."""

    @pytest.mark.asyncio
    async def test_found_on_first_attempt_no_sleep(self) -> None:
        """Token present immediately — no retry sleep needed."""
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf="([^"]+)"',
            page_url="/dash",
        )
        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(return_value='<meta csrf="abc123">')

        results = await _poll_for_tokens(
            mock_tab, [token], "https://x.com/dash", "test", end=_far()
        )

        assert results == {"X-CSRF": "abc123"}
        mock_tab.sleep.assert_not_called()

    @pytest.mark.asyncio
    async def test_found_on_retry(self) -> None:
        """Token not found on first attempt but found on second."""
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf="([^"]+)"',
            page_url="/dash",
        )
        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(
            side_effect=["<html>loading...</html>", '<meta csrf="abc123">']
        )

        results = await _poll_for_tokens(
            mock_tab, [token], "https://x.com/dash", "test", end=_far()
        )

        assert results == {"X-CSRF": "abc123"}
        mock_tab.sleep.assert_called_once()

    @pytest.mark.asyncio
    async def test_all_attempts_exhausted(self) -> None:
        """All polling attempts fail — returns empty and logs warning."""
        token = Token(
            name="X-CSRF",
            source="page",
            pattern=r'csrf="([^"]+)"',
            page_url="/dash",
        )
        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(return_value="<html>no token here</html>")

        results = await _poll_for_tokens(
            mock_tab, [token], "https://x.com/dash", "test", end=_far()
        )

        assert results == {}

    @pytest.mark.asyncio
    async def test_multiple_tokens_partial_match(self) -> None:
        """One token found on first attempt, second found on retry."""
        t1 = Token(name="X-A", source="page", pattern=r'a="([^"]+)"', page_url="/p")
        t2 = Token(name="X-B", source="page", pattern=r'b="([^"]+)"', page_url="/p")
        mock_tab = _AwaitableMock()
        mock_tab.get_content = AsyncMock(side_effect=['<meta a="1">', '<meta a="1" b="2">'])

        results = await _poll_for_tokens(mock_tab, [t1, t2], "https://x.com/p", "test", end=_far())

        assert results == {"X-A": "1", "X-B": "2"}


def _hygiene_browser(profile: Path | None = None) -> MagicMock:
    """A fake nodriver browser whose config says nodriver made its profile directory."""
    tab = _AwaitableMock()
    tab.get_content = AsyncMock(return_value='csrf = "v1";')
    browser = MagicMock()
    browser.main_tab = tab
    browser.get = AsyncMock(return_value=tab)
    browser.stop = MagicMock()
    browser.config.uses_custom_data_dir = False
    browser.config.user_data_dir = str(profile) if profile is not None else None
    return browser


_HYGIENE_TOKEN = Token(
    name="X-CSRF",
    source="page",
    pattern=r'csrf = "([^"]+)"',
    page_url="/app",
    extraction="browser",
)


@contextmanager
def _patched_nodriver(start: object) -> Iterator[None]:
    """Everything outside the code under test: the nodriver module and the registry."""
    module = MagicMock()
    module.start = start
    with (
        patch.dict("sys.modules", {"nodriver": module}),
        patch(
            "graftpunk.session.inject_cookies_to_nodriver",
            new_callable=AsyncMock,
            return_value=(0, 0),
        ),
        patch("graftpunk.tokens._deregister_nodriver_browser"),
    ):
        yield


class TestBrowserExtractionAnswersDialogs:
    @pytest.mark.asyncio
    async def test_dialogs_are_answered_on_the_navigated_tab_before_any_navigation(
        self,
    ) -> None:
        """#320: the extraction browser is headless, so nobody can answer an alert,
        and one the page opens while loading would stop the extraction."""
        from graftpunk.tokens import _extract_tokens_browser

        browser = _hygiene_browser()
        navigated = MagicMock()
        browser.tabs = [navigated]
        order: list[object] = []

        async def answer(tab: object) -> None:
            order.append(tab)

        async def answer_new_tabs(watched: object) -> None:
            order.append(("new tabs", watched))

        async def get(url: str) -> object:
            order.append(url)
            return browser.main_tab

        browser.get = get

        with (
            _patched_nodriver(AsyncMock(return_value=browser)),
            patch("graftpunk.tokens.answer_dialogs", answer),
            patch("graftpunk.tokens.answer_dialogs_in_new_tabs", answer_new_tabs),
        ):
            await _extract_tokens_browser(
                requests.Session(), [_HYGIENE_TOKEN], "https://example.com"
            )

        assert order == [navigated, ("new tabs", browser), "https://example.com/app"]

    @pytest.mark.asyncio
    async def test_the_new_tab_answerer_is_closed_before_the_browser_stops(self) -> None:
        """#353: its connection keeps auto-attach on until it is closed, so it is
        closed on this loop first, and that end is no loss."""
        from structlog.testing import capture_logs

        from graftpunk import dialogs
        from graftpunk.tokens import _extract_tokens_browser
        from tests.unit.test_headless_dialogs import ChromeEndpoint

        opened: list[ChromeEndpoint] = []

        async def open_socket(url: str) -> ChromeEndpoint:
            opened.append(ChromeEndpoint(url))
            return opened[-1]

        browser = _hygiene_browser()
        browser.tabs = [MagicMock()]
        browser.targets = []
        browser.websocket_url = "ws://127.0.0.1:9/devtools/browser/x"
        browser._gp_dialog_new_tabs = None
        at_stop: list[bool] = []
        browser.stop = MagicMock(side_effect=lambda: at_stop.append(opened[0].closed))

        with (
            _patched_nodriver(AsyncMock(return_value=browser)),
            patch("graftpunk.tokens.answer_dialogs", AsyncMock()),
            patch.object(dialogs, "_open_socket", open_socket),
            capture_logs() as logs,
        ):
            await _extract_tokens_browser(
                requests.Session(), [_HYGIENE_TOKEN], "https://example.com"
            )

        (endpoint,) = opened
        assert endpoint.on(None) == ["Target.setAutoAttach"]
        assert at_stop == [True]
        assert browser._gp_dialog_new_tabs.ended
        assert [e for e in logs if e["log_level"] == "warning"] == []

    @pytest.mark.asyncio
    async def test_the_browser_still_stops_when_closing_the_answerer_raises(self) -> None:
        """A cancellation that lands while the answerer closes still stops the
        browser and releases it, then propagates."""
        import asyncio

        from graftpunk.tokens import _extract_tokens_browser

        browser = _hygiene_browser()
        browser.tabs = [MagicMock()]
        close = AsyncMock(side_effect=asyncio.CancelledError)

        with (
            _patched_nodriver(AsyncMock(return_value=browser)),
            patch("graftpunk.tokens.answer_dialogs", AsyncMock()),
            patch("graftpunk.tokens.answer_dialogs_in_new_tabs", AsyncMock()),
            patch("graftpunk.tokens.close_dialogs_in_new_tabs", close),
            patch("graftpunk.tokens._deregister_nodriver_browser") as deregister,
            patch("graftpunk.tokens.unregister_live_browser") as unregister,
            patch("graftpunk.tokens.remove_browser_temp_profile") as remove_profile,
            pytest.raises(asyncio.CancelledError),
        ):
            await _extract_tokens_browser(
                requests.Session(), [_HYGIENE_TOKEN], "https://example.com"
            )

        close.assert_awaited_once_with(browser)
        browser.stop.assert_called_once_with()
        deregister.assert_called_once_with(browser)
        assert unregister.call_count == 1
        remove_profile.assert_called_once_with(browser)


class TestBrowserExtractionHygiene:
    """The third launch site marks, sweeps, registers and cleans up like the other two (#96)."""

    @pytest.mark.asyncio
    async def test_the_shared_switches_reach_nodriver_start(
        self, mock_keychain_switches: int, keychain_check_threads: list[int]
    ) -> None:
        from graftpunk.chrome_orphans import base_browser_args
        from graftpunk.tokens import _extract_tokens_browser

        started: list[dict] = []

        async def fake_start(**kwargs: object) -> MagicMock:
            started.append(kwargs)
            return _hygiene_browser()

        with _patched_nodriver(fake_start):
            await _extract_tokens_browser(
                requests.Session(), [_HYGIENE_TOKEN], "https://example.com"
            )

        (kwargs,) = started
        [checked_on] = keychain_check_threads
        assert checked_on != threading.get_ident()
        assert kwargs["browser_args"] == base_browser_args()
        assert kwargs["browser_args"].count("--use-mock-keychain") == mock_keychain_switches

    @pytest.mark.asyncio
    async def test_the_sweep_runs_before_the_browser_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from graftpunk.browser_launch import CleanupReport
        from graftpunk.tokens import _extract_tokens_browser

        order: list[str] = []

        def fake_prepare() -> CleanupReport:
            order.append("sweep")
            return CleanupReport()

        monkeypatch.setattr("graftpunk.tokens.prepare_browser_launch", fake_prepare)

        async def fake_start(**kwargs: object) -> MagicMock:
            order.append("start")
            return _hygiene_browser()

        with _patched_nodriver(fake_start):
            await _extract_tokens_browser(
                requests.Session(), [_HYGIENE_TOKEN], "https://example.com"
            )

        assert order == ["sweep", "start"]

    @pytest.mark.asyncio
    async def test_the_browser_is_registered_for_signals_and_released_on_stop(self) -> None:
        from graftpunk.signals import live_browsers
        from graftpunk.tokens import _extract_tokens_browser

        browser = _hygiene_browser()
        registered: list = []

        async def get(_url: str) -> object:
            registered.extend(live_browsers())
            return browser.main_tab

        browser.get = get

        with _patched_nodriver(AsyncMock(return_value=browser)):
            await _extract_tokens_browser(
                requests.Session(), [_HYGIENE_TOKEN], "https://example.com"
            )

        assert any(getattr(handle, "_browser", None) is browser for handle in registered)
        assert not any(getattr(handle, "_browser", None) is browser for handle in live_browsers())

    @pytest.mark.asyncio
    async def test_the_temp_profile_is_removed_after_the_browser_stops(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The leak this site had: nodriver made the directory and nobody deleted it."""
        from graftpunk.tokens import _extract_tokens_browser

        profile = _temp_profile(tmp_path, monkeypatch, "uc_tokens")

        with _patched_nodriver(AsyncMock(return_value=_hygiene_browser(profile))):
            await _extract_tokens_browser(
                requests.Session(), [_HYGIENE_TOKEN], "https://example.com"
            )

        assert not profile.exists()

    @pytest.mark.asyncio
    async def test_a_stop_that_raises_still_releases_the_browser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The releases sit in a finally behind the stop, so a broken stop leaks nothing."""
        from graftpunk.signals import live_browsers
        from graftpunk.tokens import _extract_tokens_browser

        profile = _temp_profile(tmp_path, monkeypatch, "uc_raised")
        browser = _hygiene_browser(profile)
        browser.stop = MagicMock(side_effect=ValueError("stop blew up"))

        with (
            _patched_nodriver(AsyncMock(return_value=browser)),
            pytest.raises(ValueError, match="stop blew up"),
        ):
            await _extract_tokens_browser(
                requests.Session(), [_HYGIENE_TOKEN], "https://example.com"
            )

        assert not profile.exists()
        assert not any(getattr(handle, "_browser", None) is browser for handle in live_browsers())


def _temp_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    """A uc_ directory under a temp root this test owns, so no real profile is at risk."""
    import tempfile

    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_root))
    profile = temp_root / name
    (profile / "Default").mkdir(parents=True)
    return profile


class TestBrowserExtractionArmsTheHandlers:
    """Arming runs on the thread that calls in, not in the worker the extraction may use."""

    def test_the_sync_path_arms_them_on_the_calling_thread(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``signal.signal`` raises off the main thread and the installer swallows that.

        The async branch hands the coroutine to a worker thread, so arming
        inside the extraction would leave the process with no handlers and no
        error.
        """
        import signal as signal_module

        from graftpunk import chrome_orphans, signals
        from graftpunk.browser_launch import CleanupReport
        from graftpunk.tokens import _run_browser_extraction

        monkeypatch.setattr(chrome_orphans, "_ARMED", True)
        # The sweep is replaced at this module's call site, so an armed pass in
        # this test can never reach the real process table.
        monkeypatch.setattr("graftpunk.tokens.prepare_browser_launch", CleanupReport)
        monkeypatch.setattr(signals, "auto_install", True)
        signal_module.signal(signal_module.SIGTERM, signal_module.SIG_DFL)

        with patch(
            "graftpunk.tokens._extract_tokens_browser", new_callable=AsyncMock
        ) as mock_extract:
            mock_extract.return_value = {}
            _run_browser_extraction(requests.Session(), [_HYGIENE_TOKEN], "https://example.com")

        assert signal_module.getsignal(signal_module.SIGTERM) is signals._handle_termination


# ---------------------------------------------------------------------------
# A token page that answered an HTTP error: a site that refuses a headless
# browser answers 403 to it, and the token is then never on the page.
# ---------------------------------------------------------------------------


def _status_browser(status: object) -> MagicMock:
    """A browser whose page holds no token and whose navigation answered *status*
    (what ``performance``'s navigation entry reports as ``responseStatus``)."""
    browser = _hygiene_browser()
    tab = browser.main_tab
    tab.get_content = AsyncMock(return_value="<html><title>403 refused</title></html>")
    if isinstance(status, BaseException):
        tab.evaluate = AsyncMock(side_effect=status)
    else:
        tab.evaluate = AsyncMock(return_value=status)
    return browser


class TestTokenPageHttpError:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 500])
    async def test_an_error_status_on_a_page_whose_token_was_not_read_is_reported(
        self, status: int
    ) -> None:
        from structlog.testing import capture_logs

        from graftpunk.tokens import _extract_tokens_browser

        errors: dict[str, int] = {}
        with (
            _patched_nodriver(AsyncMock(return_value=_status_browser(status))),
            capture_logs() as logs,
        ):
            results = await _extract_tokens_browser(
                requests.Session(),
                [_HYGIENE_TOKEN],
                "https://example.com",
                http_errors=errors,
            )

        assert results == {}
        assert errors == {"https://example.com/app": status}
        (event,) = [e for e in logs if e["event"] == "browser_token_page_http_error"]
        assert event["status"] == status
        assert event["url"] == "https://example.com/app"
        assert event["log_level"] == "warning"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [200, 304, None, "403", True, RuntimeError("closed")])
    async def test_no_error_status_is_reported_for_a_success_or_an_unreadable_one(
        self, status: object
    ) -> None:
        from graftpunk.tokens import _extract_tokens_browser

        errors: dict[str, int] = {}
        with _patched_nodriver(AsyncMock(return_value=_status_browser(status))):
            results = await _extract_tokens_browser(
                requests.Session(),
                [_HYGIENE_TOKEN],
                "https://example.com",
                http_errors=errors,
            )

        assert results == {}
        assert errors == {}

    @pytest.mark.asyncio
    async def test_a_status_read_that_never_answers_gives_up_within_its_bound(self) -> None:
        import time

        from graftpunk.tokens import _page_error_status

        tab = MagicMock()
        tab.evaluate = MagicMock(return_value=asyncio.get_running_loop().create_future())
        began = time.monotonic()
        assert await _page_error_status(tab, within=0.05) is None
        assert time.monotonic() - began < 1.0

    @pytest.mark.asyncio
    async def test_a_page_whose_token_was_read_is_not_asked_for_its_status(self) -> None:
        from graftpunk.tokens import _extract_tokens_browser

        browser = _hygiene_browser()
        browser.main_tab.evaluate = AsyncMock(return_value=403)
        errors: dict[str, int] = {}
        with _patched_nodriver(AsyncMock(return_value=browser)):
            results = await _extract_tokens_browser(
                requests.Session(), [_HYGIENE_TOKEN], "https://example.com", http_errors=errors
            )

        assert results == {"X-CSRF": "v1"}
        assert errors == {}


def _fails_with(errors: dict[str, int]) -> object:
    def run(_session: object, _tokens: object, _base: object, **kwargs: object) -> dict:
        sink = kwargs.get("http_errors")
        assert isinstance(sink, dict)
        sink.update(errors)
        return {}

    return run


class TestTheMessageForATokenTheBrowserDidNotRead:
    def _message(self, errors: dict[str, int], *, headless: bool) -> str:
        from graftpunk.exceptions import TokenExtractionError

        config = TokenConfig(tokens=(_HYGIENE_TOKEN,), headless=headless)
        with (
            patch("graftpunk.tokens._run_browser_extraction", side_effect=_fails_with(errors)),
            pytest.raises(TokenExtractionError) as raised,
        ):
            prepare_session(requests.Session(), config, "https://example.com")
        return str(raised.value)

    def test_a_headless_read_of_a_page_that_answered_403_names_the_status_and_the_setting(
        self,
    ) -> None:
        text = self._message({"https://example.com/app": 403}, headless=True)
        assert "Browser extraction failed for token 'X-CSRF'" in text
        assert "https://example.com/app answered HTTP 403" in text
        assert "TokenConfig(headless=False)" in text
        assert "redirected to login" not in text

    @pytest.mark.parametrize("status", [401, 403, 429])
    def test_a_refusal_status_on_a_headless_read_gets_the_hint(self, status: int) -> None:
        text = self._message({"https://example.com/app": status}, headless=True)
        assert f"answered HTTP {status}; a site that refuses a headless browser" in text

    @pytest.mark.parametrize("status", [400, 404, 410, 500, 503])
    def test_another_error_status_is_named_without_the_hint(self, status: int) -> None:
        text = self._message({"https://example.com/app": status}, headless=True)
        assert f"its page https://example.com/app answered HTTP {status}; see the" in text
        assert "headless" not in text

    def test_a_visible_read_of_a_page_that_answered_403_names_the_status_only(self) -> None:
        text = self._message({"https://example.com/app": 403}, headless=False)
        assert "https://example.com/app answered HTTP 403" in text
        assert "headless" not in text

    def test_a_headless_read_without_an_error_status_says_a_refusal_looks_the_same(
        self,
    ) -> None:
        text = self._message({}, headless=True)
        assert "redirected to login (re-login) or the pattern no longer matches" in text
        assert "refuses a headless browser" in text
        assert "TokenConfig(headless=False)" in text

    def test_a_visible_read_without_an_error_status_keeps_the_1_46_0_text(self) -> None:
        text = self._message({}, headless=False)
        assert text == (
            "Browser extraction failed for token 'X-CSRF': the page may have redirected "
            "to login (re-login) or the pattern no longer matches (update the Token "
            "config); see the browser_token_* log lines for the per-URL result"
        )
