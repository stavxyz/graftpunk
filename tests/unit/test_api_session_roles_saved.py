"""An API session that is saved keeps what a browser login captured (#427)."""

import copy
import os
import time

import pytest

from graftpunk.cache import (
    _get_session_storage_backend,
    cache_session,
    load_session,
    load_session_for_api,
    update_session_cookies,
)
from graftpunk.encryption import decrypt_data
from graftpunk.graftpunk_session import GraftpunkSession
from graftpunk.plugins import SitePlugin, cache_login_session
from graftpunk.session_riders import CachedToken
from tests.unit.cli_harness import cacheable_browser_session

ROLES = {
    "navigation": {"User-Agent": "Mozilla/5.0 (Test)", "Accept": "text/html"},
    "xhr": {"User-Agent": "Mozilla/5.0 (Test)", "Accept": "application/json"},
}
ORIGINS = {"navigation": "https://myshop.test", "xhr": "https://api.myshop.test"}


class MyShop(SitePlugin):
    site_name = "myshop"
    session_name = "myshop"
    help_text = "x"
    base_url = "https://myshop.test"


@pytest.fixture(autouse=True, params=["pickle", "record"])
def after_a_browser_login(request, fresh_backend, monkeypatch):  # noqa: ANN001, ANN201
    monkeypatch.setenv("GRAFTPUNK_SESSION_FORMAT", request.param)
    from graftpunk.config import reset_settings

    reset_settings()
    session = cacheable_browser_session()
    session.cookies.set("sid", "old", domain="myshop.test")
    session._gp_header_roles = copy.deepcopy(ROLES)
    session._gp_header_role_origins = dict(ORIGINS)
    session._gp_cached_tokens = {"csrf": CachedToken("csrf", "OLD", time.time(), 3600)}
    cache_session(session, "myshop")
    yield
    reset_settings()


def sign_in_over_http() -> GraftpunkSession:
    api = load_session_for_api("myshop")
    api.cookies.set("sid", "new", domain="myshop.test")
    cache_login_session(MyShop(), api)
    return load_session_for_api("myshop")


def test_the_session_is_stored_in_the_format_asked_for():
    """One that cannot be a record is stored as a pickle instead, without failing."""
    sign_in_over_http()
    encrypted, _ = _get_session_storage_backend().load_session("myshop")
    is_record = decrypt_data(encrypted).startswith(b"{")
    assert is_record is (os.environ["GRAFTPUNK_SESSION_FORMAT"] == "record")


def test_an_http_login_keeps_the_roles_and_their_origins():
    session = sign_in_over_http()
    assert session.cookies.get("sid") == "new"
    assert session._gp_header_roles == ROLES
    assert session._gp_header_role_origins == ORIGINS
    assert session.headers["User-Agent"] == "Mozilla/5.0 (Test)"


def test_what_a_role_holds_of_the_earlier_sign_in_is_not_kept():
    """The next login can be another account's."""
    api = load_session_for_api("myshop")
    api._gp_header_roles["xhr"] |= {
        "authorization": "Bearer ALICE",
        "X-XSRF-TOKEN": "alice",
        "X-Shop-Session": "alice",
        "sec-ch-ua": '"Chrome"',
        "Sec-Fetch-Mode": "cors",
        "Device-Memory": "8",
    }
    api._gp_header_roles["api"] = {"X-Shop-Session": "alice"}
    api._gp_header_role_origins["api"] = "https://api.myshop.test"
    cache_login_session(MyShop(), api, name="myshop@bob")
    stored = load_session_for_api("myshop@bob")
    assert stored._gp_header_roles == {
        "navigation": ROLES["navigation"],
        "xhr": ROLES["xhr"]
        | {"sec-ch-ua": '"Chrome"', "Sec-Fetch-Mode": "cors", "Device-Memory": "8"},
    }
    assert stored._gp_header_role_origins == ORIGINS


def test_a_token_from_before_the_login_is_not_kept():
    assert not getattr(sign_in_over_http(), "_gp_cached_tokens", None)


def test_the_roles_survive_a_write_back_and_a_second_login():
    api = sign_in_over_http()
    api.cookies.set("extra", "1", domain="myshop.test")
    update_session_cookies(api, "myshop")
    again = sign_in_over_http()
    assert again.cookies.get("extra") == "1"
    assert again._gp_header_roles == ROLES


def test_load_session_returns_the_roles_too():
    sign_in_over_http()
    session = load_session("myshop")
    assert isinstance(session, GraftpunkSession)
    assert session.headers_for("xhr") == ROLES["xhr"]


def test_a_declared_role_is_not_stored_as_a_captured_one():
    api = load_session_for_api("myshop")
    api.merge_header_roles({"xhr": {"X-Declared": "1"}, "custom": {"X-Declared": "2"}})
    cache_login_session(MyShop(), api)
    stored = load_session_for_api("myshop")
    assert stored._gp_header_roles == {"navigation": ROLES["navigation"]}
    assert stored._gp_header_role_origins == {"navigation": ORIGINS["navigation"]}


def test_saving_changes_nothing_on_the_session_in_hand():
    api = load_session_for_api("myshop")
    cache_login_session(MyShop(), api)
    assert api._gp_header_roles == ROLES
    assert "csrf" in api._gp_cached_tokens
