"""Nested ``login_account`` calls, run by test_login_api in a process of their own.

A deadlock here must end with that process, and not hang the test run.
Usage: python -m tests.unit.nested_login_script sync|to_thread|two_at_once|fork
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from typing import Any
from unittest.mock import patch

from graftpunk import login_account, login_api, paths
from graftpunk.cache import list_sessions
from graftpunk.plugins import SitePlugin, cache_login_session
from tests.unit.login_doubles import session

running = 0
most = 0


class Inner(SitePlugin):
    site_name = "mysite"
    session_name = "mysite"
    base_url = "https://mysite.example"

    async def login(self, credentials: dict[str, str]) -> bool:
        global running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.05)
        running -= 1
        cache_login_session(self, session("inner"))
        return True


class Outer(SitePlugin):
    site_name = "acme"
    session_name = "acme"
    base_url = "https://acme.example"

    def login(self, credentials: dict[str, str]) -> Any:
        if sys.argv[1] == "sync":
            login_account("mysite", "store1")
            return self._save()
        return self._in_threads(
            ["store1", "store2"] if sys.argv[1] == "two_at_once" else ["store1"]
        )

    async def _in_threads(self, accounts: list[str]) -> bool:
        await asyncio.gather(
            *(asyncio.to_thread(login_account, "mysite", account) for account in accounts)
        )
        return self._save()

    def _save(self) -> bool:
        cache_login_session(self, session("outer"))
        return True


def nested() -> None:
    print(login_account("acme", "store1"), *sorted(list_sessions()), most)


def fork() -> None:
    """Sign in within a child forked while another thread was in a login."""
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with login_api._one_at_a_time():
            held.set()
            release.wait()

    threading.Thread(target=hold, daemon=True).start()
    held.wait()
    child = os.fork()
    if child == 0:
        login_account("mysite", "store1")
        os._exit(0)
    for _ in range(300):
        done, status = os.waitpid(child, os.WNOHANG)
        if done:
            print("ended", os.waitstatus_to_exitcode(status))
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        print("blocked")
    release.set()


if __name__ == "__main__":
    table = 'username = "bob"\npassword = "two-pass"\n'
    names = ("acme.store1", "mysite.store1", "mysite.store2")
    accounts = paths.accounts_path()
    accounts.write_text("".join(f"[{name}]\n{table}" for name in names))
    accounts.chmod(0o600)
    with patch("graftpunk.plugins.discover_all_plugins", return_value=(Inner(), Outer())):
        fork() if sys.argv[1] == "fork" else nested()
