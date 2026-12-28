"""Name a login that failed because the site showed a check for bots.

A plugin says what its site shows then (``LoginConfig.bot_check``). When a login
raises while its browser is still open, the page and its own frames are read once for
that text. graftpunk does not answer such a check and does not try the login again.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Iterator
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from graftpunk.cdp_wait import answer_within
from graftpunk.exceptions import PluginError
from graftpunk.logging import get_logger

if TYPE_CHECKING:
    from graftpunk.plugins.cli_plugin import SitePlugin

LOG = get_logger(__name__)

_READ_WAIT_S = 5.0

# A frame of another origin has no contentDocument to give. A frame that is not laid out
# is left out: innerText of what is not rendered is its whole text, scripts included.
# JSON text, because nodriver hands an object back as a handle, by value or not.
_SHOWN_JS = """(() => {
  const texts = [];
  const walk = (page) => {
    if (!page) return;
    if (page.body) texts.push(page.body.innerText || "");
    for (const frame of page.querySelectorAll("iframe, frame")) {
      if (frame.getClientRects().length) walk(frame.contentDocument);
    }
  };
  walk(document);
  return JSON.stringify({url: location.href, text: texts.join("\\n")});
})()"""


def _declared(plugin: SitePlugin) -> str:
    return getattr(getattr(plugin, "login_config", None), "bot_check", "")


def _plain(text: str) -> str:
    """*text* as it is compared: a page breaks its lines where it likes."""
    return " ".join(text.split()).lower()


def _without_query(url: str) -> str:
    """*url* without its query, its fragment, and any user name or password."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def _error_for(plugin: SitePlugin, answer: Any) -> PluginError | None:
    """The error for the page *answer* describes, or None when it shows no such check."""
    text = _declared(plugin)
    shown = json.loads(answer)
    if _plain(text) not in _plain(shown["text"]):
        return None
    url = _without_query(shown["url"])
    LOG.warning("login_blocked_by_bot_check", plugin=plugin.site_name, url=url)
    error = PluginError(
        f"{plugin.site_name} showed a check for bots during the login ('{text}'), at {url}. "
        "graftpunk does not answer one, and trying again at once can make it last. Log in "
        "again later."
    )
    error._bot_check = True
    return error


def _read_failed(plugin: SitePlugin, exc: Exception) -> None:
    LOG.debug(
        "login_bot_check_read_failed",
        plugin=plugin.site_name,
        error=str(exc),
        exc_type=type(exc).__name__,
    )


@contextlib.asynccontextmanager
async def bot_check_named_nodriver(plugin: SitePlugin, tab: Any) -> AsyncIterator[None]:
    """Run a login's block on *tab*. What it raises is raised as it is, unless the page
    shows the plugin's ``bot_check`` text: then a ``PluginError`` that says so, from it."""
    try:
        yield
    except Exception as exc:
        named = None
        if _declared(plugin):
            try:
                read = tab.evaluate(_SHOWN_JS, return_by_value=True)
                named = _error_for(plugin, await answer_within(read, _READ_WAIT_S))
            except Exception as read_exc:  # broad by design: the login's own error stands
                _read_failed(plugin, read_exc)
        if named is None:
            raise
        raise named from exc


@contextlib.contextmanager
def bot_check_named_selenium(plugin: SitePlugin, driver: Any) -> Iterator[None]:
    """:func:`bot_check_named_nodriver` for a selenium driver.

    The read waits for as long as the page keeps its thread busy: a script timeout does
    not end a call to a page that does not answer (measured with ChromeDriver 159)."""
    try:
        yield
    except Exception as exc:
        named = None
        if _declared(plugin):
            try:
                # The login can have left the driver in a frame. What follows closes
                # the browser, so the frame is not put back.
                driver.switch_to.default_content()
                named = _error_for(plugin, driver.execute_script(f"return {_SHOWN_JS}"))
            except Exception as read_exc:  # broad by design: the login's own error stands
                _read_failed(plugin, read_exc)
        if named is None:
            raise
        raise named from exc
