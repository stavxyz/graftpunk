#!/usr/bin/env python3
"""Does ``graftpunk.plugins.fill_field`` fill a field in the Chrome installed here?

Starts one headless Chrome on a temporary profile and opens pages of its own (no
site is contacted): a plain field, a field already holding text, a field the page
replaces the moment it is typed into, a field that upper-cases what it is given, a
hidden copy ahead of the visible field, and a field that empties itself on every
key, which must be refused. Run it after a change to how a login fills its fields
or finds its elements, and after a nodriver upgrade.

Usage: python scripts/fill_field_probe.py
Exit 0 when every page ends as expected, 1 when one does not.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import urllib.parse

from graftpunk.exceptions import PluginError
from graftpunk.plugins import fill_field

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


async def main() -> int:
    import nodriver

    failed = 0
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
        finally:
            browser.stop()
            await asyncio.sleep(1)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
