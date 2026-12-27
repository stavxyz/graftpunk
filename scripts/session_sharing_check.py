#!/usr/bin/env python3
"""Check that programs sharing one stored session lose none of each other's changes.

Starts several processes that load one session, wait for each other, and write back
one cookie each at the same moment. Then it signs in again, and lets a program that
still holds the session before that write back. Exit 0 when every change is kept and
the new sign-in stands, 1 otherwise.

    uv run python scripts/session_sharing_check.py                 # a temporary local store
    uv run python scripts/session_sharing_check.py --configured    # the store gp is set up with

With --configured it writes to that store (S3, R2, or Supabase, by the same settings
gp uses). It saves one session under a new name that holds made-up cookies, reads and
clears only that one, and prints the name first, so an interrupted run can be cleaned
up with ``gp session clear``. Run it when the store, its settings, or how graftpunk
saves sessions changes. On Supabase, which has no conditional writes, the first check
can fail.
"""

import argparse
import multiprocessing
import os
import sys
import tempfile
import uuid
from typing import Any

import requests

DOMAIN = "sharing-check.test"


def _set(session: requests.Session, name: str, value: str) -> None:
    session.cookies.set(name, value, domain=DOMAIN, path="/")


def _write_back(slot: str, number: int, barrier: Any) -> None:
    from graftpunk.cache import load_session_for_api, update_session_cookies

    session = load_session_for_api(slot)
    _set(session, f"writer{number}", "1")
    barrier.wait(timeout=60)
    update_session_cookies(session, slot)


def _cookies(slot: str) -> dict[str, str | None]:
    from graftpunk.cache import load_session_for_api

    return {cookie.name: cookie.value for cookie in load_session_for_api(slot).cookies}


def check(slot: str, writers: int) -> bool:
    """Run both checks on *slot*, which must not exist yet."""
    from graftpunk.cache import cache_session, load_session_for_api, update_session_cookies

    def sign_in(value: str) -> None:
        session = requests.Session()
        _set(session, "sid", value)
        cache_session(session, slot)

    sign_in("first")
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(writers)
    processes = [
        context.Process(target=_write_back, args=(slot, number, barrier))
        for number in range(writers)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join()
    kept = sum(name.startswith("writer") for name in _cookies(slot))
    print(f"{'ok  ' if kept == writers else 'FAIL'} {kept} of {writers} changes kept")

    holder = load_session_for_api(slot)
    sign_in("second")
    _set(holder, "sid", "first-rotated")
    update_session_cookies(holder, slot)
    stands = _cookies(slot).get("sid") == "second"
    print(f"{'ok  ' if stands else 'FAIL'} the new sign-in {'stands' if stands else 'is lost'}")
    return kept == writers and stands


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--writers", type=int, default=6, help="processes at once (default 6)")
    parser.add_argument(
        "--configured", action="store_true", help="use the store gp is set up with, not a new one"
    )
    args = parser.parse_args(argv)
    slot = f"sharing-check-{uuid.uuid4().hex[:12]}"
    os.environ.setdefault("GRAFTPUNK_LOG_LEVEL", "WARNING")

    with tempfile.TemporaryDirectory(prefix="graftpunk-sharing-") as folder:
        if not args.configured:
            os.environ["GRAFTPUNK_CONFIG_DIR"] = folder
            os.environ["GRAFTPUNK_STORAGE_BACKEND"] = "local"
        from graftpunk.cache import clear_session_cache
        from graftpunk.config import get_settings

        print(f"{get_settings().storage_backend} store, session {slot}")
        try:
            passed = check(slot, args.writers)
        finally:
            clear_session_cache(slot)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
