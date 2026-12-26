"""The names moved into har/model.py and har/paths.py, and the scope predicates."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from graftpunk.har.digest import DigestSource, RunDigest, digest, in_primary_scope
from graftpunk.har.model import SHAPE_MAX_KEYS, ShapeNode, shape_of
from graftpunk.har.paths import authority_problem, host_in_scope, is_auth_path, is_logout_path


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


def _digest_of(tmp_path: Path, url: str) -> RunDigest:
    har = tmp_path / "one.har"
    har.write_text(
        json.dumps({"log": {"version": "1.2", "entries": [_entry(url)]}}), encoding="utf-8"
    )
    return digest(DigestSource.from_har(har))


def test_an_ip_primary_host_is_in_scope_port_and_all(tmp_path: Path) -> None:
    """Another port on an IP is another service, so the scope is exactly the
    recorded host and port, and the bare IP is out when a port was recorded."""
    d = _digest_of(tmp_path, "http://127.0.0.1:8000/a")
    assert d.primary_host == "127.0.0.1:8000"
    assert in_primary_scope(d, "127.0.0.1:8000") is True
    assert in_primary_scope(d, "127.0.0.1") is False
    assert in_primary_scope(d, "127.0.0.1:9000") is False
    assert in_primary_scope(d, "10.0.0.1") is False


@pytest.mark.parametrize(
    ("base", "host"),
    [
        ("https://myshop.example", "myshop.example"),
        ("https://shop.myshop.example:8443", "shop.myshop.example:8443"),
        ("http://127.0.0.1", "127.0.0.1"),
        ("http://192.168.1.10:8443", "192.168.1.10:8443"),
        ("http://[::1]:8000", "[::1]:8000"),
        ("http://localhost:8000", "localhost:8000"),
    ],
)
def test_every_primary_host_is_in_its_own_scope(tmp_path: Path, base: str, host: str) -> None:
    d = _digest_of(tmp_path, f"{base}/a")
    assert d.primary_host == host
    assert in_primary_scope(d, d.primary_host) is True


def test_a_host_is_in_scope_in_its_unicode_and_its_idna_spelling() -> None:
    for host in ("api.b\u00fccher.example:8443", "api.xn--bcher-kva.example"):
        for root in ("b\u00fccher.example", "xn--bcher-kva.example"):
            assert host_in_scope(host, root) is True
    assert host_in_scope("bucher.example", "b\u00fccher.example") is False


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("https://b\u00fccher.example/x", None),
        ("https://b\u00fccher.example:8443/x", None),
        ("https://ada@b\u00fccher.example/x", "userinfo"),
        ("https://elsewhere.example\\@b\u00fccher.example/x", "host_mismatch"),
        ("https://\u2603\u2603.b\u00fccher.example/x", "host_mismatch"),
    ],
)
def test_authority_problem_reads_a_unicode_host_in_its_idna_form(
    url: str, problem: str | None
) -> None:
    assert authority_problem(url) == problem
