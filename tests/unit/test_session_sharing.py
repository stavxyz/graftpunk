"""Several programs holding one stored session: a write-back stores only its own
changes, never undoes another's, and never writes over a newer sign-in."""

import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import requests

from graftpunk import cache
from graftpunk.cache import (
    cache_session,
    clear_session_cache,
    get_session_metadata,
    load_session_for_api,
    login_saves,
    update_session_cookies,
    update_session_status,
)
from graftpunk.exceptions import SessionExpiredError, SessionNotFoundError
from graftpunk.storage.local import LocalSessionStorage
from graftpunk.storage.s3 import S3SessionStorage
from graftpunk.tokens import _CACHE_ATTR, CachedToken
from tests.unit.s3_double import S3Double, client_error
from tests.unit.session_compat_cases import events

SCRIPT = Path(__file__).parents[2] / "scripts" / "session_sharing_check.py"


def session(**cookies: str) -> requests.Session:
    made = requests.Session()
    for name, value in cookies.items():
        put(made, name, value)
    return made


def put(holder: requests.Session, name: str, value: str) -> None:
    holder.cookies.set(name, value, domain="shop.test", path="/")


def stored(name: str = "shop@one") -> dict[str, str | None]:
    return {c.name: c.value for c in load_session_for_api(name).cookies}


@pytest.fixture
def s3() -> S3Double:
    return S3Double()


