"""The names moved into har/model.py and har/paths.py, and the scope predicates."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from graftpunk.har.digest import DigestSource, digest, in_primary_scope
from graftpunk.har.model import SHAPE_MAX_KEYS, ShapeNode, shape_of
from graftpunk.har.paths import host_in_scope, is_auth_path, is_logout_path


def test_the_moved_names_are_the_same_objects_through_the_digest() -> None:
    digest_module = importlib.import_module("graftpunk.har.digest")
    model = importlib.import_module("graftpunk.har.model")

    assert digest_module.ShapeNode is model.ShapeNode
    assert digest_module.endpoint_key is model.endpoint_key
    assert digest_module.OMIT_EMPTY == model.OMIT_EMPTY == "omit_empty"
    assert digest_module.INTERNAL == model.INTERNAL == "internal"


def test_shape_of_keeps_its_caps() -> None:
    deep = shape_of({"a": {"b": {"c": {"d": 1}}}})
    assert deep.children is not None
    assert deep.children["a"].children is not None
    assert deep.children["a"].children["b"].children is not None
    assert deep.children["a"].children["b"].children["c"] == ShapeNode(
        kind="object", truncated=True
    )
    wide = shape_of({f"k{i}": i for i in range(SHAPE_MAX_KEYS + 2)})
    assert wide.children is not None
    assert len(wide.children) == SHAPE_MAX_KEYS


@pytest.mark.parametrize(
    ("path", "auth", "logout"),
    [
        ("/login", True, False),
        ("/sso/start", True, False),
        ("/api/session", True, False),
        ("/api/tokens/list", False, False),
        ("/account", False, False),
        ("/logout", False, True),
        ("/sign-out/now", False, True),
        ("/LogOff", False, True),
    ],
)
def test_the_auth_and_logout_predicates(path: str, auth: bool, logout: bool) -> None:
    assert is_auth_path(path) is auth
    assert is_logout_path(path) is logout


def _entry(url: str) -> dict[str, Any]:
    return {
        "startedDateTime": "2026-01-01T00:00:00.000Z",
        "time": 1,
        "request": {
            "method": "GET",
            "url": url,
            "httpVersion": "HTTP/1.1",
            "headers": [],
            "queryString": [],
            "cookies": [],
            "headersSize": -1,
            "bodySize": 0,
        },
        "response": {
            "status": 200,
            "statusText": "OK",
            "httpVersion": "HTTP/1.1",
            "headers": [],
            "cookies": [],
            "content": {"size": 2, "mimeType": "application/json", "text": "{}"},
            "redirectURL": "",
            "headersSize": -1,
            "bodySize": 2,
        },
        "cache": {},
        "timings": {"send": 0, "wait": 1, "receive": 0},
    }


def test_in_primary_scope_ignores_all_hosts(tmp_path: Path) -> None:
    urls = [
        "https://myshop.example/a",
        "https://myshop.example/b",
        "https://api.myshop.example/c",
        "https://cdn.other.example/d",
    ]
    har = tmp_path / "t.har"
    har.write_text(
        json.dumps({"log": {"version": "1.2", "entries": [_entry(u) for u in urls]}}),
        encoding="utf-8",
    )
    for all_hosts in (False, True):
        d = digest(DigestSource.from_har(har), all_hosts=all_hosts)
        assert in_primary_scope(d, "api.myshop.example") is True
        assert in_primary_scope(d, "api.myshop.example:8443") is True
        assert in_primary_scope(d, "cdn.other.example") is False
    assert host_in_scope("api.myshop.example:8443", "myshop.example") is True


def test_in_primary_scope_compares_an_ip_primary_host_by_name_not_port(tmp_path: Path) -> None:
    """The scope root drops the primary host's port, so the bare IP is in scope and
    the same IP on another port is not: the cookie rule strips the port first, which
    is why ``same-ipv4-other-port`` treats that host as the site's own."""
    har = tmp_path / "ip.har"
    har.write_text(
        json.dumps({"log": {"version": "1.2", "entries": [_entry("http://127.0.0.1:8000/a")]}}),
        encoding="utf-8",
    )
    d = digest(DigestSource.from_har(har))
    assert d.primary_host == "127.0.0.1:8000"
    assert in_primary_scope(d, "127.0.0.1") is True
    assert in_primary_scope(d, "127.0.0.1:9000") is False
    assert in_primary_scope(d, "10.0.0.1") is False
