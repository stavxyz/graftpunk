#!/usr/bin/env python3
"""Do ``fill_field`` and ``wait_for_element`` work in the Chrome installed here?

Starts one headless Chrome on a temporary profile and opens pages of its own (no
site is contacted): a plain field, a field already holding text, a field the page
replaces the moment it is typed into, a field that upper-cases what it is given, a
hidden copy ahead of the visible field, and a field that empties itself on every
key, which must be refused. Then it waits, three times, for an element that appears
only after five pages that each move on by script, served from 127.0.0.1, and once
on a page held by an ``alert()``, where the wait must end on time. Run it
after a change to how a login fills its fields or finds its elements, and after a
nodriver upgrade.

Usage: python scripts/fill_field_probe.py
Exit 0 when every page ends as expected, 1 when one does not.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from graftpunk.exceptions import PluginError
from graftpunk.plugins import fill_field, wait_for_element

TYPED = "alice"
REFUSED = "refused"
_REPLACE = """<div id=box><input id=f></div><script>
let once = true;
box.addEventListener('focusin', () => { if (once) { once = false;
  setTimeout(() => { box.innerHTML = '<input id=f>'; }, 0); } });
</script>"""
# page name: (body, what the field must hold afterwards)
PAGES = {
    "plain": ("<input id=f>", TYPED),
    "prefilled": ("<input id=f value=bob>", TYPED),
    "replaced while typing": (_REPLACE, TYPED),
    "upper-cased by the site": (
        "<input id=f oninput='this.value = this.value.toUpperCase()'>",
        TYPED.upper(),
    ),
    "hidden copy first": ("<input id=f style='display:none'><input id=f>", TYPED),
    "empties itself": ("<input id=f oninput='this.value = \"\"'>", REFUSED),
}
_HELD = "JSON.stringify([...document.querySelectorAll('#f')].map(e => e.value).join(''))"


async def outcome(tab: object, body: str) -> str:
    """What the field holds after one fill of a page with *body*, or ``refused``."""
    page = await tab.get("data:text/html," + urllib.parse.quote(f"<!doctype html>{body}"))  # type: ignore[attr-defined]
    try:
        await fill_field(page, "#f", TYPED, name="user")
    except PluginError:
        return REFUSED
    return json.loads(await page.evaluate(_HELD, return_by_value=True))


class _Hops(BaseHTTPRequestHandler):
    """``/5`` moves on by script to ``/4``, and so on to ``/0``, which has the element."""

    def do_GET(self) -> None:
        left = int(self.path.strip("/")) if self.path.strip("/").isdigit() else 0
        body = f"<script>location.replace('/{left - 1}')</script>" if left else "<p id=done>in</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<!doctype html>{body}".encode())

    def log_message(self, format: str, *args: object) -> None:
        """Quiet: the outcome lines are the output."""


async def arrives(tab: object, origin: str) -> str:
    """``arrived`` when the wait outlasts the pages in between, else what it raised."""
    page = await tab.get("about:blank")  # type: ignore[attr-defined]
    await page.evaluate(f"location.href = '{origin}/5'")
    try:
        await wait_for_element(page, "#done", timeout=15)
    except Exception as exc:  # broad by design: any exception is the finding
        return f"{type(exc).__name__}: {exc}"
    return "arrived"


async def held(tab: object) -> str:
    """``ended`` when a wait on a page held by an ``alert()`` ends at its timeout."""
    page = await tab.get("data:text/html,<script>setTimeout(() => alert(1), 200)</script>")  # type: ignore[attr-defined]
    await asyncio.sleep(1)
    try:
        await asyncio.wait_for(wait_for_element(page, "#done", timeout=2), 6)
    except PluginError:
        return "ended"
    except TimeoutError:
        return "still waiting after 6 s"
    return "matched something"


async def main() -> int:
    import nodriver

    failed = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Hops)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        browser = await nodriver.start(
            headless=True,
            user_data_dir=profile,
            browser_args=["--use-mock-keychain", "--password-store=basic"],
        )
        try:
            for name, (body, expected) in PAGES.items():
                got = await outcome(browser, body)
                failed += got != expected
                print(f"{'ok  ' if got == expected else 'FAIL'} {name}: {got}")
            for _ in range(3):
                got = await arrives(browser, f"http://127.0.0.1:{server.server_port}")
                failed += got != "arrived"
                print(f"{'ok  ' if got == 'arrived' else 'FAIL'} wait through five pages: {got}")
            # Last: the page stays held, and its tab with it.
            got = await held(browser)
            failed += got != "ended"
            print(f"{'ok  ' if got == 'ended' else 'FAIL'} wait on a page held by alert(): {got}")
        finally:
            server.shutdown()
            browser.stop()
            await asyncio.sleep(1)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