@pytest.fixture(params=["local", "s3"])
def store(
    request: pytest.FixtureRequest,
    session_store: object,
    s3: S3Double,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """Each test runs on the local store and on S3."""
    if request.param == "s3":
        use_s3(s3, monkeypatch)
    return request.param


def use_s3(s3: S3Double, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = S3SessionStorage(bucket="b", client=s3, base_delay=0.0)
    monkeypatch.setattr(cache, "_default_backend", lambda: backend)


@pytest.fixture
def on_s3(session_store: object, s3: S3Double, monkeypatch: pytest.MonkeyPatch) -> S3Double:
    use_s3(s3, monkeypatch)
    return s3


def test_a_holder_does_not_undo_what_another_stored(store: str) -> None:
    cache_session(session(sid="old"), "shop@one")
    a, b = load_session_for_api("shop@one"), load_session_for_api("shop@one")
    put(a, "sid", "rotated")
    update_session_cookies(a, "shop@one")
    put(b, "cart", "3")
    update_session_cookies(b, "shop@one")
    assert stored() == {"sid": "rotated", "cart": "3"}


def test_a_change_is_stored_once(store: str) -> None:
    cache_session(session(sid="old"), "shop@one")
    a, b = load_session_for_api("shop@one"), load_session_for_api("shop@one")
    put(a, "sid", "from-a")
    update_session_cookies(a, "shop@one")
    put(b, "sid", "from-b")
    update_session_cookies(b, "shop@one")
    update_session_cookies(a, "shop@one")
    assert stored() == {"sid": "from-b"}


def test_the_program_that_signed_in_keeps_writing_back(store: str) -> None:
    signed_in = session(sid="1")
    cache_session(signed_in, "shop@one")
    other = load_session_for_api("shop@one")
    put(other, "cart", "3")
    update_session_cookies(other, "shop@one")
    put(signed_in, "sid", "2")
    update_session_cookies(signed_in, "shop@one")
    assert stored() == {"sid": "2", "cart": "3"}


def test_an_old_holder_never_writes_over_a_new_sign_in(store: str, captured_logs: list) -> None:
    cache_session(session(sid="old"), "shop@one")
    holder = load_session_for_api("shop@one")
    cache_session(session(sid="new"), "shop@one")
    put(holder, "sid", "old-rotated")
    update_session_cookies(holder, "shop@one")
    assert stored() == {"sid": "new"}
    (skipped,) = events(captured_logs, "session_save_skipped_newer_login")
    assert skipped["session_name"] == "shop@one"
    # Loaded again, the same program writes back again.
    again = load_session_for_api("shop@one")
    put(again, "cart", "1")
    update_session_cookies(again, "shop@one")
    assert stored() == {"sid": "new", "cart": "1"}


def test_a_slot_an_older_release_wrote_still_takes_changes(session_store: object) -> None:
    """An older release's write-back leaves no login_id in the metadata."""
    cache_session(session(sid="old", lang="en"), "shop@one")
    holder = load_session_for_api("shop@one")
    metadata = session_store.sessions / "shop@one" / "metadata.json"
    fields = json.loads(metadata.read_text())
    assert fields.pop("login_id")
    metadata.write_text(json.dumps(fields))
    put(holder, "sid", "rotated")
    update_session_cookies(holder, "shop@one")
    assert stored() == {"sid": "rotated", "lang": "en"}


def test_a_session_that_was_never_loaded_stores_every_cookie(store: str) -> None:
    cache_session(session(sid="old", lang="en"), "shop@one")
    update_session_cookies(session(sid="mine", cart="2"), "shop@one")
    assert stored() == {"sid": "mine", "lang": "en", "cart": "2"}


@pytest.mark.parametrize("fmt", ["pickle", "record"])
def test_token_changes_merge(fmt: str, session_store: object) -> None:
    def token(name: str, value: str) -> CachedToken:
        return CachedToken(name=name, value=value, extracted_at=time.time(), ttl=60.0)

    session_store.seed(fmt)
    first = load_session_for_api("myshop")
    setattr(first, _CACHE_ATTR, {"csrf": token("csrf", "1"), "gone": token("gone", "1")})
    update_session_cookies(first, "myshop")

    a, b = load_session_for_api("myshop"), load_session_for_api("myshop")
    setattr(a, _CACHE_ATTR, {"csrf": token("csrf", "2")})
    update_session_cookies(a, "myshop")
    setattr(b, _CACHE_ATTR, {**getattr(b, _CACHE_ATTR), "extra": token("extra", "1")})
    update_session_cookies(b, "myshop")
    kept = getattr(load_session_for_api("myshop"), _CACHE_ATTR)
    assert {name: t.value for name, t in kept.items()} == {"csrf": "2", "extra": "1"}


def test_overlapping_write_backs_all_land(store: str) -> None:
    cache_session(session(sid="1"), "shop@one")
    holders = [load_session_for_api("shop@one") for _ in range(6)]
    for i, holder in enumerate(holders):
        put(holder, f"w{i}", "1")
    threads = [
        threading.Thread(target=update_session_cookies, args=(holder, "shop@one"))
        for holder in holders
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert stored() == {"sid": "1", **{f"w{i}": "1" for i in range(6)}}


def test_a_write_back_does_not_bring_back_a_cleared_session(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_session(session(sid="1"), "shop@one")
    holder = load_session_for_api("shop@one")
    real = cache._encode_as

    def cleared_meanwhile(value: object) -> bytes:
        clear_session_cache("shop@one")
        return real(value)

    monkeypatch.setattr(cache, "_encode_as", cleared_meanwhile)
    put(holder, "cart", "1")
    update_session_cookies(holder, "shop@one")
    with pytest.raises(SessionNotFoundError):
        load_session_for_api("shop@one")


def test_a_slot_that_keeps_changing_is_reported(
    store: str, monkeypatch: pytest.MonkeyPatch, captured_logs: list
) -> None:
    cache_session(session(sid="1"), "shop@one")
    holder = load_session_for_api("shop@one")
    monkeypatch.setattr(cache, "_WRITE_BACK_ATTEMPTS", 2)
    real = cache._encode_as

    def busy(value: object) -> bytes:
        update_session_status("shop@one", "active")
        return real(value)

    if store == "s3":  # there a status update alone does not stop a write-back
        pytest.skip("covered by test_a_status_update_during_a_save_keeps_the_pair_together")
    monkeypatch.setattr(cache, "_encode_as", busy)
    put(holder, "cart", "1")
    update_session_cookies(holder, "shop@one")
    (failed,) = events(captured_logs, "session_save_failed")
    assert failed["reason"] == "SlotChangedError"
    assert stored() == {"sid": "1"}


def test_a_write_back_inside_a_login_is_held_with_it(store: str) -> None:
    cache_session(session(sid="good"), "shop@one")
    with login_saves():
        with cache.hold_for_login():
            cache_session(session(sid="unproven"), "shop@one")
        checking = load_session_for_api("shop@one")
        put(checking, "seen", "1")
        update_session_cookies(checking, "shop@one")
        assert stored() == {"sid": "unproven", "seen": "1"}
    assert stored() == {"sid": "good"}


# --- the two objects S3 stores a session as


def on_nth_put(s3: S3Double, suffix: str, act: Callable[[], None]) -> None:
    """Run *act* once, just before the next write of an object ending in *suffix*."""

    def hook(key: str) -> None:
        if key.endswith(suffix):
            s3.before_put = lambda key: None
            act()

    s3.before_put = hook


def test_a_sign_in_between_the_two_writes_stands(on_s3: S3Double) -> None:
    cache_session(session(sid="old"), "shop@one")
    holder = load_session_for_api("shop@one")
    put(holder, "sid", "old-rotated")
    on_nth_put(on_s3, "metadata.json", lambda: cache_session(session(sid="new"), "shop@one"))
    update_session_cookies(holder, "shop@one")
    assert stored() == {"sid": "new"}


def test_a_status_update_during_a_save_keeps_the_pair_together(on_s3: S3Double) -> None:
    cache_session(session(sid="old"), "shop@one")
    holder = load_session_for_api("shop@one")
    put(holder, "sid", "rotated")
    on_nth_put(on_s3, "metadata.json", lambda: update_session_status("shop@one", "logged_out"))
    update_session_cookies(holder, "shop@one")
    assert stored() == {"sid": "rotated"}


def test_a_save_during_a_status_update_keeps_the_pair_together(on_s3: S3Double) -> None:
    cache_session(session(sid="old"), "shop@one")
    on_nth_put(on_s3, "metadata.json", lambda: cache_session(session(sid="new"), "shop@one"))
    update_session_status("shop@one", "logged_out")
    assert stored() == {"sid": "new"}
    assert get_session_metadata("shop@one")["status"] == "logged_out"


def test_a_write_whose_answer_was_lost_is_not_taken_for_anothers(
    on_s3: S3Double, monkeypatch: pytest.MonkeyPatch, captured_logs: list
) -> None:
    cache_session(session(sid="old"), "shop@one")
    holder = load_session_for_api("shop@one")
    put(holder, "sid", "rotated")
    real, lost = on_s3.put_object, []

    def answer_lost(**kwargs: object) -> object:
        answer = real(**kwargs)
        if not lost:
            lost.append(1)
            raise client_error("InternalError", 500, "PutObject")
        return answer

    monkeypatch.setattr(on_s3, "put_object", answer_lost)
    update_session_cookies(holder, "shop@one")
    assert stored() == {"sid": "rotated"}
    assert len(events(captured_logs, "session_cookies_updated")) == 1


def test_a_store_without_conditional_writes_is_still_written(
    on_s3: S3Double, monkeypatch: pytest.MonkeyPatch, captured_logs: list
) -> None:
    cache_session(session(sid="old"), "shop@one")
    holder = load_session_for_api("shop@one")
    put(holder, "sid", "rotated")
    real = on_s3.put_object

    def no_conditions(**kwargs: object) -> object:
        if "IfMatch" in kwargs:
            raise client_error("NotImplemented", 501, "PutObject")
        return real(**kwargs)

    monkeypatch.setattr(on_s3, "put_object", no_conditions)
    update_session_cookies(holder, "shop@one")
    assert stored() == {"sid": "rotated"}
    assert events(captured_logs, "s3_conditional_write_unsupported")


def test_a_load_between_the_two_writes_reads_again(
    on_s3: S3Double, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_session(session(sid="old"), "shop@one")
    before = dict(on_s3.objects)
    cache_session(session(sid="new"), "shop@one")
    after = dict(on_s3.objects)
    key = "sessions/shop@one/metadata.json"
    on_s3.objects[key] = before[key]
    monkeypatch.setattr(cache.time, "sleep", lambda _s: on_s3.objects.update(after))
    assert stored() == {"sid": "new"}


def test_a_slot_that_stays_mismatched_is_reported(
    on_s3: S3Double, monkeypatch: pytest.MonkeyPatch, captured_logs: list
) -> None:
    cache_session(session(sid="old"), "shop@one")
    metadata = on_s3.objects["sessions/shop@one/metadata.json"]
    cache_session(session(sid="new"), "shop@one")
    on_s3.objects["sessions/shop@one/metadata.json"] = metadata
    monkeypatch.setattr(cache.time, "sleep", lambda _s: None)
    with pytest.raises(SessionExpiredError, match="integrity check"):
        load_session_for_api("shop@one")
    assert len(events(captured_logs, "session_checksum_mismatch")) == 1


# --- the local store's lock


def test_a_local_save_goes_ahead_when_the_lock_cannot_be_taken(
    session_store: object, monkeypatch: pytest.MonkeyPatch, captured_logs: list
) -> None:
    def refused(_fd: int) -> None:
        raise OSError("no locks here")

    monkeypatch.setattr("graftpunk.storage.local._try_lock", refused)
    cache_session(session(sid="1"), "shop@one")
    assert stored() == {"sid": "1"}
    assert events(captured_logs, "session_lock_unavailable")


def test_a_stuck_holder_delays_a_save_and_does_not_stop_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_logs: list
) -> None:
    monkeypatch.setattr("graftpunk.storage.local._LOCK_WAIT_SECONDS", 0.05)
    first, second = LocalSessionStorage(tmp_path), LocalSessionStorage(tmp_path)
    with first._slot_lock("shop"):
        with second._slot_lock("other"):
            assert not events(captured_logs, "session_lock_unavailable")
        with second._slot_lock("shop"):
            assert len(events(captured_logs, "session_lock_unavailable")) == 1


def test_the_lock_leaves_no_account_name_behind(session_store: object) -> None:
    cache_session(session(sid="1"), "shop@one")
    clear_session_cache("shop@one")
    left = [str(path) for path in session_store.sessions.rglob("*")]
    assert left and not any("shop" in Path(path).name for path in left)
    assert cache.list_sessions() == [] and cache.list_incomplete_sessions() == []


# --- separate processes, by the script that checks a real store


def test_separate_processes_lose_nothing() -> None:
    ran = subprocess.run(
        [sys.executable, str(SCRIPT), "--writers", "3"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "ok   3 of 3 changes kept" in ran.stdout
