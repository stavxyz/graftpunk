"""A synthetic recording on myshop.example for the logged-out probe's tests.

One row per rule of :func:`graftpunk.har.probe_select.select`: the rows it
replays and one row for each reason it skips one. Every entry sends the same
logged-in headers, a session cookie, and a bearer token, so a test can check
that none of them is replayed. Every value is invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

from graftpunk.har.digest import DigestSource, RunDigest, digest
from graftpunk.har.parser import HAREntry, parse_har_file

HOST = "https://myshop.example"
SESSION_VALUE = "Zq9XkLmPwR4t7Bv2Hn8Ks3Jd"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1MSIsIm5hbWUiOiJBZGEifQ.c2lnbmF0dXJlLXByb2Jl"
CSRF_VALUE = "c5rfV4lu3Xy9Qw2Er7Ty"
CUSTOM_HEADER = "X-Shop-Client"
USER_AGENT = "Mozilla/5.0 (probe test)"

ME = 0
VIEWER = 1
CART = 2
PRINT = 3
DOWNLOAD = 4
ACCOUNT = 5
ORDERS = 6
CATALOG = 7
PROMO = 8
HANGUP = 9
BIG = 10
EXPORT = 11
ADD_TO_CART = 12
MIXED = 13
WISHLIST = 14
DELETE_ITEM = 15
LOGOUT = 16
SEARCH = 17
TOKEN_CHECK = 18
UNSUBSCRIBE = 19
SESSION_API = 20
GET_MUTATION = 21
SLOW_DOWN = 22
AFTER = 23
PERSISTED_GET = 24

PATHS: dict[int, str] = {
    ME: "/api/me",
    VIEWER: "/graphql",
    CART: "/graphql",
    PRINT: "/print/1",
    DOWNLOAD: "/download/1",
    ACCOUNT: "/account",
    ORDERS: "/orders",
    CATALOG: "/api/catalog",
    PROMO: "/promo",
    HANGUP: "/api/hangup",
    BIG: "/api/big",
    EXPORT: "/api/export",
    ADD_TO_CART: "/graphql",
    MIXED: "/graphql",
    WISHLIST: "/graphql",
    DELETE_ITEM: "/api/cart/items/1",
    LOGOUT: "/logout",
    SEARCH: f"/api/search?session={SESSION_VALUE}",
    TOKEN_CHECK: f"/api/token-check?t={JWT}",
    UNSUBSCRIBE: "/newsletter/unsubscribe",
    SESSION_API: "/api/session",
    GET_MUTATION: "/graphql?query=mutation%20Drop%20%7B%20drop%20%7D",
    SLOW_DOWN: "/api/slow-down",
    AFTER: "/api/after",
    PERSISTED_GET: "/api/graphql?operationName=DeleteAll&extensions="
    + quote(json.dumps({"persistedQuery": {"version": 1, "sha256Hash": "c" * 64}})),
}

# Every recorded body but ME's is at least this long, so the smallest recording,
# and the suggested session check, is GET /api/me.
_MIN_BODY = 100
_DOWNLOAD_SIZE = 50000

_JSON = "application/json"
_HTML = "text/html; charset=utf-8"


def _padded(text: str) -> str:
    """*text* with trailing spaces up to the minimum size; JSON and HTML both
    ignore them."""
    return text + " " * max(0, _MIN_BODY - len(text.encode("utf-8")))


def _request_headers() -> list[dict[str, str]]:
    return [
        {"name": name, "value": value}
        for name, value in (
            ("User-Agent", USER_AGENT),
            ("Accept", "application/json, text/html;q=0.9"),
            ("Accept-Language", "en-US"),
            ("Cookie", f"sid={SESSION_VALUE}; theme=dark"),
            ("Authorization", f"Bearer {JWT}"),
            ("Referer", f"{HOST}/"),
            ("Origin", HOST),
            (CUSTOM_HEADER, "web-7"),
        )
    ]


def _entry(
    method: str,
    index: int,
    body: str,
    *,
    content_type: str = _JSON,
    post_data: object | None = None,
    size: int | None = None,
) -> dict:
    headers = _request_headers()
    request: dict = {
        "method": method,
        "url": f"{HOST}{PATHS[index]}",
        "headers": headers,
        "cookies": [],
        "queryString": [],
    }
    if post_data is not None:
        headers.append({"name": "Content-Type", "value": _JSON})
        request["postData"] = {"mimeType": _JSON, "text": json.dumps(post_data)}
    return {
        "startedDateTime": f"2026-11-27T10:00:{index:02d}.000Z",
        "time": 5,
        "request": request,
        "response": {
            "status": 200,
            "statusText": "OK",
            "headers": [{"name": "Content-Type", "value": content_type}],
            "cookies": [],
            "content": {
                "mimeType": content_type,
                "text": body,
                "size": size if size is not None else len(body.encode("utf-8")),
            },
        },
    }


def _json(method: str, index: int, value: object, *, padded: bool = True) -> dict:
    text = json.dumps(value)
    return _entry(method, index, _padded(text) if padded else text)


def _graphql(index: int, request: dict, response: object) -> dict:
    return _entry("POST", index, _padded(json.dumps(response)), post_data=request)


def _html(index: int, body: str) -> dict:
    return _entry("GET", index, _padded(body), content_type=_HTML)


def entries() -> list[dict]:
    """The recording, in index order."""
    recorded = [
        _json("GET", ME, {"id": "u1", "name": "Ada"}, padded=False),
        _graphql(
            VIEWER,
            {
                "operationName": "Viewer",
                "variables": {},
                "query": "query Viewer { viewer { id } orders { id } }",
            },
            {"data": {"viewer": {"id": "u1"}, "orders": [{"id": "o1"}]}},
        ),
        _graphql(
            CART,
            {"operationName": "Cart", "variables": {}, "query": "query Cart { cart { id } }"},
            {"data": {"cart": {"id": "c1"}}},
        ),
        _json("GET", PRINT, {"invoice": {"id": "i1"}}),
        _entry(
            "GET",
            DOWNLOAD,
            "%PDF-1.4 invoice",
            content_type="application/pdf",
            size=_DOWNLOAD_SIZE,
        ),
        _html(
            ACCOUNT,
            "<html><body><h1>Account</h1>"
            f'<input type="hidden" name="csrf_token" value="{CSRF_VALUE}">'
            "</body></html>",
        ),
        _html(ORDERS, "<html><body><h1>Orders</h1><p>Two orders.</p></body></html>"),
        _json("GET", CATALOG, {"items": [{"sku": "a1"}]}),
        _json("GET", PROMO, {"promo": "spring"}),
        _json("GET", HANGUP, {"ok": True}),
        _json("GET", BIG, {"rows": [{"n": n} for n in range(20)]}),
        _entry("GET", EXPORT, _padded("sku,qty\na1,2\n"), content_type="text/csv"),
        _graphql(
            ADD_TO_CART,
            {
                "operationName": "AddToCart",
                "variables": {},
                "query": "mutation AddToCart { add { id } }",
            },
            {"data": {"add": {"id": "a1"}}},
        ),
        _graphql(
            MIXED,
            {"operationName": "A", "variables": {}, "query": "query A { a } mutation B { b }"},
            {"data": {"a": 1}},
        ),
        _graphql(
            WISHLIST,
            {
                "operationName": "Wishlist",
                "variables": {},
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": "b" * 64}},
            },
            {"data": {"wishlist": []}},
        ),
        _json("DELETE", DELETE_ITEM, {"deleted": True}),
        _json("GET", LOGOUT, {"ok": True}),
        _json("GET", SEARCH, {"results": []}),
        _json("GET", TOKEN_CHECK, {"valid": True}),
        _json("GET", UNSUBSCRIBE, {"ok": True}),
        _json("GET", SESSION_API, {"user": "u1"}),
        _json("GET", GET_MUTATION, {"data": {"drop": True}}),
        _json("GET", SLOW_DOWN, {"ok": True}),
        _json("GET", AFTER, {"ok": True}),
        _json("GET", PERSISTED_GET, {"data": {"deleteAll": True}}),
    ]
    assert len(recorded) == len(PATHS)
    return recorded


def write_probe_run(base: Path, session: str = "myshop", run_id: str = "run-1") -> Path:
    """Write the recording to ``<base>/<session>/<run_id>/network.har`` and return
    that run directory."""
    run_dir = base / session / run_id
    run_dir.mkdir(parents=True)
    har = {"log": {"version": "1.2", "entries": entries()}}
    (run_dir / "network.har").write_text(json.dumps(har), encoding="utf-8")
    return run_dir


def probe_digest(run_dir: Path) -> tuple[RunDigest, list[HAREntry]]:
    """The digest of the run at *run_dir* and its parsed entries."""
    source = DigestSource.from_run_dir(run_dir, session=run_dir.parent.name, run_id=run_dir.name)
    return digest(source), parse_har_file(source.har_path).entries
