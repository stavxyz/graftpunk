"""Nested ``login_account`` calls, run by test_login_api in a process of their own.

A deadlock here must end with that process, and not hang the test run.
Usage: python -m tests.unit.nested_login_script SCENARIO, one of the keys of SCENARIOS.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch

from graftpunk import login_account, login_api, paths
from graftpunk.cache import list_sessions
from graftpunk.plugins import SitePlugin, cache_login_session
from tests.unit.login_doubles import session

ACCOUNTS = ("store1", "store2", "store3")

running: set[str] = set()
together: set[str] = set()
"""Each pair of ``mysite`` accounts whose logins ran at one time."""
seconds: dict[str, float] = {}
"""How long the login of a ``mysite`` account takes, when not 0.05."""
begun: dict[str, threading.Event] = {}
"""Set when the login of a ``mysite`` account runs."""
held: dict[str, threading.Event] = {}
"""What the login of a ``mysite`` account waits for before it ends."""


class Announced:
    """*lock*, setting *asked* when a call comes to take it."""

    def __init__(self, lock: Any, asked: threading.Event) -> None:
        self.lock, self.asked = lock, asked

    def __enter__(self) -> None:
        self.asked.set()
        self.lock.acquire()

    def __exit__(self, *exc: object) -> None:
        self.lock.release()


class Inner(SitePlugin):
    site_name = "mysite"
    session_name = "mysite"
    base_url = "https://mysite.example"

    async def login(self, credentials: dict[str, str]) -> bool:
        account = credentials["username"]
        together.update("+".join(sorted((account, other))) for other in running)
        running.add(account)
        if account in begun:
            begun[account].set()
        if account in held:
            await asyncio.to_thread(held[account].wait)
        await asyncio.sleep(seconds.get(account, 0.05))
        running.remove(account)
        cache_login_session(self, session("inner"))
        return True


class Doing(SitePlugin):
    """Its login does what the scenario sets as ``act``."""

    act: Callable[[], Any]

    def login(self, credentials: dict[str, str]) -> Any:
        done = self.act()
        return self._after(done) if asyncio.iscoroutine(done) else self._save()

    async def _after(self, done: Awaitable[Any]) -> bool:
        await done
        return self._save()

    def _save(self) -> bool:
        cache_login_session(self, session("outer"))
        return True


class Outer(Doing):
    site_name = "acme"
    session_name = "acme"
    base_url = "https://acme.example"


class Middle(Doing):
    site_name = "othersite"
    session_name = "othersite"
    base_url = "https://othersite.example"


outer, middle = Outer(), Middle()


def start(account: str, *, after: threading.Event | None = None, copied: bool) -> threading.Thread:
    """Sign in to ``mysite`` in a thread, with a copy of the context when *copied*."""

    def call() -> None:
        if after is not None:
            after.wait()
        login_account("mysite", account)

    context = contextvars.copy_context() if copied else contextvars.Context()
    thread = threading.Thread(target=context.run, args=(call,), daemon=True)
    thread.start()
    return thread


def until_running(account: str) -> None:
    while account not in running:
        time.sleep(0.005)


async def in_threads(*accounts: str) -> None:
    await asyncio.gather(*(asyncio.to_thread(login_account, "mysite", a) for a in accounts))


def nested(act: Callable[[], Any]) -> None:
    outer.act = act
    login_account("acme", "store1")


def outlived() -> None:
    """A thread a login started signs in after it, beside an unrelated login."""
    left: list[threading.Thread] = []
    go = threading.Event()
    seconds["store2"] = 0.5
    nested(lambda: left.append(start("store1", after=go, copied=True)))
    unrelated = start("store2", copied=False)
    until_running("store2")
    go.set()
    left[0].join()
    unrelated.join()


def outlived_inside() -> None:
    """The same thread, but the login around the one that started it still runs and
    waits for it."""
    left: list[threading.Thread] = []
    go = threading.Event()
    seconds["store2"] = 0.5
    middle.act = lambda: left.append(start("store1", after=go, copied=True))

    async def act() -> None:
        await asyncio.to_thread(login_account, "othersite", "store1")
        sibling = asyncio.create_task(in_threads("store2"))
        await asyncio.to_thread(until_running, "store2")
        go.set()
        await asyncio.to_thread(left[0].join)
        await sibling

    nested(act)


def outlived_waiting() -> None:
    """A call that waits for another nested one when the login around both ends."""
    left: list[threading.Thread] = []
    waiting, moved_on = threading.Event(), threading.Event()
    held.update(store1=threading.Event(), store3=moved_on)
    # Set by store2 whether it waits for store3, as it should, or runs beside it.
    begun["store2"] = moved_on

    def act() -> None:
        left.append(start("store1", copied=True))
        until_running("store1")
        around = login_api._started_from.get()
        assert around is not None
        around.lock = Announced(around.lock, waiting)
        left.append(start("store2", copied=True))
        waiting.wait()

    nested(act)
    left.append(start("store3", copied=False))
    until_running("store3")
    login_api._process_lock = Announced(login_api._process_lock, moved_on)
    held["store1"].set()
    for thread in left:
        thread.join()
    # It began while its login ran, so it may overlap an unrelated one.
    together.discard("store1+store3")


def fork() -> None:
    """Sign in within a child forked while another thread was in a login."""
    taken, release = threading.Event(), threading.Event()

    def hold() -> None:
        with login_api._one_at_a_time():
            taken.set()
            release.wait()

    threading.Thread(target=hold, daemon=True).start()
    taken.wait()
    child = os.fork()
    if child == 0:
        login_account("mysite", "store1")
        os._exit(0)
    for _ in range(300):
        done, status = os.waitpid(child, os.WNOHANG)
        if done:
            assert os.waitstatus_to_exitcode(status) == 0
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        raise AssertionError("the child's login did not end")
    release.set()


SCENARIOS: dict[str, Callable[[], None]] = {
    "sync": lambda: nested(lambda: login_account("mysite", "store1")),
    "to_thread": lambda: nested(lambda: in_threads("store1")),
    "two_at_once": lambda: nested(lambda: in_threads("store1", "store2")),
    "outlived": outlived,
    "outlived_inside": outlived_inside,
    "outlived_waiting": outlived_waiting,
    "fork": fork,
}

if __name__ == "__main__":
    accounts = paths.accounts_path()
    accounts.write_text(
        "".join(
            f'[{site}.{name}]\nusername = "{name}"\npassword = "two-pass"\n'
            for site in ("acme", "othersite", "mysite")
            for name in ACCOUNTS
        )
    )
    accounts.chmod(0o600)
    with patch("graftpunk.plugins.discover_all_plugins", return_value=(Inner(), outer, middle)):
        SCENARIOS[sys.argv[1]]()
    print(*sorted(list_sessions()), "together:", *sorted(together))
