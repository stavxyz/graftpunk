---
type: plan
validated:
  sha: 04b6091b7faafb0673d1becffef3ff48d327b556
  date: 2026-12-20T04:48:47Z
  reviewers: [fact-check, solid-hygiene]
  base_current: true
  behind_default: 0
  findings:
    critical: 2
    important: 1
    medium: 7
    low: 6
    nitpick: 0
  net_negative_raised: 0
  net_negative_addressed: 0
  net_negative_remaining: 0
---

# Logged-out answers per endpoint (`gp observe probe`): implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `gp observe probe [SESSION] [RUN_ID]` replays the safe requests of a recorded run without the session, writes `logged-out.json` into the run, and the digest and `gp plugin new` report what each endpoint answers logged out.

**Architecture:** The pure parts live in `har/`: `har/model.py` (moved shared names), `har/logged_out.py` (a leaf: vocabulary, classifier, ranking, file format), and `har/probe_select.py` (selection, above the digest). The network and the file write live in `observe/probe.py`. The CLI command only wires them together. The digest reads the file through `har/logged_out.py`; the report, the scaffold, and the probe command print what `RunDigest` carries.

**Tech Stack:** Python 3.11 to 3.14, requests (with brotli), Typer, pytest with xdist, uv, ruff, ty 0.0.75.

**Spec:** `docs/superpowers/specs/2026-11-27-logged-out-probe-design.md`. Read it whole first; this plan names files, signatures, and tests and does not restate the spec's reasoning. Paths below are under `src/graftpunk/` unless they start with `tests/`, `docs/`, `skills/`, or a dot.

## Global Constraints

- No module in `har/` holds an `import` or `from` statement naming `graftpunk.observe` (Task 1 adds the AST test).
- `har/logged_out.py` imports from graftpunk only `graftpunk.har.model`, `graftpunk.har.paths`, `graftpunk.har.documents`, and `graftpunk.contracts`. `har/digest.py` imports `har/logged_out.py`, never the reverse. `har/probe_select.py` imports `har/digest.py`, `har/graphql.py`, `har/logged_out.py`, `har/naming.py`, `har/paths.py`, and `har/parser.py`, and nothing from `observe/`.
- `har/digest.py` keeps re-exporting `ShapeNode`, `endpoint_key`, `OMIT_EMPTY`, and `INTERNAL` with a comment saying they are kept for compatibility; no existing `src/` import of those four changes.
- A run without `logged-out.json` renders byte for byte as before in markdown, `--json`, and `--endpoints-json` (Task 1's golden file pins it; every later task keeps it green).
- No schema number is written as a literal outside `contracts.py` (`tests/unit/test_contracts.py::test_contracts_is_the_only_module_that_declares_a_schema_number`). The writer reads `current_schema("logged_out")`.
- `observe/probe.py`'s `send` is the only code that touches the network. Every test that sends mounts the refusing adapter of Task 6 on `http://` and `https://`, so nothing leaves the machine.
- Values from the spec: `--limit` default 50, `--delay` default 1.0 seconds, timeout 10 seconds, at most 5 redirects followed, body read stops at 256 KiB (262144 bytes), `Accept-Encoding: gzip, deflate, br`, `LOGGED_OUT_SCHEMA = 1`, the file name `logged-out.json`, mode 0600 through `write_private_file`.
- Never sent: a recorded `Cookie`, `Authorization`, `Proxy-Authorization`, `Referer`, `Origin`, or any header of the row's custom header set. Sent: the recorded `User-Agent`, `Accept`, `Accept-Language`; `Accept-Encoding: gzip, deflate, br`; `Content-Type: application/json` on a GraphQL POST.
- Public repo: placeholder hosts only (`myshop.example`, `elsewhere.example`), no real site, plugin, company, or account names. No em or en dashes anywhere, code comments and docs included.
- Commit subjects start with `feat:`, `test:`, `docs:`, `refactor:`, or `fix:`; no attribution trailer of any kind. One commit per task.
- Gate, green after the last edit of every task (run from the worktree root):
  - `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4` (the whole suite; per-step runs name paths)
  - `uvx ruff check .` and `uvx ruff format --check .`
  - `uvx ty@0.0.75 check src/`
- Before any git command, `git rev-parse --show-toplevel` must end with `plugin-tooling`.

## Rulings

Decisions this plan makes where the spec left a choice or where the code forced one.

1. **`shape_of` moves to `har/model.py` with `ShapeNode`.** `same_as_logged_in` compares the logged-out body's `ShapeNode` with the recording's, and the leaf `har/logged_out.py` may not import `har/digest.py`, where `_shape_of` lives. `har/digest.py` imports `shape_of` and the two caps from `har/model.py`; `tests/unit/test_har_digest.py` imports `SHAPE_MAX_DEPTH` and `SHAPE_MAX_KEYS` from `har/model.py` in place of the private `_SHAPE_MAX_*` names.
2. **An off-scope redirect is a `ProbeResponse` with `offsite_host` set, not a `NotProbed`.** The spec's `send` bullet calls it `NotProbed`, but the class list keeps `redirect_offsite` with the target host, which only `classify` can produce. `send` stops at that hop without requesting it.
3. **`--limit` is applied by `select`, `--delay` by `send`.** `select(..., *, limit=50)` lists rows past the limit as skips with reason `over_limit`, so `--dry-run` and the prompt print the true count. `send(..., delay=1.0, sleep=time.sleep)`.
4. **The file's top-level facts come from the outcomes, reduced first.** `run_facts(outcomes) -> RunFacts(headers_sent: tuple[str, ...], proxy_used: bool)` in `har/logged_out.py` reduces the outcomes to the two facts the file holds, and `to_json(entries, facts)` and `write_logged_out(run_dir, entries, facts)` take that value, so no response body reaches the code that writes the file. They need it because the header names sent and whether a proxy was used are facts of the responses, not of the entries.
5. **`classify` takes `ProbeResponse | NotProbed`.** One function builds every entry, skipped and not-probed included; the command passes `NotProbed(skip.reason)` for a plan skip.
6. **`summarize(logged_out, *, unjoined=0)`.** The digest is the only code that reads `logged-out.json` for display: it passes the count `join` could not place, and `describe_summary` words it, so that warning has the same owner as every other summary line. `gp plugin new` and the probe command print the summary the digest built (`RunDigest.logged_out_summary`) and never call `read_logged_out` or `summarize` themselves.
7. **`secret_values(digest, har)` takes `har` as the parsed entries** (`Sequence[HAREntry]`, what `flagged_values_of` reads) and reads the raw HAR itself with `read_run_har(digest.source.har_path.parent)` for `recorded_values`. `recorded_values` is always called, with the token candidate names (possibly none), so an unreadable run always stops the probe.
8. **`empty_data` walks the frontier.** A path is compared only while both sides are objects and depth is under 3; the parent `data` object that is non-empty on both sides is descended into, not counted as "a path still holding a value". The algorithm is in Task 3.
9. **Emptied paths are stored as names only, with `emptied_count` beside them.** The file does not keep whether a path was null, `[]`, `{}`, or missing, so a line reads `empty_data (data.viewer, data.orders)` rather than the spec's `(data.viewer null)`. `emptied_count` counts every emptied path, printable or not, and is what the ranking compares.
10. **Selection lists family rows nowhere** (their recording is a member row's) and lists a row with no fixture recording as a skip with reason `no_recording`. `join` matches family rows to nothing.
11. **A malformed `logged-out.json` is `Ignored` too**, with its own line, as the newer-schema case is. The digest and `gp plugin new` never raise on the file.
12. **A failed request (connection error, timeout, bad encoding) is `NotProbed("request_failed")`** and the run goes on.
13. **Scaffold comments beyond the spec's table.** A `rejected` entry gets the "no check needed" note on a `request_text` stub too (status decides there); `login_page` of either signal on a `request_text` stub, and `html_for_non_html` on a `request_json` stub, get a `GP-FILL`. The `empty_data` example check is `if not body["data"]["viewer"]:` instead of `is None`, because an emptied path can be `[]` or `{}`.
14. **A declined prompt exits 1** (`typer.confirm(..., abort=True)`); a plan with no requests writes the file of skips without asking.
15. **`RunDigest` carries the summary** as `logged_out_summary` (`OMIT_EMPTY`, so `--json` shows it on a probed run) and the `Ignored` as `logged_out_ignored` (`INTERNAL`). The probe command prints `Written: <path>` after the file is written (`digest --output` prints `Digest written: <path>`).
16. **The dataclass field is `probe_class`**; the file and the projection spell it `class`, and `--json`, which serializes the dataclass by reflection, spells it `probe_class`. The `endpoints_projection` docstring and the guide's probe subsection both say so in one sentence, so a reader moving between the two outputs is told.

> **Design note (2026-12-19):** after the second plan review, `har/probe_select.py`'s import list is enforced by a layering test; `runtime_raises` is the one owner of which exception each call raises, reading status and media-type predicates that `SiteRequests` shares from `har/documents.py`, and the runtime pin covers every class a stub note claims; `to_json` builds the whole file document; `send` keeps the run loop and `_fetch` one item; and the new sidecar follows `page_source`'s containment rule. `har/logged_out.py` stays one module, with the file format and the domain as the seam to split along if it grows.

> **Design note (2026-12-09):** after the plan review, the digest is the only reader of `logged-out.json` for display (Ruling 6, Task 10); `entries_from` and `run_facts` in `har/logged_out.py` own building a run's entries and its two file-level facts, so the command and `run_probe` share them and no body reaches the writer; `runtime_catches` takes the call kind and is pinned to both `SiteRequests.json` and `SiteRequests.text`; `ProbePlan` carries a plain `scope_root`; `LoggedOutEntry` checks its own rules and raises `ValueError`; and `ProbeOutcome` is declared once, in `har/logged_out.py`.

## Shared test helpers

Created by the task named; later tasks use them by these names.

- `tests/unit/probe_har.py` (Task 5). `SESSION_VALUE = "Zq9XkLmPwR4t7Bv2Hn8Ks3Jd"`; `JWT` (a three-part `eyJ...` token); `CUSTOM_HEADER = "X-Shop-Client"`; index constants `ME = 0, VIEWER = 1, CART = 2, PRINT = 3, DOWNLOAD = 4, ACCOUNT = 5, ORDERS = 6, CATALOG = 7, PROMO = 8, HANGUP = 9, BIG = 10, EXPORT = 11, ADD_TO_CART = 12, MIXED = 13, WISHLIST = 14, DELETE_ITEM = 15, LOGOUT = 16, SEARCH = 17, TOKEN_CHECK = 18, UNSUBSCRIBE = 19, SESSION_API = 20, GET_MUTATION = 21, SLOW_DOWN = 22, AFTER = 23`; `CSRF_VALUE = "c5rfV4lu3Xy9Qw2Er7Ty"` (a hidden input `csrf_token` on `ACCOUNT`'s recorded page, so the digest has a token candidate); `PATHS: dict[int, str]` (index to recorded path and query); `write_probe_run(base: Path, session: str = "myshop", run_id: str = "run-1") -> Path` (writes `<base>/<session>/<run_id>/network.har` and returns that run directory); `probe_digest(run_dir: Path) -> tuple[RunDigest, list[HAREntry]]`. Every entry is `https://myshop.example`, sends `User-Agent: Mozilla/5.0 (probe test)`, `Accept`, `Accept-Language: en-US`, `Cookie: sid=<SESSION_VALUE>; theme=dark`, `Authorization: Bearer <JWT>`, `Referer`, `Origin`, and `X-Shop-Client: web-7`. Recorded answers: `ME` JSON `{"id": "u1", "name": "Ada"}`; `VIEWER` `query Viewer { viewer { id } orders { id } }` answered `{"data": {"viewer": {"id": "u1"}, "orders": [{"id": "o1"}]}}`; `CART` `query Cart { cart { id } }` answered `{"data": {"cart": {"id": "c1"}}}`; `PRINT` JSON `{"invoice": {"id": "i1"}}`; `DOWNLOAD` `application/pdf`; `ACCOUNT` and `ORDERS` HTML with no form; `CATALOG` `{"items": [{"sku": "a1"}]}`; `PROMO`, `HANGUP`, `SLOW_DOWN`, `AFTER` JSON; `BIG` JSON; `EXPORT` `text/csv`. `ME`'s recorded body is the smallest; every other recorded body is at least 100 bytes (`DOWNLOAD` records `body_size` 50000), so the suggested check is `GET /api/me`. `ADD_TO_CART` `mutation AddToCart { add { id } }`; `MIXED` `query A { a } mutation B { b }` with `operationName` `A`; `WISHLIST` `operationName` `Wishlist` with `extensions.persistedQuery.sha256Hash` and no `query`; `DELETE_ITEM` `DELETE /api/cart/items/1`; `LOGOUT` `/logout`; `SEARCH` `/api/search?session=<SESSION_VALUE>`; `TOKEN_CHECK` `/api/token-check?t=<JWT>`; `UNSUBSCRIBE` `/newsletter/unsubscribe`; `SESSION_API` `/api/session`; `GET_MUTATION` `GET /graphql?query=mutation%20Drop%20%7B%20drop%20%7D`.
- `tests/unit/probe_site.py` (Task 6), imported into `tests/unit/conftest.py` beside `site`. `Received(method: str, path: str, headers: list[tuple[str, str]], body: bytes)`; `ProbeSite(base_url: str, received: list[Received], proxies_seen: list[dict[str, str]])` with `session() -> requests.Session` (mounts `_ToLocal` on `https://myshop.example` and `_Refuse` on `http://` and `https://`); fixture `probe_site(monkeypatch)`, which first clears the eight proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` and their lowercase spellings) with `monkeypatch.delenv(name, raising=False)`, so every test that uses it starts from a clean proxy environment and sets its own. `_ToLocal(HTTPAdapter).send` records `kwargs["proxies"]` into `proxies_seen`, sends a copy of the request with `https://myshop.example` replaced by the local base and `proxies={}`, then sets the response's `url` and `request` back to the original. `_Refuse.send` raises `AssertionError(f"left the machine: {request.url}")`. Routes (logged-out answers): `/api/me` 401 JSON with `Set-Cookie: sid=fresh; Path=/`; `POST /graphql` answering a body naming `Viewer` with `{"data": {"viewer": null, "orders": []}}` and one naming `Cart` with `{"errors": [{"message": "login required"}], "data": null}`; `/print/1` 200 HTML `<html><body>Print preview</body></html>`; `/download/1` 403 HTML; `/account` 302 to `/login`; `/login` 200 HTML with a form holding `<input type="password" name="pw">`; `/orders` 302 to `/sso/start`; `/sso/start` 200 HTML with no form; `/api/catalog` 200 `{"items": [{"sku": "b2"}]}`; `/promo` 302 to `https://elsewhere.example/landing?ref=promo`; `/api/hangup` closes the connection without answering; `/api/big` 200 `application/json` of 300 KiB; `/api/export` 200 HTML `<html><body>Session ended</body></html>`; `/api/slow-down` 429 with `Retry-After: 30`; `/api/after` 200 JSON; `/loop` 302 to `/loop`. Every request is appended to `received` before it is answered.
- `run_probe(run_dir: Path, site: ProbeSite, *, delay: float = 0.0) -> ProbeRun` in `tests/unit/probe_site.py` (Task 6): `ProbeRun(plan: ProbePlan, outcomes: list[ProbeOutcome], entries: tuple[LoggedOutEntry, ...])`, built by `probe_digest`, `plan_for(digest, har, limit=50)`, `send(plan, session_factory=site.session, delay=delay)`, and `finish(plan, outcomes)`. `plan_for` (`devtools/probe_secrets.py`, Task 5) is `secret_values` then `select`, the one owner of building a plan from a run; `finish(plan, outcomes) -> tuple[tuple[LoggedOutEntry, ...], RunFacts]` (`observe/probe.py`, Task 6) is the skip tuples, the pairing of items with outcomes, `entries_from`, and `run_facts` (Task 3), the one owner of that step. The command calls the same two; the command and `run_probe` differ only in the prompt and the session factory.

## Review Focus

Inputs the spec is silent on that a user will hit. Each has a test in the task named.

1. A `logged-out.json` that is not JSON, is cut short, or holds an entry with an unknown class (hand-edited, or a write interrupted): the digest prints one `Ignored` line and renders the run as unprobed; nothing raises. (Tasks 7, 8)
2. A request that fails on the wire (connection closed, timeout, a body that does not decode): its entry is `not_probed: request_failed` and the run continues to the next request. (Task 6)
3. A run where no row is replayable: no prompt, no request, the file is written with every skip, and the summary says no check was found. (Task 9)
4. A logged-out body over 256 KiB: the read stops at 262144 bytes, the class is `other`, and nothing raises on the cut JSON. (Task 6)
5. Probing a run a second time: the new file replaces the old one, stays 0600, and the digest reads the new entries. (Task 9)

---

### Task 1: Pure moves: `har/model.py`, path predicates, `in_primary_scope`, and the unprobed golden

**Files:**
- Create: `src/graftpunk/har/model.py`
- Modify: `src/graftpunk/har/digest.py` (lines 163-170 `INTERNAL`/`OMIT_EMPTY`, 180-181 caps, 238-261 auth and logout patterns, 332-350 `ShapeNode`, 531-537 `endpoint_key`, 1366-1397 `_shape_of`, the two `_shape_of` call sites at 1429 and 1445, 2819 and 4223 regex uses, 4962-4995 `_out_of_scope_cookies`)
- Modify: `src/graftpunk/har/paths.py` (append the predicates)
- Modify: `tests/unit/test_har_digest.py:30-31` (`    _SHAPE_MAX_DEPTH,`), to import the caps from `har/model.py`; and `tests/unit/test_har_digest.py:42` (`    _in_scope,`) with its uses at 5200 and 9152, to import and call `host_in_scope` from `graftpunk.har.paths`. In `har/digest.py`, `_in_scope` at 3959 and 4994 becomes `host_in_scope`.
- Create: `tests/unit/test_har_model.py`, `tests/unit/test_har_layering.py`, `tests/unit/test_digest_unprobed_golden.py`, `tests/fixtures/digest_without_logged_out.json`
- Modify: `tests/fixtures/README.md` (one entry for the golden)

**Interfaces:**
- Produces in `har/model.py`: `INTERNAL = "internal"`, `OMIT_EMPTY = "omit_empty"`, `SHAPE_MAX_DEPTH: Final = 3`, `SHAPE_MAX_KEYS: Final = 12`, `ShapeNode` (moved unchanged), `shape_of(value: Any, depth: int = 0) -> ShapeNode` (moved `_shape_of` with `_ID_KEY`), `endpoint_key(method: str, template: str, operation: str = "") -> str` (moved; imports `ANONYMOUS_OPERATION` from `har/graphql.py`), and `@dataclass(frozen=True) class RowRef: position: int; fixture_entry_index: int | None; key: str`.
- Produces in `har/paths.py`: `is_auth_path(path: str) -> bool` and `is_logout_path(path: str) -> bool`, with the pattern lists moved as private names.
- Produces in `har/digest.py`: `in_primary_scope(d: RunDigest, host: str) -> bool`, returning `host_in_scope(host, primary_scope_root(d))`; `primary_scope_root(d: RunDigest) -> str` is `_scope_root(_host_name(d.primary_host))`, and `host_in_scope(host: str, scope_root: str) -> bool` moves to `har/paths.py`, beside `bare_host` and `normal_host`, as the body of today's `_in_scope` (`digest.py:831-842` (`def _in_scope(`)), moved with `_host_name` (renamed `scope_host`) and `_ip_literal`, which needs `from graftpunk.public_suffix import is_ip_address` in `har/paths.py` (`public_suffix.py` imports nothing from graftpunk, so there is no cycle); `har/digest.py`'s `_scope_root` calls both from `har/paths.py`; `_out_of_scope_cookies` calls `in_primary_scope`. Added to `__all__`.
- Produces: `tests/unit/test_digest_unprobed_golden.py::write_golden() -> None` and `outputs() -> dict[str, dict[str, str]]`.

- [ ] **Step 1: Write the golden generator and test, and generate the golden on the unmodified tree.**

```python
# tests/unit/test_digest_unprobed_golden.py
from tests.unit.guide_harness import REPO_ROOT

_GOLDEN = REPO_ROOT / "tests" / "fixtures" / "digest_without_logged_out.json"

def outputs() -> dict[str, dict[str, str]]:
    """The three renderings of tests/fixtures/sample.har as a bare HAR and as a run
    directory, with relative paths so the file holds no machine path."""
    # bare: chdir(REPO_ROOT), DigestSource.from_har(Path("tests/fixtures/sample.har"))
    # run: copy sample.har to <tmp>/myshop/run-1/network.har, chdir(<tmp>),
    #      DigestSource.from_run_dir(Path("myshop/run-1"), session="myshop", run_id="run-1")
    # each: {"markdown": render_markdown(d), "json": render_json(d), "endpoints_json": render_endpoints_json(d)}

def write_golden() -> None:
    _GOLDEN.write_text(json.dumps(outputs(), indent=2, sort_keys=True) + "\n", encoding="utf-8")

def test_a_run_without_logged_out_renders_as_before() -> None:
    assert outputs() == json.loads(_GOLDEN.read_text(encoding="utf-8"))
```

`outputs()` restores the working directory in a `finally` and uses `tempfile.TemporaryDirectory`, since `write_golden` runs outside pytest.

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras python -c "from tests.unit.test_digest_unprobed_golden import write_golden; write_golden()"`
Expected: `tests/fixtures/digest_without_logged_out.json` exists and `git diff --stat -- src` prints nothing.

- [ ] **Step 2: Write the failing tests for the moves.**

```python
# tests/unit/test_har_model.py
def test_the_moved_names_are_the_same_objects_through_the_digest() -> None:
    from graftpunk.har import digest, model
    assert digest.ShapeNode is model.ShapeNode
    assert digest.endpoint_key is model.endpoint_key
    assert digest.OMIT_EMPTY == model.OMIT_EMPTY == "omit_empty"
    assert digest.INTERNAL == model.INTERNAL == "internal"

def test_shape_of_keeps_its_caps() -> None:
    assert shape_of({"a": {"b": {"c": {"d": 1}}}}).children["a"].children["b"].children["c"] == ShapeNode(kind="object", truncated=True)
    assert len(shape_of({f"k{i}": i for i in range(SHAPE_MAX_KEYS + 2)}).children) == SHAPE_MAX_KEYS

@pytest.mark.parametrize(("path", "auth", "logout"), [
    ("/login", True, False), ("/sso/start", True, False), ("/api/session", True, False),
    ("/api/tokens/list", False, False), ("/account", False, False),
    ("/logout", False, True), ("/sign-out/now", False, True), ("/LogOff", False, True),
])
def test_the_auth_and_logout_predicates(path: str, auth: bool, logout: bool) -> None:
    assert is_auth_path(path) is auth
    assert is_logout_path(path) is logout

def test_in_primary_scope_ignores_all_hosts(tmp_path: Path) -> None:
    # a HAR with entries on myshop.example, api.myshop.example and cdn.other.example
    for all_hosts in (False, True):
        d = digest(DigestSource.from_har(har), all_hosts=all_hosts)
        assert in_primary_scope(d, "api.myshop.example") is True
        assert in_primary_scope(d, "api.myshop.example:8443") is True
        assert in_primary_scope(d, "cdn.other.example") is False
    assert host_in_scope("api.myshop.example:8443", "myshop.example") is True
```

```python
# tests/unit/test_har_layering.py
_HAR = Path(graftpunk.har.__file__).parent

def _imported(path: Path) -> set[str]:
    """Every module an import or from statement in *path* names (ast)."""

def test_no_har_module_imports_observe() -> None:
    offenders = {
        f"{path.name}: {name}"
        for path in sorted(_HAR.glob("*.py"))
        for name in _imported(path)
        if name == "graftpunk.observe" or name.startswith("graftpunk.observe.")
    }
    assert offenders == set()
```

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_har_model.py tests/unit/test_har_layering.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'graftpunk.har.model'`; the layering test passes.

- [ ] **Step 3: Make the moves.** Create `har/model.py` with the names under Interfaces. In `har/digest.py` replace the moved definitions with `from graftpunk.har.model import INTERNAL, OMIT_EMPTY, ShapeNode, endpoint_key` under a comment `# Moved to graftpunk.har.model; re-exported here for the code that imports them from the digest.`, plus `from graftpunk.har.model import RowRef, SHAPE_MAX_DEPTH, shape_of` as needed, call `shape_of` at the two sites, and call `is_auth_path` and `is_logout_path` at lines 4223 and 2819. Move `_in_scope` (as `host_in_scope`), `_host_name` (as `scope_host`), and `_ip_literal` to `har/paths.py` with `from graftpunk.public_suffix import is_ip_address`; add `primary_scope_root` and `in_primary_scope` to `har/digest.py` and its `__all__`. Change the test import of `_SHAPE_MAX_DEPTH, _SHAPE_MAX_KEYS` to `SHAPE_MAX_DEPTH, SHAPE_MAX_KEYS` from `graftpunk.har.model` and rename the four uses; change `tests/unit/test_har_digest.py:42` (`_in_scope`) and its uses at 5200 and 9152 to `host_in_scope` from `graftpunk.har.paths`.

- [ ] **Step 4: Run the moved-code tests, the golden, and the existing digest suites.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_har_model.py tests/unit/test_har_layering.py tests/unit/test_digest_unprobed_golden.py tests/unit/test_har_digest.py tests/unit/test_har_report.py tests/unit/test_digest_families.py tests/unit/test_digest_inline_json.py tests/unit/test_digest_after_read.py`
Expected: PASS. Then the full gate.

- [ ] **Step 5: Commit.**

```bash
git add src/graftpunk/har/model.py src/graftpunk/har/digest.py src/graftpunk/har/paths.py tests/unit/test_har_model.py tests/unit/test_har_layering.py tests/unit/test_digest_unprobed_golden.py tests/unit/test_har_digest.py tests/fixtures/digest_without_logged_out.json tests/fixtures/README.md
git commit -m "refactor: move ShapeNode, endpoint_key and the field markers into har/model.py and make the auth, logout and scope predicates public"
```

### Task 2: Every definition of a GraphQL document

**Files:**
- Modify: `src/graftpunk/har/graphql.py:500-524` (`def document_operation(`), and its `__all__`
- Test: `tests/unit/test_graphql_operations.py`

**Interfaces:**
- Produces: `UNPARSED: Final = "unparsed"` and `document_definitions(document: str) -> tuple[tuple[str, str], ...] | Literal["unparsed"]`: `(name, kind)` for every definition in document order, kind one of `query`, `mutation`, `subscription`, `fragment`, name gated as `document_operation` gates it (`ANONYMOUS_OPERATION` when it has none or fails the gate); `UNPARSED` when `_parsed(document)` is None.
- Changes nothing observable: `document_operation(document)` returns the first non-fragment pair of `document_definitions`, or None for `UNPARSED` or a document of fragments only. `operation_kind` is unchanged (it still answers `query` for a document that does not parse).

- [ ] **Step 1: Write the failing tests.**

```python
class TestDocumentDefinitions:
    def test_every_definition_in_order(self) -> None:
        doc = "fragment F on T { a } query A { ...F } mutation B { b }"
        assert document_definitions(doc) == (("F", "fragment"), ("A", "query"), ("B", "mutation"))

    def test_the_shorthand_is_an_anonymous_query(self) -> None:
        assert document_definitions("{ viewer { id } }") == ((ANONYMOUS_OPERATION, "query"),)

    @pytest.mark.parametrize("text", ["red shoes", "{}", "query {"])
    def test_a_document_that_does_not_parse_is_unparsed(self, text: str) -> None:
        assert document_definitions(text) == UNPARSED
        assert operation_kind(text) == "query"

    def test_document_operation_is_the_first_operation_of_the_definitions(self) -> None:
        for doc in (graphql_har.ORDERS_DOCUMENT, graphql_har.ADD_TO_CART_DOCUMENT, "fragment F on T { a } mutation M { ...F }"):
            first = next(d for d in document_definitions(doc) if d[1] != "fragment")
            assert document_operation(doc) == first
```

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_graphql_operations.py`
Expected: FAIL with `ImportError: cannot import name 'document_definitions'`.

- [ ] **Step 2: Implement `document_definitions` and rewrite `document_operation` over it** (one parser read through `_parsed`).

- [ ] **Step 3: Run the GraphQL suites, the har-facts parity test included.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_graphql_operations.py tests/unit/test_graft_har_facts_graphql.py tests/unit/test_har_report.py`
Expected: PASS. Then the full gate.

- [ ] **Step 4: Commit.**

```bash
git add src/graftpunk/har/graphql.py tests/unit/test_graphql_operations.py
git commit -m "feat: document_definitions reads the kind of every GraphQL definition, with an unparsed answer"
```

### Task 3: The logged-out vocabulary and the classifier

**Files:**
- Create: `src/graftpunk/har/logged_out.py`
- Modify: `src/graftpunk/har/documents.py` (add `rejected_status` and `is_json_media_type`, and their `__all__` entries), `src/graftpunk/plugins/site_requests.py` (`_REJECTED_STATUSES` at line 35 moves out; `error_for_status` calls `rejected_status`, and `SiteRequests.json` at line 198 calls `is_json_media_type`)
- Test: `tests/unit/test_logged_out_classify.py`; modify `tests/unit/test_har_layering.py`

**Interfaces:**
- Consumes: `shape_of`, `ShapeNode` (Task 1); `is_auth_path`, `printable_name`, `template_path`, `normal_host` (`har/paths.py`); `is_login_document` (`har/documents.py`).
- Produces in `har/logged_out.py` (all frozen dataclasses):
  - `ProbeClass = Literal["rejected", "redirect_offsite", "login_page", "rate_limited", "not_found", "server_error", "graphql_error", "empty_data", "html_for_non_html", "same_as_logged_in", "other"]` and `PROBE_CLASSES: tuple[ProbeClass, ...] = get_args(ProbeClass)`.
  - `LoginSignal = Literal["login_form", "auth_path"]`.
  - `NotProbedReason = Literal["auth_url", "logout_url", "login_flow", "unsafe_segment", "not_a_query", "unparsed_document", "persisted_query", "method", "off_scope_host", "no_recording", "secret_value", "jwt", "over_limit", "rate_limited", "request_failed"]` and `NOT_PROBED_REASONS`.
  - `Location(scheme: str, host: str, path: str)`.
  - `LoggedInRecording(endpoint_key: str, entry_index: int | None, method: str, graphql: bool, media_type: str, body: str | None, body_size: int)`.
  - `ProbeResponse(first_status: int, first_location: str, final_status: int, final_url: str, media_type: str, text: str, body_length: int, offsite_host: str = "", retry_after: bool = False, headers_sent: tuple[str, ...] = (), proxy_used: bool = False)`. `first_location` is absolute or empty; `media_type` is normalised (`normalize_media_type`).
  - `NotProbed(reason: NotProbedReason)`.
  - `LoggedOutEntry(endpoint_key: str, entry_index: int | None, method: str, graphql: bool, recorded_size: int, probe_class: ProbeClass | None = None, login_signal: LoginSignal | None = None, not_probed: NotProbedReason | None = None, first_status: int | None = None, location: Location | None = None, final_status: int | None = None, media_type: str = "", body_length: int | None = None, offsite_host: str = "", emptied_paths: tuple[str, ...] = (), emptied_count: int = 0)`.
  - `ProbeOutcome = ProbeResponse | NotProbed` (the one declaration; `observe/probe.py` imports it).
  - `classify(response: ProbeOutcome, recorded: LoggedInRecording) -> LoggedOutEntry`. `LoggedOutEntry.__post_init__` holds the record's rules and raises `ValueError` when one fails: exactly one of `probe_class` and `not_probed` is set; `login_signal` is set only when `probe_class == "login_page"`; and a not-probed entry has no response facts. So `classify` and the reader both get them, a hand-edited file that breaks one is `Ignored` (the reader catches `ValueError`), and nothing depends on `assert`.
  - `entries_from(plan_skips: Sequence[tuple[LoggedInRecording, NotProbedReason]], probed: Sequence[tuple[LoggedInRecording, ProbeOutcome]]) -> tuple[LoggedOutEntry, ...]`: the one rule for building a run's entries, skips first in plan order, then each item paired with its outcome. `finish` (Task 6) calls it, and through `finish` the command and `run_probe`.
  - `RunFacts(headers_sent: tuple[str, ...], proxy_used: bool)` and `run_facts(outcomes: Sequence[ProbeOutcome]) -> RunFacts`: the run's two file-level facts reduced from the `ProbeResponse` outcomes (Ruling 4). Header names are sorted and deduplicated without regard to case (the first spelling seen is kept); `proxy_used` is true when any response used one. `run_facts` is the only place that rule lives.
  - `runtime_raises(entry: LoggedOutEntry, call: Literal["request_json", "request_text"]) -> Literal["SessionRejectedError", "UnexpectedResponseError"] | None`: the session-related exception that call raises on this entry's final response, named by its class name so this leaf imports nothing from `graftpunk.exceptions`. `"SessionRejectedError"` for `rejected` (either call) and for `login_page` with `login_form` on `request_json`; `"UnexpectedResponseError"` on `request_json` for `login_page` with `auth_path`, for `html_for_non_html`, and for `other` whose `final_status` is below 400 and whose `media_type` fails `is_json_media_type`; None otherwise, which covers a returned body, a status error unrelated to the session (`rate_limited`, `not_found`, `server_error`), an answer never fetched (`redirect_offsite`), and a not-probed entry. It decides by class first, so an entry with no response facts still answers. The scaffold's notes word the name it returns. The status-to-error rule and the JSON media-type test move from `plugins/site_requests.py` to `har/documents.py` (`rejected_status(status: int) -> bool` and `is_json_media_type(content_type: str) -> bool`), which `SiteRequests`, `classify`, and `runtime_raises` all call, so the classifier and the runtime cannot drift.
  - `runtime_catches(entry: LoggedOutEntry, call: Literal["request_json", "request_text"] = "request_json") -> bool`: `runtime_raises(entry, call) == "SessionRejectedError"`. `summarize` uses the `request_json` answer; the scaffold passes the stub's call.

- [ ] **Step 1: Write the failing tests.** Helpers in the test file: `_rec(**kw) -> LoggedInRecording` (defaults `endpoint_key="GET /api/me"`, `entry_index=0`, `method="GET"`, `graphql=False`, `media_type="application/json"`, `body='{"id": "u1"}'`, `body_size=12`) and `_resp(**kw) -> ProbeResponse` (defaults `first_status=200`, `first_location=""`, `final_status=200`, `final_url="https://myshop.example/api/me"`, `media_type="application/json"`, `text="{}"`, `body_length=2`).

```python
LOGIN_FORM = '<form><input name="u"><input type="password" name="p"></form>'
FILLED = '{"data": {"viewer": {"id": "u1"}, "orders": [{"id": "o1"}]}}'

@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_are_rejected(status: int) -> None:
    entry = classify(_resp(first_status=status, final_status=status), _rec())
    assert (entry.probe_class, entry.login_signal, entry.final_status) == ("rejected", None, status)

def test_a_login_page_served_with_403_is_rejected() -> None:
    assert classify(_resp(final_status=403, media_type="text/html", text=LOGIN_FORM), _rec()).probe_class == "rejected"

def test_an_offsite_redirect_keeps_the_target_host() -> None:
    entry = classify(_resp(first_status=302, first_location="https://elsewhere.example/landing?ref=promo", final_status=302, offsite_host="elsewhere.example"), _rec())
    assert entry.probe_class == "redirect_offsite"
    assert entry.offsite_host == "elsewhere.example"
    assert entry.location == Location("https", "elsewhere.example", "/landing")

def test_a_login_form_below_400_is_login_page_with_signal_login_form() -> None:
    entry = classify(_resp(first_status=302, first_location="https://myshop.example/login", final_url="https://myshop.example/login", media_type="text/html", text=LOGIN_FORM), _rec())
    assert (entry.probe_class, entry.login_signal) == ("login_page", "login_form")
    assert entry.location == Location("https", "myshop.example", "/login")

def test_a_page_ending_on_an_auth_path_is_login_page_with_signal_auth_path() -> None:
    entry = classify(_resp(final_url="https://myshop.example/sso/start", media_type="text/html", text="<p>Continue</p>"), _rec())
    assert (entry.probe_class, entry.login_signal) == ("login_page", "auth_path")

def test_json_on_an_auth_path_is_not_a_login_page() -> None:
    assert classify(_resp(final_url="https://myshop.example/login", text='{"id": "u2"}'), _rec()).probe_class == "same_as_logged_in"

@pytest.mark.parametrize(("status", "retry_after", "expected"), [
    (429, False, "rate_limited"), (503, True, "rate_limited"), (503, False, "server_error"),
    (500, False, "server_error"), (404, False, "not_found"),
])
def test_status_classes(status: int, retry_after: bool, expected: str) -> None:
    assert classify(_resp(final_status=status, retry_after=retry_after), _rec()).probe_class == expected

def test_errors_with_null_data_are_graphql_error() -> None:
    rec = _rec(method="POST", graphql=True, body=FILLED)
    assert classify(_resp(text='{"errors": [{"message": "x"}], "data": null}'), rec).probe_class == "graphql_error"
    assert classify(_resp(text='{"errors": [{"message": "x"}]}'), rec).probe_class == "graphql_error"
    assert classify(_resp(text='{"errors": [], "data": null}'), rec).probe_class != "graphql_error"

def test_emptied_paths_are_empty_data_in_recorded_order() -> None:
    entry = classify(_resp(text='{"data": {"viewer": null, "orders": []}}'), _rec(body=FILLED))
    assert entry.probe_class == "empty_data"
    assert entry.emptied_paths == ("data.viewer", "data.orders")
    assert entry.emptied_count == 2

def test_a_missing_path_counts_as_emptied() -> None:
    assert classify(_resp(text='{"data": {"viewer": {}}}'), _rec(body=FILLED)).emptied_paths == ("data.viewer", "data.orders")

def test_a_path_still_holding_a_value_is_not_empty_data() -> None:
    assert classify(_resp(text='{"data": {"viewer": null, "orders": [{"id": "o2"}]}}'), _rec(body=FILLED)).probe_class == "other"

def test_the_walk_stops_at_depth_three() -> None:
    rec = _rec(body='{"a": {"b": {"c": {"d": 1}}}}')
    assert classify(_resp(text='{"a": {"b": {"c": {"d": null}}}}'), rec).probe_class != "empty_data"

def test_an_emptied_name_that_reads_as_a_value_is_counted_not_stored() -> None:
    entry = classify(_resp(text="{}"), _rec(body='{"Zq9XkLmPwR4t7Bv2Hn8Ks3Jd": {"a": 1}, "data": 1}'))
    assert (entry.probe_class, entry.emptied_paths, entry.emptied_count) == ("empty_data", ("data",), 2)

def test_html_where_the_recording_was_not_html() -> None:
    assert classify(_resp(media_type="text/html", text="<p>Print</p>"), _rec()).probe_class == "html_for_non_html"
    assert classify(_resp(media_type="text/html", text="<p>Print</p>"), _rec(media_type="text/html", body="<p>x</p>")).probe_class == "other"

def test_the_same_shape_is_same_as_logged_in() -> None:
    rec = _rec(body='{"items": [{"sku": "a1"}]}')
    assert classify(_resp(text='{"items": [{"sku": "b2"}]}'), rec).probe_class == "same_as_logged_in"

def test_anything_else_is_other_with_its_media_type() -> None:
    entry = classify(_resp(media_type="text/plain", text="hello"), _rec())
    assert (entry.probe_class, entry.media_type) == ("other", "text/plain")

def test_cut_json_is_other() -> None:
    assert classify(_resp(text='{"items": [', body_length=262144), _rec()).probe_class == "other"

def test_not_probed_carries_its_reason_and_no_response_fact() -> None:
    entry = classify(NotProbed("secret_value"), _rec())
    assert (entry.probe_class, entry.not_probed, entry.first_status, entry.final_status, entry.body_length) == (None, "secret_value", None, None, None)

def test_the_entry_keeps_the_recordings_identity() -> None:
    entry = classify(_resp(final_status=401), _rec(endpoint_key="POST /graphql (Viewer)", entry_index=7, method="POST", graphql=True, body_size=99))
    assert (entry.endpoint_key, entry.entry_index, entry.method, entry.graphql, entry.recorded_size) == ("POST /graphql (Viewer)", 7, "POST", True, 99)

def test_the_location_is_templated_and_drops_the_query() -> None:
    entry = classify(_resp(first_status=302, first_location="https://myshop.example/orders/12345678?next=/x", final_url="https://myshop.example/orders/12345678"), _rec())
    assert entry.location == Location("https", "myshop.example", "/orders/{order_id}")

@pytest.mark.parametrize(("probe_class", "signal", "caught"), [
    ("rejected", None, True), ("login_page", "login_form", True), ("login_page", "auth_path", False),
    ("empty_data", None, False), ("html_for_non_html", None, False), ("same_as_logged_in", None, False),
])
def test_runtime_catches(probe_class: str, signal: str | None, caught: bool) -> None:
    entry = LoggedOutEntry("GET /a", 0, "GET", False, 1, probe_class=probe_class, login_signal=signal)
    assert runtime_catches(entry) is caught
    assert runtime_catches(entry, "request_text") is (probe_class == "rejected")

@pytest.mark.parametrize(("kw", "json_answer", "text_answer"), [
    ({"probe_class": "rejected"}, "SessionRejectedError", "SessionRejectedError"),
    ({"probe_class": "login_page", "login_signal": "login_form"}, "SessionRejectedError", None),
    ({"probe_class": "login_page", "login_signal": "auth_path"}, "UnexpectedResponseError", None),
    ({"probe_class": "html_for_non_html"}, "UnexpectedResponseError", None),
    ({"probe_class": "other", "final_status": 200, "media_type": "text/plain"}, "UnexpectedResponseError", None),
    ({"probe_class": "other", "final_status": 200, "media_type": "application/json"}, None, None),
    ({"probe_class": "rate_limited", "final_status": 429}, None, None),
    ({"probe_class": "not_found", "final_status": 404}, None, None),
    ({"probe_class": "server_error", "final_status": 500}, None, None),
    ({"probe_class": "redirect_offsite", "offsite_host": "elsewhere.example"}, None, None),
    ({"probe_class": "same_as_logged_in"}, None, None),
    ({"not_probed": "request_failed"}, None, None),
])
def test_runtime_raises(kw: dict[str, object], json_answer: str | None, text_answer: str | None) -> None:
    entry = LoggedOutEntry("GET /a", 0, "GET", False, 1, **kw)
    assert runtime_raises(entry, "request_json") == json_answer
    assert runtime_raises(entry, "request_text") == text_answer

def test_an_entry_with_a_class_and_a_reason_is_refused() -> None:
    with pytest.raises(ValueError):
        LoggedOutEntry("GET /a", 0, "GET", False, 1, probe_class="rejected", not_probed="method")
    with pytest.raises(ValueError):
        LoggedOutEntry("GET /a", 0, "GET", False, 1, probe_class="rejected", login_signal="login_form")
    with pytest.raises(ValueError):
        LoggedOutEntry("GET /a", 0, "GET", False, 1, not_probed="method", final_status=200)

def test_entries_from_puts_skips_first() -> None:
    skip, probed = _rec(endpoint_key="GET /logout", entry_index=16), _rec(entry_index=0)
    entries = entries_from([(skip, "logout_url")], [(probed, _resp(first_status=401, final_status=401))])
    assert [(e.entry_index, e.not_probed, e.probe_class) for e in entries] == [(16, "logout_url", None), (0, None, "rejected")]

def test_run_facts_reduces_the_responses() -> None:
    facts = run_facts([
        _resp(headers_sent=("User-Agent", "Host"), proxy_used=False),
        NotProbed("request_failed"),
        _resp(headers_sent=("user-agent", "Accept-Encoding"), proxy_used=True),
    ])
    assert [n.lower() for n in facts.headers_sent] == ["accept-encoding", "host", "user-agent"]
    assert facts.proxy_used is True
```

```python
# tests/unit/test_har_layering.py
def test_logged_out_imports_only_its_leaves() -> None:
    graftpunk_names = {n for n in _imported(_HAR / "logged_out.py") if n.startswith("graftpunk")}
    assert graftpunk_names <= {"graftpunk.har.model", "graftpunk.har.paths", "graftpunk.har.documents", "graftpunk.contracts"}
```

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_logged_out_classify.py tests/unit/test_har_layering.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'graftpunk.har.logged_out'`.

- [ ] **Step 2: Implement every name under Produces in `har/logged_out.py`** (the vocabulary, `LoggedOutEntry.__post_init__`, `classify`, `entries_from`, `RunFacts`, `run_facts`, `runtime_raises`, and `runtime_catches`), **and move `_REJECTED_STATUSES` into `har/documents.py` as `rejected_status`, with `SiteRequests` calling `rejected_status` and `is_json_media_type`** (`is_json_media_type(content_type)` is `"json" in content_type.lower()`, the test `SiteRequests.json` applies today). Rules in the spec's order on the final response: `rejected_status(final_status)` first; `offsite_host` set gives `redirect_offsite` only after that check. JSON is read only when `is_json_media_type(media_type)`, and "non-JSON" for `login_page` is that same predicate. HTML is `text/html` or `application/xhtml+xml`. `location` is set when `first_location` is non-empty: `urlsplit`, `normal_host(scheme, netloc)`, `template_path(path)[0]`. `same_as_logged_in` compares `shape_of(json.loads(text)) == shape_of(json.loads(recorded.body))`; a recorded body that is None or does not parse makes the endpoint `other`. The `empty_data` walk:

```python
_MISSING = object()

def _is_filled(value: object) -> bool:
    # logged in: a value counts when it is not null, "", [] or {}
    return value is not None and value != "" and value != [] and value != {}

def _is_emptied(value: object) -> bool:
    # logged out: the spec's list exactly
    return value is _MISSING or value is None or value == [] or value == {}

def _walk(recorded: object, out: object, path: tuple[str, ...], depth: int,
          emptied: list[tuple[str, ...]]) -> bool:
    """Append each emptied path under *path*; return True when a path under it
    still holds a value logged out."""
    if not isinstance(recorded, dict) or depth >= 3:
        return False
    kept = False
    for key, value in recorded.items():
        if not _is_filled(value):
            continue
        child = out.get(key, _MISSING) if isinstance(out, dict) else _MISSING
        here = (*path, str(key))
        if _is_emptied(child):
            emptied.append(here)
        elif isinstance(value, dict) and isinstance(child, dict) and depth + 1 < 3:
            kept = _walk(value, child, here, depth + 1, emptied) or kept
        else:
            kept = True
    return kept
```

`empty_data` holds when `_walk(recorded_json, out_json, (), 0, emptied)` is False and `emptied` is non-empty. `emptied_count = len(emptied)`; `emptied_paths` keeps, in order, the `".".join(path)` of each path whose every part passes `printable_name`.

- [ ] **Step 3: Run the tests.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_logged_out_classify.py tests/unit/test_har_layering.py tests/unit/test_site_requests.py tests/unit/test_har_documents.py`
Expected: PASS. Then the full gate.

- [ ] **Step 4: Commit.**

```bash
git add src/graftpunk/har/logged_out.py src/graftpunk/har/documents.py src/graftpunk/plugins/site_requests.py tests/unit/test_logged_out_classify.py tests/unit/test_har_layering.py
git commit -m "feat: har/logged_out.py classifies a logged-out answer against the logged-in recording"
```

### Task 4: The ranking and every display line

**Files:**
- Modify: `src/graftpunk/har/logged_out.py`
- Test: `tests/unit/test_logged_out_summary.py`

**Interfaces:**
- Consumes: Task 3's types and `runtime_catches`.
- Produces: `LoggedOut(schema: int, probed_at: str, headers_sent: tuple[str, ...], proxy_used: bool, entries: tuple[LoggedOutEntry, ...])`; `LoggedOutSummary(counts: dict[ProbeClass, int], not_probed: dict[NotProbedReason, int], suggested: LoggedOutEntry | None, client_refused: bool, unjoined: int = 0)` (counts hold non-zero values only, in `PROBE_CLASSES` and `NOT_PROBED_REASONS` order); `summarize(logged_out: LoggedOut, *, unjoined: int = 0) -> LoggedOutSummary`; `describe(entry: LoggedOutEntry) -> str`; `describe_summary(summary: LoggedOutSummary) -> list[str]`.
- Ranking: the suggested check is the entry with `method == "GET"`, a `probe_class`, and `runtime_catches` true, with the smallest `recorded_size`, a tie going to the smaller `entry_index`; else the entry with `graphql` and `probe_class == "empty_data"` and the smallest `emptied_count`, the same tie rule; else None. `client_refused` is true when at least one entry has a `probe_class` and every such entry is `rejected`.

- [ ] **Step 1: Write the failing tests.** Helper `_e(probe_class=None, **kw) -> LoggedOutEntry` (defaults `endpoint_key="GET /api/me"`, `entry_index=0`, `method="GET"`, `graphql=False`, `recorded_size=100`) and `_out(*entries) -> LoggedOut` (schema 1, fixed `probed_at`, no headers, no proxy).

```python
def test_counts_per_class_and_reason() -> None:
    s = summarize(_out(_e("rejected"), _e("rejected", entry_index=1), _e("empty_data", entry_index=2), _e(not_probed="not_a_query", entry_index=3)))
    assert s.counts == {"rejected": 2, "empty_data": 1}
    assert s.not_probed == {"not_a_query": 1}

def test_the_suggested_check_is_the_smallest_caught_get() -> None:
    small = _e("login_page", login_signal="login_form", endpoint_key="GET /account", entry_index=5, recorded_size=300)
    s = summarize(_out(_e("rejected", recorded_size=900), small, _e("rejected", method="POST", entry_index=6, recorded_size=10), _e("empty_data", graphql=True, entry_index=7)))
    assert s.suggested == small

def test_a_size_tie_goes_to_the_earlier_entry() -> None:
    first = _e("rejected", entry_index=1)
    assert summarize(_out(_e("rejected", entry_index=4), first)).suggested == first

def test_without_a_caught_get_the_graphql_empty_data_with_fewest_paths_wins() -> None:
    fewest = _e("empty_data", method="POST", graphql=True, entry_index=9, emptied_count=1)
    s = summarize(_out(_e("empty_data", method="POST", graphql=True, entry_index=2, emptied_count=3), fewest, _e("login_page", login_signal="auth_path", entry_index=1)))
    assert s.suggested == fewest

def test_no_candidate_means_no_suggestion() -> None:
    s = summarize(_out(_e("same_as_logged_in"), _e("login_page", login_signal="auth_path", entry_index=1)))
    assert s.suggested is None
    assert describe_summary(s)[1] == "suggested session check: none: no probed endpoint answers a dead session in a way request_json or a GraphQL data check reads"

def test_every_probed_endpoint_rejected_warns_of_bot_defence() -> None:
    assert summarize(_out(_e("rejected"), _e(not_probed="method", entry_index=1))).client_refused is True
    assert summarize(_out(_e("rejected"), _e("other", entry_index=1))).client_refused is False
    assert summarize(_out(_e(not_probed="method"))).client_refused is False

@pytest.mark.parametrize(("entry", "line"), [
    (_e("rejected", first_status=401, final_status=401, media_type="application/json"), "logged out: 401 application/json, rejected"),
    (_e("login_page", login_signal="login_form", first_status=302, location=Location("https", "myshop.example", "/login"), final_status=200, media_type="text/html"), "logged out: 302 to /login, then 200 text/html, login_page (login_form)"),
    (_e("redirect_offsite", first_status=302, final_status=302, offsite_host="elsewhere.example", location=Location("https", "elsewhere.example", "/landing")), "logged out: 302 to elsewhere.example, redirect_offsite"),
    (_e("empty_data", first_status=200, final_status=200, media_type="application/json", emptied_paths=("data.viewer", "data.orders"), emptied_count=2), "logged out: 200 application/json, empty_data (data.viewer, data.orders)"),
    (_e("empty_data", first_status=200, final_status=200, media_type="application/json", emptied_paths=("data",), emptied_count=2), "logged out: 200 application/json, empty_data (data, 1 more not shown)"),
    (_e(not_probed="secret_value"), "logged out: not probed (secret_value)"),
])
def test_describe(entry: LoggedOutEntry, line: str) -> None:
    assert describe(entry) == line

def test_describe_summary_lines() -> None:
    me = _e("rejected", first_status=401, final_status=401)
    s = summarize(_out(me, _e("rejected", entry_index=1, recorded_size=500), _e("empty_data", entry_index=2), _e(not_probed="not_a_query", entry_index=3), _e(not_probed="not_a_query", entry_index=4)))
    assert describe_summary(s) == [
        "probed logged out: 3 (rejected 2, empty_data 1); not probed: 2 (not_a_query 2)",
        "suggested session check: GET /api/me, rejected: request_json raises SessionRejectedError on a dead session there",
    ]

def test_an_empty_data_suggestion_names_its_first_path() -> None:
    s = summarize(_out(_e("empty_data", endpoint_key="POST /graphql (Viewer)", method="POST", graphql=True, emptied_paths=("data.viewer",), emptied_count=1)))
    assert describe_summary(s)[1] == "suggested session check: POST /graphql (Viewer), empty_data: check that data.viewer is not empty"

def test_the_warning_lines() -> None:
    lines = describe_summary(summarize(_out(_e("rejected")), unjoined=2))
    assert "warning: every probed endpoint answered 401 or 403, so the site may be refusing this client rather than the missing session (bot defence); a plugin's requests may be answered differently" in lines
    assert lines[-1] == "warning: 2 logged-out entries match no endpoint of this digest; run gp observe probe again"
    assert describe_summary(summarize(_out(_e("other")), unjoined=1))[-1] == "warning: 1 logged-out entry matches no endpoint of this digest; run gp observe probe again"
```

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_logged_out_summary.py`
Expected: FAIL with `ImportError: cannot import name 'summarize'`.

- [ ] **Step 2: Implement `LoggedOut`, `LoggedOutSummary`, `summarize`, `describe`, and `describe_summary`** with the exact copy the tests pin. The count line drops its `; not probed: ...` clause when nothing was skipped and reads `probed logged out: 0` when nothing was probed. A login-form suggestion reads `suggested session check: <key>, login_page (login_form): request_json raises SessionRejectedError on a dead session there`; an empty-data suggestion whose paths were all held back reads `..., empty_data: check the field it empties`.

- [ ] **Step 3: Run the tests.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_logged_out_summary.py tests/unit/test_logged_out_classify.py`
Expected: PASS. Then the full gate.

- [ ] **Step 4: Commit.**

```bash
git add src/graftpunk/har/logged_out.py tests/unit/test_logged_out_summary.py
git commit -m "feat: summarize ranks the suggested session check and words every logged-out line"
```

### Task 5: Which requests are replayed

**Files:**
- Create: `src/graftpunk/har/probe_select.py`, `src/graftpunk/devtools/probe_secrets.py`
- Create: `tests/unit/probe_har.py`, `tests/unit/test_probe_select.py`
- Modify: `tests/unit/test_har_layering.py`, adding `test_probe_select_imports_only_its_allowed_modules`: an AST walk of `har/probe_select.py` whose graftpunk imports are a subset of the Global Constraints list for it (so it never imports `devtools/` or `observe/`)

**Interfaces:**
- Consumes: `in_primary_scope`, `flagged_values_of`, `entry_operations`, `RunDigest`, `Endpoint` (`har/digest.py`); `document_definitions`, `UNPARSED` (Task 2); `is_auth_path`, `is_logout_path` (Task 1); `LoggedInRecording`, `NotProbedReason` (Task 3); `normalize_media_type` (`har/naming.py`); `HAREntry` (`har/parser.py`); `recorded_values`, `read_run_har`, `RunUnreadableError` (`testing/recorded.py`).
- Produces in `har/probe_select.py`:
  - `UNSAFE_SEGMENTS: Final = frozenset({"unsubscribe", "confirm", "verify", "activate", "delete", "remove", "cancel", "approve", "reset"})`, compared with each path segment casefolded.
  - `ProbeItem(recording: LoggedInRecording, url: str, headers: tuple[tuple[str, str], ...], body: str | None)`; `Skip(recording: LoggedInRecording, reason: NotProbedReason)`; `ProbePlan(host: str, items: tuple[ProbeItem, ...], skipped: tuple[Skip, ...], scope_root: str)` with `in_scope(self, host: str) -> bool`, which calls `har/paths.py`'s `host_in_scope(host, scope_root)` (the comparison `in_primary_scope` also uses, moved there), so `send` depends on the plan alone and two plans with different scopes never compare equal.
  - `class MissingUserAgentError(ValueError)`, message `"<endpoint key>: the recording holds no User-Agent header for it, and the probe sends none of its own; record the run again"`.
  - `select(digest: RunDigest, har: Sequence[HAREntry], secret_values: AbstractSet[str], *, limit: int = 50) -> ProbePlan`, with `scope_root=primary_scope_root(digest)` and `host=digest.primary_host`.
- Produces in `devtools/probe_secrets.py`, beside `secret_values`: `plan_for(digest: RunDigest, har: Sequence[HAREntry], *, limit: int = 50) -> ProbePlan`, which is `select(digest, har, secret_values(digest, har), limit=limit)`; the command and `run_probe` both call it.
- Also produced in `har/probe_select.py` (not in `devtools/`):
  - `describe_plan(plan: ProbePlan) -> list[str]`.
  - `looks_like_jwt(text: str) -> bool`: `re.fullmatch(r"eyJ[A-Za-z0-9_-]{2,}\.eyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]*", text)`.
- Produces in `devtools/probe_secrets.py`: `secret_values(digest: RunDigest, har: Sequence[HAREntry]) -> set[str]`: the non-empty values of every non-None set `flagged_values_of(digest, har)` returns, plus every value in the sets of the dict `recorded_values(read_run_har(run_dir), {t.name for t in digest.tokens}, run_dir)` returns, where `run_dir = digest.source.har_path.parent`. Raises `RunUnreadableError`.
- Selection order: rows are the digest's endpoints without `family_members`, ordered by `fixture_entry_index` (None last). For each row, the first rule that applies decides: `fixture_entry_index` None gives `no_recording`; `not plan.in_scope(row.host)` gives `off_scope_host`; a GraphQL POST row (`operation` set) gives `persisted_query` when an operation of `entry_operations(entry)` has `document` None, `unparsed_document` when `document_definitions` is `UNPARSED`, `not_a_query` when a non-fragment kind is not `query`, else replayed; any other non-GET gives `method`; a GET gives `auth_url` (`is_auth_path`), `logout_url`, `login_flow`, `unsafe_segment`, or `not_a_query` (a `query` parameter whose definitions hold a `mutation`), in that order. Then a replayable row gives `secret_value` when an unquoted path segment or a query value is in `secret_values`, and `jwt` when one passes `looks_like_jwt`. A replayable row with no recorded `User-Agent` raises `MissingUserAgentError`. Replayable rows past `limit` become `over_limit` skips. An item's headers are the recorded `User-Agent`, `Accept`, and `Accept-Language` (looked up without regard to case, each only when recorded), plus `("Content-Type", "application/json")` on a GraphQL POST; its body is the recorded `post_data` on a GraphQL POST and None otherwise. `LoggedInRecording.body_size` is `response.body_size` when positive, else the UTF-8 length of `response.body`.

- [ ] **Step 1: Write `tests/unit/probe_har.py`** (see Shared test helpers) and the failing tests.

```python
@pytest.fixture
def run(tmp_path: Path) -> tuple[RunDigest, list[HAREntry]]:
    return probe_digest(write_probe_run(tmp_path))

def test_every_recorded_request_is_a_row(run) -> None:
    d, _ = run
    indices = {e.fixture_entry_index for e in d.endpoints if not e.family_members}
    assert set(PATHS) <= indices  # if this fails, change the entry in probe_har.py, not this assertion

def test_the_session_cookie_value_is_known(run) -> None:
    d, entries = run
    assert flagged_values_of(d, entries)["sid"] == frozenset({SESSION_VALUE})
    assert {SESSION_VALUE, CSRF_VALUE} <= secret_values(d, entries)  # CSRF_VALUE through recorded_values

def test_the_plan_replays_exactly_the_safe_rows(run) -> None:
    d, entries = run
    plan = select(d, entries, secret_values(d, entries))
    assert [i.recording.entry_index for i in plan.items] == [ME, VIEWER, CART, PRINT, DOWNLOAD, ACCOUNT, ORDERS, CATALOG, PROMO, HANGUP, BIG, EXPORT, SLOW_DOWN, AFTER]

def test_each_skip_has_its_reason(run) -> None:
    d, entries = run
    plan = select(d, entries, secret_values(d, entries))
    assert {s.recording.entry_index: s.reason for s in plan.skipped} == {
        ADD_TO_CART: "not_a_query", MIXED: "not_a_query", WISHLIST: "persisted_query",
        DELETE_ITEM: "method", LOGOUT: "logout_url", SEARCH: "secret_value", TOKEN_CHECK: "jwt",
        UNSUBSCRIBE: "unsafe_segment", SESSION_API: "auth_url", GET_MUTATION: "not_a_query",
    }

def test_a_login_flow_row_is_skipped(run) -> None:
    d, entries = run
    d = replace(d, endpoints=tuple(replace(e, login_flow=True) if e.fixture_entry_index == CATALOG else e for e in d.endpoints))
    assert {s.recording.entry_index: s.reason for s in select(d, entries, set()).skipped}[CATALOG] == "login_flow"

def test_an_unparsed_document_is_never_replayed(run, monkeypatch) -> None:
    d, entries = run
    monkeypatch.setattr("graftpunk.har.probe_select.document_definitions", lambda _doc: UNPARSED)
    assert {s.recording.entry_index: s.reason for s in select(d, entries, set()).skipped}[VIEWER] == "unparsed_document"

def test_a_host_off_the_primary_scope_is_skipped(run) -> None:
    d, entries = run
    plan = select(replace(d, primary_host="elsewhere.example"), entries, set())
    assert plan.items == () and {s.reason for s in plan.skipped} == {"off_scope_host"}

def test_rows_past_the_limit_are_over_limit(run) -> None:
    d, entries = run
    plan = select(d, entries, set(), limit=3)
    assert [i.recording.entry_index for i in plan.items] == [ME, VIEWER, CART]
    assert [s.recording.entry_index for s in plan.skipped if s.reason == "over_limit"][:2] == [PRINT, DOWNLOAD]

def test_an_item_carries_only_the_three_recorded_headers(run) -> None:
    d, entries = run
    plan = select(d, entries, set())
    get = next(i for i in plan.items if i.recording.entry_index == ME)
    post = next(i for i in plan.items if i.recording.entry_index == VIEWER)
    assert [n for n, _ in get.headers] == ["User-Agent", "Accept", "Accept-Language"]
    assert dict(post.headers)["Content-Type"] == "application/json"
    assert post.body is not None and "Viewer" in post.body and get.body is None
    assert dict(get.headers)["User-Agent"] == "Mozilla/5.0 (probe test)"

def test_a_recording_without_a_user_agent_refuses_the_run(tmp_path: Path) -> None:
    # write_probe_run, then delete the User-Agent header of entry ME in network.har
    with pytest.raises(MissingUserAgentError, match="GET /api/me"):
        select(d, entries, set())

def test_an_unreadable_run_raises_before_any_plan(tmp_path: Path) -> None:
    # write_probe_run, then give entry ORDERS's response (recorded as text/html; recorded_values reads only HTML body files) content {"_bodyFile": "bodies/gone.html"} and no text
    with pytest.raises(RunUnreadableError, match="bodies/gone.html"):
        secret_values(d, entries)

@pytest.mark.parametrize(("text", "jwt"), [(JWT, True), ("eyJhbGciOiJIUzI1NiJ9", False), ("abc.def.ghi", False)])
def test_looks_like_jwt(text: str, jwt: bool) -> None:
    assert looks_like_jwt(text) is jwt

def test_describe_plan(run) -> None:
    d, entries = run
    lines = describe_plan(select(d, entries, secret_values(d, entries)))
    assert lines[0] == "host: myshop.example"
    assert lines[1] == "requests: 14, one at a time"
    assert "  GET /api/me" in lines
    assert any(line.endswith(": secret_value") for line in lines)
    assert lines[-4:] == [
        "These requests go to the live site from this machine.",
        "No cookies or credentials are sent.",
        "URLs and GraphQL variables are sent as recorded and may hold account ids.",
        "The site may log them or rate-limit this address.",
    ]
    assert SESSION_VALUE not in "\n".join(lines) and JWT not in "\n".join(lines)
```

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_probe_select.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'graftpunk.har.probe_select'`.

- [ ] **Step 2: Implement `har/probe_select.py` and `devtools/probe_secrets.py`.** `describe_plan` prints `host: <plan.host>`, `requests: <n>, one at a time`, `  <endpoint key>` per item, `skipped: <n>`, `  <endpoint key>: <reason>` per skip, then the four warning lines.

- [ ] **Step 3: Run the tests.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_probe_select.py tests/unit/test_har_layering.py`
Expected: PASS. Then the full gate.

- [ ] **Step 4: Commit.**

```bash
git add src/graftpunk/har/probe_select.py src/graftpunk/devtools/probe_secrets.py tests/unit/probe_har.py tests/unit/test_probe_select.py tests/unit/test_har_layering.py
git commit -m "feat: select the requests a logged-out probe replays, with every skip and its reason"
```

### Task 6: Sending

**Files:**
- Create: `src/graftpunk/observe/probe.py`
- Create: `tests/unit/probe_site.py`, `tests/unit/test_observe_probe_send.py`; modify `tests/unit/conftest.py:32` (`observe_http_site`), to import `probe_site` beside it

**Interfaces:**
- Consumes: `ProbePlan`, `ProbeItem`, `plan_for` (Task 5); `ProbeResponse`, `NotProbed`, `ProbeOutcome`, `entries_from`, `RunFacts`, `run_facts`, `runtime_raises`, `runtime_catches` (Task 3); `normalize_media_type`, `normal_host`.
- Shape: `send` is the run loop and owns only the run-level rules (the delay and the rate-limit stop); a private `_fetch(session, plan, item) -> ProbeOutcome` owns one item (the redirect chain with its scope checks and method rewriting, the body cap and decode, and the per-hop header and proxy facts). The tests below are unchanged.
- Produces in `observe/probe.py`: `ACCEPT_ENCODING: Final = "gzip, deflate, br"`, `MAX_REDIRECTS: Final = 5`, `TIMEOUT_SECONDS: Final = 10`, `MAX_BODY_BYTES: Final = 256 * 1024`; `ProbeOutcome` imported from `har/logged_out.py`; `default_session() -> requests.Session`; `send(plan: ProbePlan, *, session_factory: Callable[[], requests.Session] | None = None, delay: float = 1.0, sleep: Callable[[float], None] = time.sleep) -> list[ProbeOutcome]` (one outcome per `plan.items`, in order); `finish(plan: ProbePlan, outcomes: Sequence[ProbeOutcome]) -> tuple[tuple[LoggedOutEntry, ...], RunFacts]`, which is `entries_from([(s.recording, s.reason) for s in plan.skipped], list(zip((i.recording for i in plan.items), outcomes)))` and `run_facts(outcomes)`, the one owner of turning a plan and its outcomes into entries and facts (`run_probe` and the command both call it).
- Behaviour: the session from `(session_factory or default_session)()` gets `trust_env = False`, `headers.clear()`, and `cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))`. Each request: `session.request(method, url, headers={**dict(item.headers), "Accept-Encoding": ACCEPT_ENCODING}, data=body, proxies=requests.utils.get_environ_proxies(url), verify=os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True, timeout=TIMEOUT_SECONDS, allow_redirects=False, stream=True)`. A 301, 302, 303, 307, or 308 with a `Location` is followed by hand up to `MAX_REDIRECTS` times: the target is `urljoin(current, location)`; a target whose `normal_host` fails `plan.in_scope` (or whose scheme is not http or https) is not requested and ends the chain with `offsite_host` set (the host, or the scheme when there is none); 303, and 301 or 302 after a POST, continue as a GET with no body; 307 and 308 keep the method and body. The final body is read with `iter_content` until `MAX_BODY_BYTES` and decoded with the response's encoding (UTF-8 when it names none or an unknown one), `errors="replace"`. `headers_sent` is the case-insensitive union over the hops of `list(response.request.headers)` plus `"Host"`; `proxy_used` is whether `requests.utils.select_proxy(url, proxies)` chose one on any hop; `retry_after` is whether the final response has a `Retry-After`. A `requests.RequestException` gives `NotProbed("request_failed")`. After a final status of 429, or 503 with `Retry-After`, every later item is `NotProbed("rate_limited")` and is not sent. `sleep(delay)` runs before every request but the first.

- [ ] **Step 1: Write `tests/unit/probe_site.py`** (see Shared test helpers, `run_probe` included) **and the failing tests.**

```python
# The probe_site fixture clears the proxy variables itself (Shared test helpers).

def _by_index(result: ProbeRun) -> dict[int, LoggedOutEntry]:
    return {e.entry_index: e for e in result.entries}

def test_each_probed_endpoint_gets_its_class(tmp_path, probe_site) -> None:
    got = _by_index(run_probe(write_probe_run(tmp_path), probe_site))
    assert {i: (got[i].probe_class, got[i].login_signal, got[i].not_probed) for i in (ME, VIEWER, CART, PRINT, DOWNLOAD, ACCOUNT, ORDERS, CATALOG, PROMO, HANGUP, BIG, EXPORT, SLOW_DOWN, AFTER)} == {
        ME: ("rejected", None, None), VIEWER: ("empty_data", None, None), CART: ("graphql_error", None, None),
        PRINT: ("html_for_non_html", None, None), DOWNLOAD: ("rejected", None, None),
        ACCOUNT: ("login_page", "login_form", None), ORDERS: ("login_page", "auth_path", None),
        CATALOG: ("same_as_logged_in", None, None), PROMO: ("redirect_offsite", None, None),
        HANGUP: (None, None, "request_failed"), BIG: ("other", None, None),
        EXPORT: ("html_for_non_html", None, None), SLOW_DOWN: ("rate_limited", None, None),
        AFTER: (None, None, "rate_limited"),
    }
    assert got[VIEWER].emptied_paths == ("data.viewer", "data.orders")
    assert got[PROMO].offsite_host == "elsewhere.example"
    assert got[BIG].body_length == MAX_BODY_BYTES

def test_the_server_never_sees_a_skipped_request(tmp_path, probe_site) -> None:
    run_probe(write_probe_run(tmp_path), probe_site)
    paths = [r.path.split("?")[0] for r in probe_site.received]
    assert not {"/logout", "/api/search", "/api/token-check", "/newsletter/unsubscribe", "/api/session", "/api/after"} & set(paths)
    assert all(r.method in ("GET", "POST") for r in probe_site.received)
    assert not any(b"mutation" in r.body or b"persistedQuery" in r.body for r in probe_site.received)
    assert not any(r.path.startswith("/graphql?") for r in probe_site.received)

def test_no_credential_or_custom_header_reaches_the_server(tmp_path, probe_site) -> None:
    run_probe(write_probe_run(tmp_path), probe_site)
    assert probe_site.received[0].path == "/api/me"  # /api/me answers Set-Cookie before every later request
    sent = {name.lower() for r in probe_site.received for name, _ in r.headers}
    assert not sent & {"cookie", "authorization", "proxy-authorization", "referer", "origin", CUSTOM_HEADER.lower()}

def test_the_headers_on_the_wire(tmp_path, probe_site) -> None:
    result = run_probe(write_probe_run(tmp_path), probe_site)
    for r in probe_site.received:
        headers = {n.lower(): v for n, v in r.headers}
        assert headers["accept-encoding"] == "gzip, deflate, br"
        assert "connection" not in headers
        assert headers["user-agent"] == "Mozilla/5.0 (probe test)"
    on_wire = {n.lower() for r in probe_site.received for n, _ in r.headers}
    listed = {n.lower() for o in result.outcomes if isinstance(o, ProbeResponse) for n in o.headers_sent}
    assert on_wire == listed

def test_a_429_stops_the_run(tmp_path, probe_site) -> None:
    run_probe(write_probe_run(tmp_path), probe_site)
    assert probe_site.received[-1].path == "/api/slow-down"

def test_an_off_scope_redirect_is_not_requested(tmp_path, probe_site) -> None:
    run_probe(write_probe_run(tmp_path), probe_site)  # _Refuse would raise AssertionError on elsewhere.example
    assert [r.path for r in probe_site.received].count("/promo") == 1

def test_a_failed_request_does_not_stop_the_run(tmp_path, probe_site) -> None:
    run_probe(write_probe_run(tmp_path), probe_site)
    paths = [r.path for r in probe_site.received]
    assert paths.index("/api/hangup") < paths.index("/api/big")

def test_https_proxy_is_handed_to_the_transport(tmp_path, probe_site, monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.myshop.example:3128")
    result = run_probe(write_probe_run(tmp_path), probe_site)
    assert requests.utils.select_proxy("https://myshop.example/api/me", probe_site.proxies_seen[0]) == "http://proxy.myshop.example:3128"
    assert all(o.proxy_used for o in result.outcomes if isinstance(o, ProbeResponse))

def test_a_host_in_no_proxy_goes_direct(tmp_path, probe_site, monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.myshop.example:3128")
    monkeypatch.setenv("NO_PROXY", "myshop.example")
    result = run_probe(write_probe_run(tmp_path), probe_site)
    assert requests.utils.select_proxy("https://myshop.example/api/me", probe_site.proxies_seen[0]) is None
    assert not any(o.proxy_used for o in result.outcomes if isinstance(o, ProbeResponse))

def test_a_netrc_adds_no_authorization(tmp_path, probe_site, monkeypatch) -> None:
    netrc = tmp_path / "home" / ".netrc"
    netrc.parent.mkdir()
    netrc.write_text("machine myshop.example login ada password secret\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("HOME", str(netrc.parent))
    monkeypatch.setenv("NETRC", str(netrc))
    run_probe(write_probe_run(tmp_path), probe_site)
    assert all("authorization" not in {n.lower() for n, _ in r.headers} for r in probe_site.received)

def test_at_most_five_redirects_are_followed(tmp_path, probe_site) -> None:
    d, entries = probe_digest(write_probe_run(tmp_path))
    me = select(d, entries, set(), limit=1).items[0]
    loop = ProbeItem(recording=me.recording, url="https://myshop.example/loop", headers=me.headers, body=None)
    (outcome,) = send(ProbePlan(host="myshop.example", items=(loop,), skipped=(), scope_root=primary_scope_root(d)), session_factory=probe_site.session, delay=0)
    assert [r.path for r in probe_site.received] == ["/loop"] * 6
    assert isinstance(outcome, ProbeResponse) and outcome.final_status == 302

def test_requests_are_a_delay_apart(tmp_path, probe_site) -> None:
    d, entries = probe_digest(write_probe_run(tmp_path))
    waits: list[float] = []
    send(select(d, entries, secret_values(d, entries), limit=3), session_factory=probe_site.session, delay=0.25, sleep=waits.append)
    assert waits == [0.25, 0.25]

def test_request_json_agrees_with_runtime_catches(tmp_path, probe_site) -> None:
    """The stub comments rest on this: request_json raises SessionRejectedError exactly
    where runtime_catches says it does, on the same server answers."""
    result = run_probe(write_probe_run(tmp_path), probe_site)
    site_requests = SiteRequests(probe_site.session(), "myshop", "https://myshop.example")
    checked = set()
    for entry in result.entries:
        expected = runtime_raises(entry, "request_json")
        if entry.method != "GET" or expected is None:
            continue
        with pytest.raises(getattr(graftpunk.exceptions, expected)):
            site_requests.json("GET", PATHS[entry.entry_index])
        checked.add((entry.probe_class, entry.login_signal))
    assert checked == {("rejected", None), ("login_page", "login_form"), ("login_page", "auth_path"), ("html_for_non_html", None)}

def test_request_text_agrees_with_runtime_catches(tmp_path, probe_site) -> None:
    """The same pin for request_text stubs: it raises SessionRejectedError only where
    runtime_catches(entry, "request_text") says so, and returns the page otherwise."""
    result = run_probe(write_probe_run(tmp_path), probe_site)
    site_requests = SiteRequests(probe_site.session(), "myshop", "https://myshop.example")
    for entry in result.entries:
        if entry.method != "GET" or entry.probe_class not in ("rejected", "login_page"):
            continue
        if runtime_catches(entry, "request_text"):
            with pytest.raises(SessionRejectedError):
                site_requests.text("GET", PATHS[entry.entry_index])
        else:
            assert isinstance(site_requests.text("GET", PATHS[entry.entry_index]), str)
```

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_observe_probe_send.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'graftpunk.observe.probe'`.

- [ ] **Step 2: Implement `send`, `_fetch`, `default_session`, and `finish` in `observe/probe.py`.** Close each response after its body is read or its redirect taken.

- [ ] **Step 3: Run the tests.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_observe_probe_send.py tests/unit/test_har_layering.py`
Expected: PASS. Then the full gate.

- [ ] **Step 4: Commit.**

```bash
git add src/graftpunk/observe/probe.py tests/unit/probe_site.py tests/unit/test_observe_probe_send.py tests/unit/conftest.py
git commit -m "feat: send replays a probe plan without cookies or credentials, one request at a time"
```

### Task 7: The file

**Files:**
- Modify: `src/graftpunk/contracts.py` (`Surface`, `LOGGED_OUT_SCHEMA`, `_CURRENT`, `__all__`, module docstring)
- Modify: `src/graftpunk/har/logged_out.py`, `src/graftpunk/observe/probe.py`
- Test: `tests/unit/test_logged_out_file.py`; modify `tests/unit/test_contracts.py`

**Interfaces:**
- Produces in `contracts.py`: `Surface = Literal["endpoints", "info", "logged_out", "sidecar"]`, `LOGGED_OUT_SCHEMA: Final = 1`, `_CURRENT["logged_out"] = LOGGED_OUT_SCHEMA`; not in `CLI_SURFACES`.
- Consumes: `LoggedOutEntry`, `RunFacts`, `run_facts` (Task 3); `LoggedOut` (Task 4); `RowRef` (Task 1); `run_probe`, `probe_site`, `write_probe_run` (Tasks 5 and 6).
- Produces in `har/logged_out.py`: `LOGGED_OUT_FILE: Final = "logged-out.json"`; `Ignored(line: str)`; `to_json(entries: Sequence[LoggedOutEntry], facts: RunFacts, *, probed_at: datetime) -> dict[str, Any]` returning the whole document, `{"schema": current_schema("logged_out"), "probed_at": probed_at.isoformat(timespec="seconds"), "headers_sent": list(facts.headers_sent), "proxy_used": facts.proxy_used, "entries": [...]}` (`headers_sent` written as `run_facts` reduced it; each entry with every key always present: `endpoint_key`, `entry_index`, `method`, `graphql`, `recorded_size`, `class`, `login_signal`, `not_probed`, `first_status`, `location` (`{"scheme", "host", "path"}` or null), `final_status`, `media_type`, `body_length`, `offsite_host`, `emptied_paths`, `emptied_count`); `read_logged_out(run_dir: Path) -> LoggedOut | Ignored | None`; `join(entries: Iterable[LoggedOutEntry], rows: Iterable[RowRef]) -> tuple[dict[int, LoggedOutEntry], int]` (keyed by `RowRef.position`; an entry goes to every row with its `entry_index`, else to every row whose `key` equals its `endpoint_key`, else counts as unjoined; an `entry_index` of None never matches by index).
- Produces in `observe/probe.py`: `write_logged_out(run_dir: Path, entries: Sequence[LoggedOutEntry], facts: RunFacts, *, now: datetime | None = None) -> Path`, writing `json.dumps(to_json(entries, facts, probed_at=now or datetime.now(UTC)), indent=2, sort_keys=True) + "\n"` with `write_private_file` and returning the path. The reader and the document builder sit in one module; `write_logged_out` only serializes and writes.
- `Ignored` lines, exact: a missing or unknown schema gives `logged-out.json is ignored: its schema is missing or not one this graftpunk reads (a newer graftpunk wrote it, or it was edited); run gp observe probe again to replace it.`; anything else that does not read gives `logged-out.json is ignored: it cannot be read as a logged-out probe (<exception class name>); run gp observe probe again to replace it.`

- [ ] **Step 1: Write the failing tests.**

```python
# tests/unit/test_contracts.py additions
def test_the_logged_out_file_is_versioned_and_not_read_through_the_cli() -> None:
    assert current_schema("logged_out") == LOGGED_OUT_SCHEMA == 1
    assert "logged_out" not in cli_contracts()
    assert written_schemas("logged_out") == (1,)
    assert contract_mismatch("logged_out", 1) == ("logged_out: graftpunk versions it, but it is not read through the gp CLI, so there is no contract to check.")
```

```python
# tests/unit/test_logged_out_file.py
_ENTRY = LoggedOutEntry("GET /api/me", 0, "GET", False, 30, probe_class="rejected", first_status=401, final_status=401, media_type="application/json", body_length=24)
_SKIP = LoggedOutEntry("GET /logout", 16, "GET", False, 0, not_probed="logout_url")
_RESP = ProbeResponse(401, "", 401, "https://myshop.example/api/me", "application/json", '{"error": "x"}', 14, headers_sent=("User-Agent", "Host", "accept-encoding"), proxy_used=False)

def test_the_file_round_trips(tmp_path: Path) -> None:
    path = write_logged_out(tmp_path, (_ENTRY, _SKIP), run_facts((_RESP,)), now=datetime(2026, 11, 27, tzinfo=UTC))
    assert path == tmp_path / LOGGED_OUT_FILE
    read = read_logged_out(tmp_path)
    assert isinstance(read, LoggedOut)
    assert read.entries == (_ENTRY, _SKIP)
    assert read.schema == current_schema("logged_out")
    assert read.probed_at == "2026-11-27T00:00:00+00:00"
    assert {n.lower() for n in read.headers_sent} == {"user-agent", "host", "accept-encoding"}
    assert json.loads(path.read_text())["entries"][0]["class"] == "rejected"

def test_the_file_is_private(tmp_path: Path) -> None:
    assert stat.S_IMODE(write_logged_out(tmp_path, (_ENTRY,), run_facts((_RESP,))).stat().st_mode) == 0o600

def test_no_file_reads_as_none(tmp_path: Path) -> None:
    assert read_logged_out(tmp_path) is None

@pytest.mark.parametrize("schema", [{}, {"schema": 0}, {"schema": 2}, {"schema": "1"}], ids=["missing", "zero", "newer", "text"])
def test_an_unknown_schema_is_ignored_with_one_line(tmp_path: Path, schema: dict[str, object]) -> None:
    doc = json.loads(write_logged_out(tmp_path, (_ENTRY,), run_facts((_RESP,))).read_text())
    del doc["schema"]
    (tmp_path / LOGGED_OUT_FILE).write_text(json.dumps({**doc, **schema}))
    read = read_logged_out(tmp_path)
    assert isinstance(read, Ignored)
    assert read.line.startswith("logged-out.json is ignored: its schema is missing or not one this graftpunk reads")
    assert "\n" not in read.line

@pytest.mark.parametrize("text", ["{not json", '{"schema": 1, "entries": [{"class": "sideways"}]}', '{"schema": 1}', "[]"])
def test_a_file_that_does_not_read_is_ignored(tmp_path: Path, text: str) -> None:
    (tmp_path / LOGGED_OUT_FILE).write_text(text)
    read = read_logged_out(tmp_path)
    assert isinstance(read, Ignored) and read.line.startswith("logged-out.json is ignored: it cannot be read as a logged-out probe (")

def test_join_by_har_index_then_key() -> None:
    rows = [RowRef(0, 0, "GET /api/me"), RowRef(1, 7, "GET /api/catalog"), RowRef(2, None, "GET /api/x")]
    moved = replace(_ENTRY, endpoint_key="GET /api/me/v2")          # key changed, index still 0
    by_key = replace(_ENTRY, entry_index=99, endpoint_key="GET /api/catalog")
    lost = replace(_ENTRY, entry_index=98, endpoint_key="GET /gone")
    joined, unjoined = join([moved, by_key, lost], rows)
    assert joined == {0: moved, 1: by_key}
    assert unjoined == 1

def test_the_file_holds_no_body_cookie_header_value_or_proxy_url(tmp_path: Path, probe_site, monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://ada:hunter2@proxy.myshop.example:3128")
    run_dir = write_probe_run(tmp_path)
    result = run_probe(run_dir, probe_site)
    text = write_logged_out(run_dir, result.entries, run_facts(result.outcomes)).read_text()
    for needle in (SESSION_VALUE, JWT, "web-7", "login required", "Print preview", "Ada", "proxy.myshop.example", "hunter2", "ref=promo", "Mozilla/5.0"):
        assert needle not in text, needle
    assert json.loads(text)["proxy_used"] is True

def test_the_listed_headers_are_the_ones_the_server_saw(tmp_path: Path, probe_site) -> None:
    run_dir = write_probe_run(tmp_path)
    result = run_probe(run_dir, probe_site)
    listed = json.loads(write_logged_out(run_dir, result.entries, run_facts(result.outcomes)).read_text())["headers_sent"]
    assert {n.lower() for n in listed} == {n.lower() for r in probe_site.received for n, _ in r.headers}
```

The schema parametrisation builds four files by hand: no `schema` key, then `0`, `2`, and `"1"`; write it as four explicit dictionaries if the one-liner above reads badly.

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_logged_out_file.py tests/unit/test_contracts.py`
Expected: FAIL with `ImportError: cannot import name 'LOGGED_OUT_SCHEMA'`.

- [ ] **Step 2: Implement the contracts surface, `to_json`, `read_logged_out` (with an `isinstance(doc, dict)` check that raises `TypeError` first, then `refuse_unknown_schema("logged_out", doc.get("schema"))`, then a parse that checks each Literal field against its tuple and each type, raising on anything else), `join`, and `write_logged_out`.** The reader catches `UnknownSchemaError` first (it subclasses `ValueError`, so the order decides which line prints) for the schema line and `(OSError, ValueError, TypeError, KeyError, RecursionError)` for the other; it never echoes file content.

- [ ] **Step 3: Run the tests.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_logged_out_file.py tests/unit/test_contracts.py tests/unit/test_har_layering.py`
Expected: PASS. Then the full gate.

- [ ] **Step 4: Commit.**

```bash
git add src/graftpunk/contracts.py src/graftpunk/har/logged_out.py src/graftpunk/observe/probe.py tests/unit/test_logged_out_file.py tests/unit/test_contracts.py
git commit -m "feat: logged-out.json, its versioned reader, the row join, and the private writer"
```

### Task 8: How the digest states it

**Files:**
- Modify: `src/graftpunk/har/digest.py` (`DigestSource` at 300-330, `Endpoint` at 375-530, `RunDigest` at 641-756, the end of `digest()` where `RunDigest(...)` is built)
- Modify: `src/graftpunk/har/report.py` (`_endpoint_block`, `render_markdown`, `_projected_endpoint`, the `endpoints_projection` docstring)
- Test: `tests/unit/test_digest_logged_out.py`

**Interfaces:**
- Consumes: `LOGGED_OUT_FILE`, `read_logged_out`, `join`, `summarize`, `describe`, `describe_summary`, `Ignored`, `LoggedOutEntry`, `LoggedOutSummary` (Tasks 3, 4, 7); `RowRef` (Task 1).
- Produces: `DigestSource.logged_out: Path | None = field(default=None, metadata={OMIT_EMPTY: True})`, set by `from_run_dir` to `run_dir / LOGGED_OUT_FILE` when that is a file that resolves inside the run directory (the rule `page_source` already follows, factored into one private helper both sidecars use, with the same logged warning for one that resolves outside); `Endpoint.logged_out: LoggedOutEntry | None = field(default=None, metadata={OMIT_EMPTY: True})`; `RunDigest.logged_out_summary: LoggedOutSummary | None = field(default=None, metadata={OMIT_EMPTY: True})`; `RunDigest.logged_out_ignored: Ignored | None = field(default=None, repr=False, metadata={INTERNAL: True})`; private `_with_logged_out(source: DigestSource, endpoints: tuple[Endpoint, ...]) -> tuple[tuple[Endpoint, ...], LoggedOutSummary | None, Ignored | None]`, called on `literal_endpoints + _family_endpoints(literal_endpoints, merged)` (bound to a name first, `digest.py:4521` (`endpoints=literal_endpoints + _family_endpoints(`)) immediately before `RunDigest(...)` is built: no file gives the input unchanged; `Ignored` passes through; otherwise `join(read.entries, [RowRef(i, e.fixture_entry_index, e.key) for i, e in enumerate(endpoints) if not e.family_members])`, each joined row gets `replace(e, logged_out=entry)`, and the summary is `summarize(read, unjoined=unjoined)`.
- Report: `_endpoint_block` appends `f"- {describe(endpoint.logged_out)}"` just before the `- examples:` line. `render_markdown` adds, after the Endpoints block and before `## Shared values`, `## Logged out` followed by `- <line>` for each `describe_summary` line, or `- <ignored.line>`, then a blank line; nothing when the run was not probed. `_projected_endpoint` adds `logged_out` only when the entry has a `probe_class`: `{"class", "login_signal", "final_status", "media_type", "emptied_paths"}` built field by field. The projection's schema rule is unchanged.

- [ ] **Step 1: Write the failing tests.** Fixture `probed(tmp_path, probe_site)`: `run_dir = write_probe_run(tmp_path)`, `result = run_probe(run_dir, probe_site)`, `write_logged_out(run_dir, result.entries, run_facts(result.outcomes))`, returns `run_dir`. `_digest(run_dir)` is `digest(DigestSource.from_run_dir(run_dir, session="myshop", run_id="run-1"))`.

```python
def test_the_source_finds_the_file(probed) -> None:
    assert DigestSource.from_run_dir(probed, session="myshop", run_id="run-1").logged_out == probed / "logged-out.json"

def test_a_file_resolving_outside_the_run_is_not_read(probed, tmp_path) -> None:
    outside = tmp_path / "outside-logged-out.json"
    outside.write_bytes((probed / "logged-out.json").read_bytes())
    (probed / "logged-out.json").unlink()
    (probed / "logged-out.json").symlink_to(outside)
    assert DigestSource.from_run_dir(probed, session="myshop", run_id="run-1").logged_out is None
    assert "- logged out:" not in render_markdown(_digest(probed))

def test_a_probed_endpoint_block_carries_its_line(probed) -> None:
    text = render_markdown(_digest(probed))
    assert "- logged out: 401 application/json, rejected" in text
    assert "- logged out: 302 to /login, then 200 text/html, login_page (login_form)" in text
    assert "- logged out: 200 application/json, empty_data (data.viewer, data.orders)" in text
    assert "- logged out: not probed (secret_value)" in text

def test_the_logged_out_section_prints_the_summary(probed) -> None:
    d = _digest(probed)
    text = render_markdown(d)
    section = text[text.index("## Logged out"):]
    for line in describe_summary(d.logged_out_summary):
        assert f"- {line}" in section

def test_json_carries_the_entry_and_the_summary(probed) -> None:
    rendered = json.loads(render_json(_digest(probed)))
    me = next(e for e in rendered["endpoints"] if e["template"] == "/api/me")
    assert me["logged_out"]["probe_class"] == "rejected"
    assert rendered["logged_out_summary"]["suggested"]["endpoint_key"] == "GET /api/me"
    assert "logged_out_ignored" not in rendered

def test_endpoints_json_carries_logged_out_on_probed_entries_only(probed) -> None:
    projected = endpoints_projection(_digest(probed))
    me = next(e for e in projected["endpoints"] if e["template"] == "/api/me")
    assert me["logged_out"] == {"class": "rejected", "login_signal": None, "final_status": 401, "media_type": "application/json", "emptied_paths": []}
    logout = next(e for e in projected["endpoints"] if e["template"] == "/logout")
    assert "logged_out" not in logout

def test_a_schema_1_run_stays_schema_1(tmp_path, probe_site) -> None:
    # write_probe_run, drop every POST /graphql and GET /graphql entry, probe, write the file
    assert endpoints_projection(_digest(run_dir))["schema"] == 1
    assert any("logged_out" in e for e in endpoints_projection(_digest(run_dir))["endpoints"])

def test_a_newer_schema_is_ignored_with_one_line(probed) -> None:
    path = probed / "logged-out.json"
    doc = json.loads(path.read_text())
    doc["schema"] = doc["schema"] + 1
    path.write_text(json.dumps(doc))
    d = _digest(probed)
    text = render_markdown(d)
    assert text.count("logged-out.json is ignored") == 1
    assert "- logged out:" not in text
    assert all(e.logged_out is None for e in d.endpoints)

def test_a_file_that_does_not_read_is_ignored(probed) -> None:
    (probed / "logged-out.json").write_text("{cut")
    assert "logged-out.json is ignored: it cannot be read" in render_markdown(_digest(probed))

def test_an_entry_whose_key_changed_still_joins_by_index(probed) -> None:
    path = probed / "logged-out.json"
    doc = json.loads(path.read_text())
    for entry in doc["entries"]:
        if entry["entry_index"] == ME:
            entry["endpoint_key"] = "GET /api/me/old"
    path.write_text(json.dumps(doc))
    me = next(e for e in _digest(probed).endpoints if e.template == "/api/me")
    assert me.logged_out is not None and me.logged_out.endpoint_key == "GET /api/me/old"

def test_unjoined_entries_print_one_warning(probed) -> None:
    path = probed / "logged-out.json"
    doc = json.loads(path.read_text())
    doc["entries"].append({**doc["entries"][0], "entry_index": 999, "endpoint_key": "GET /gone"})
    path.write_text(json.dumps(doc))
    text = render_markdown(_digest(probed))
    assert text.count("warning: 1 logged-out entry matches no endpoint of this digest") == 1

def test_removing_the_file_renders_the_run_as_before(tmp_path, probe_site) -> None:
    run_dir = write_probe_run(tmp_path)
    before = {f.__name__: f(_digest(run_dir)) for f in (render_markdown, render_json, render_endpoints_json)}
    result = run_probe(run_dir, probe_site)
    write_logged_out(run_dir, result.entries, run_facts(result.outcomes)).unlink()
    assert {f.__name__: f(_digest(run_dir)) for f in (render_markdown, render_json, render_endpoints_json)} == before
```

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_digest_logged_out.py`
Expected: FAIL with `AttributeError: 'DigestSource' object has no attribute 'logged_out'`.

- [ ] **Step 2: Implement the fields, `_with_logged_out`, and the three report changes.** Add `logged_out` to the `endpoints_projection` docstring: added within schemas 1 and 2, on probed entries only.

- [ ] **Step 3: Run the tests, the golden, and the digest suites.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_digest_logged_out.py tests/unit/test_digest_unprobed_golden.py tests/unit/test_har_report.py tests/unit/test_har_digest.py tests/unit/test_digest_families.py tests/unit/test_digest_inline_json.py tests/unit/test_digest_after_read.py tests/unit/test_graft_references.py`
Expected: PASS. Then the full gate.

- [ ] **Step 4: Commit.**

```bash
git add src/graftpunk/har/digest.py src/graftpunk/har/report.py tests/unit/test_digest_logged_out.py
git commit -m "feat: the digest prints each endpoint's logged-out answer and the run's suggested session check"
```

### Task 9: `gp observe probe`

**Files:**
- Modify: `src/graftpunk/cli/observe_commands.py` (module docstring "all seven commands" becomes eight and names `probe`; the new command after `observe_show`)
- Test: `tests/unit/test_observe_probe_command.py`

**Interfaces:**
- Consumes: `resolve_run`, `_refuse_recording`; `DigestSource`, `digest`; `parse_har_file`, `HARParseError`; `plan_for`, `describe_plan`, `MissingUserAgentError` (Task 5); `send`, `finish`, and `write_logged_out` through `from graftpunk.observe import probe as observe_probe` (so a test's patch of `graftpunk.observe.probe.default_session` is seen; `finish` from Task 6, `write_logged_out` from Task 7); `plan_for` and `finish` are the two halves `run_probe` shares; `describe_summary` (Task 4) and `RunDigest.logged_out_summary`, `RunDigest.logged_out_ignored` (Task 8); `RunUnreadableError`. The command imports neither `read_logged_out` nor `summarize` (Ruling 6).
- Produces: `observe_probe(ctx: typer.Context, session_name: str | None = None, run_id: str | None = None, *, yes: bool = False, limit: int = 50, delay: float = 1.0, dry_run: bool = False) -> None`, registered as `@observe_app.command("probe")`, options `--yes`, `--limit` (`min=1`), `--delay` (`min=0.0`), `--dry-run`. Help: `Replay the run's safe requests without the session and record what each endpoint answers logged out.`
- Flow, in this order and with no other logic: session from the argument or `ctx.obj["observe_session"]` (refused as `observe_show` refuses); `resolve_run`; `DigestSource.from_run_dir`; `parse_har_file(...).entries` and `digest(source)` (`FileNotFoundError` and `HARParseError` go to `_refuse_recording`); `plan = plan_for(digest, har, limit=limit)` (`RunUnreadableError` prints `Could not read the run: <message>` in red and exits 1; `MissingUserAgentError` prints its message in red and exits 1); print `describe_plan` lines; `--dry-run` exits 0; when `plan.items` is non-empty and `--yes` is absent, `typer.confirm("Send these requests?", default=False, abort=True)`; `outcomes = observe_probe.send(plan, delay=delay)`; `entries, facts = observe_probe.finish(plan, outcomes)`; `observe_probe.write_logged_out(run, entries, facts)`; print `Written: <path>`; build the digest again from the run (`digest(DigestSource.from_run_dir(run, session=session_name, run_id=run.name))`, which now reads the file just written, so the summary is checked against what is on disk) and print `describe_summary(d.logged_out_summary)`, or `d.logged_out_ignored.line` instead when that is set. Every printed line goes through `escape` with `soft_wrap=True` and `highlight=False`.

- [ ] **Step 1: Write the failing tests.** Fixture `probe_env(tmp_path, monkeypatch, probe_site)`: patches `graftpunk.cli.observe_commands.OBSERVE_BASE_DIR` to `tmp_path`, `graftpunk.observe.probe.default_session` to `probe_site.session`, clears `GRAFTPUNK_SESSION` (as `test_observe_commands.py`'s autouse fixture does; the `probe_site` fixture already clears the proxy variables), and returns `write_probe_run(tmp_path)`. App built as `test_observe_commands._build_app` builds it.

```python
def _invoke(*args: str, input: str | None = None):
    return runner.invoke(_build_app(), ["observe", "probe", "myshop", *args], input=input)

def test_dry_run_prints_the_plan_and_sends_nothing(probe_env, probe_site) -> None:
    result = _invoke("--dry-run")
    assert result.exit_code == 0, result.output
    assert "host: myshop.example" in result.output and "requests: 14, one at a time" in result.output
    assert "No cookies or credentials are sent." in result.output
    assert probe_site.received == []
    assert not (probe_env / "logged-out.json").exists()

def test_yes_probes_writes_the_file_and_prints_the_summary(probe_env, probe_site) -> None:
    result = _invoke("--yes", "--delay", "0")
    assert result.exit_code == 0, result.output
    assert (probe_env / "logged-out.json").is_file()
    assert "suggested session check: GET /api/me, rejected" in result.output
    assert "probed logged out: " in result.output
    assert SESSION_VALUE not in result.output and JWT not in result.output

def test_n_at_the_prompt_sends_nothing(probe_env, probe_site) -> None:
    result = _invoke("--delay", "0", input="n\n")
    assert result.exit_code == 1
    assert probe_site.received == [] and not (probe_env / "logged-out.json").exists()

def test_y_at_the_prompt_probes(probe_env, probe_site) -> None:
    assert _invoke("--delay", "0", input="y\n").exit_code == 0
    assert probe_site.received

def test_limit_caps_the_requests(probe_env, probe_site) -> None:
    assert _invoke("--yes", "--delay", "0", "--limit", "2").exit_code == 0
    assert [r.path for r in probe_site.received] == ["/api/me", "/graphql"]
    entries = json.loads((probe_env / "logged-out.json").read_text())["entries"]
    assert sum(e["not_probed"] == "over_limit" for e in entries) == 12

def test_the_group_session_option_names_the_run(probe_env, probe_site) -> None:
    result = runner.invoke(_build_app(), ["observe", "--session", "myshop", "--no-session", "probe", "--dry-run"])
    assert result.exit_code == 0, result.output

def test_an_unreadable_run_is_a_one_line_refusal(probe_env, probe_site) -> None:
    # give entry ORDERS's response (text/html) {"_bodyFile": "bodies/gone.html"} in network.har
    result = _invoke("--yes")
    assert result.exit_code == 1 and "Could not read the run: cannot read bodies/gone.html" in result.output
    assert probe_site.received == []

def test_a_missing_user_agent_is_a_refusal(probe_env, probe_site) -> None:
    # delete entry ME's User-Agent in network.har
    result = _invoke("--yes")
    assert result.exit_code == 1 and "holds no User-Agent" in result.output
    assert probe_site.received == []

def test_a_run_with_nothing_to_replay_writes_the_skips_without_asking(tmp_path, monkeypatch, probe_site) -> None:
    # run_dir = write_probe_run(tmp_path), then keep only the LOGOUT and DELETE_ITEM entries
    # of its network.har; patch OBSERVE_BASE_DIR and default_session as probe_env does
    result = _invoke()  # no --yes and no input: a prompt would fail the run
    assert result.exit_code == 0, result.output
    assert probe_site.received == []
    assert {e["not_probed"] for e in json.loads((run_dir / "logged-out.json").read_text())["entries"]} == {"logout_url", "method"}
    assert "suggested session check: none" in result.output

def test_probing_again_replaces_the_file(probe_env, probe_site) -> None:
    assert _invoke("--yes", "--delay", "0", "--limit", "1").exit_code == 0
    assert _invoke("--yes", "--delay", "0").exit_code == 0
    path = probe_env / "logged-out.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not any(e["not_probed"] == "over_limit" for e in json.loads(path.read_text())["entries"])
```

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_observe_probe_command.py`
Expected: FAIL with exit code 2 and `No such command 'probe'`.

- [ ] **Step 2: Implement `observe_probe`.**

- [ ] **Step 3: Run the tests and the CLI suites.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_observe_probe_command.py tests/unit/test_observe_commands.py tests/unit/test_cli.py tests/unit/test_cli_no_external_click.py`
Expected: PASS. Then the full gate.

- [ ] **Step 4: Commit.**

```bash
git add src/graftpunk/cli/observe_commands.py tests/unit/test_observe_probe_command.py
git commit -m "feat: gp observe probe records what each endpoint of a run answers without the session"
```

### Task 10: What the scaffold suggests

**Files:**
- Modify: `src/graftpunk/devtools/scaffold/render.py` (`_render_command_stub` notes loop near 1940; `_render_graphql_stub` notes at 1771-1775)
- Modify: `src/graftpunk/cli/scaffold_commands.py` (`plugin_new` after the digest; `_print_next_steps`)
- Test: `tests/unit/test_scaffold_logged_out.py`

**Interfaces:**
- Consumes: `Endpoint.logged_out`, `RunDigest.logged_out_summary`, `RunDigest.logged_out_ignored` (Task 8); `runtime_catches`, `runtime_raises` (Task 3); `describe_summary` (Task 4); `GP_FILL_MARKER` (`devtools/scaffold/policy.py`).
- Produces: private `_logged_out_notes(endpoint: Endpoint, call: Literal["request_json", "request_text"]) -> list[str]`, added to each stub's notes (the GraphQL stub passes `"request_json"`), so `gp plugin add-command` stubs carry them too. `_print_next_steps` prints `describe_summary(spec.digest.logged_out_summary)` lines when `spec.digest` is set and its `logged_out_summary` is set, and `spec.digest.logged_out_ignored.line` when `spec.digest` is set and that is set (`ScaffoldSpec.digest` is `RunDigest | None`, `devtools/scaffold/render.py:238`), before the fixture list and before its early return. `ScaffoldSpec` gains no field and `plugin_new` reads no file of its own: the digest it already builds carries both.
- Notes, exact copy. The entry's class decides whether a note is written at all (no note for `redirect_offsite`, `rate_limited`, `not_found`, `server_error`, `other`, or a not-probed entry); the exception a note names is `runtime_raises(entry, call)`'s answer, never chosen by class here. The two `UnexpectedResponseError` notes below are written when `runtime_raises(entry, call) == "UnexpectedResponseError"` and word that returned name:
  - an entry for which `runtime_catches(entry, call)` is true (`_logged_out_notes` asks it, and lists no class of its own): `Logged out, this endpoint answered <HTTP <status> | a login form>: <call> raises SessionRejectedError then, so it needs no session check of its own (gp observe probe).`
  - `login_page` with `auth_path` on `request_json`: `GP-FILL: logged out, this endpoint ends on an auth path<, <location path>,> with a page that holds no password form, so request_json raises UnexpectedResponseError there, not SessionRejectedError; catch it and raise SessionRejectedError(...) for a dead session.`
  - `login_page` (either signal) on `request_text`: `GP-FILL: logged out, this endpoint answers a login page, and request_text decides by status alone, so it returns that page on a dead session; check the text and raise SessionRejectedError(...).`
  - `empty_data`: `GP-FILL: logged out, this endpoint answers <status> with <paths> empty, which no status check sees; check it, for example: if not body["data"]["viewer"]: raise SessionRejectedError(...)` (the example from the first stored path; with none stored, `check the field that is empty logged out` in its place).
  - `graphql_error`: `GP-FILL: logged out, this operation answers with GraphQL errors and no data, which request_json returns as JSON; check it, for example: if body.get("errors") and body.get("data") is None: raise SessionRejectedError(...)`
  - `html_for_non_html` on `request_text`: `GP-FILL: logged out, this endpoint answers an HTML page where the recording held another type, and status alone will not catch a dead session here; check the text and raise SessionRejectedError(...).`
  - `html_for_non_html` on `request_json`: `GP-FILL: logged out, this endpoint answers an HTML page that is not a login form, so request_json raises UnexpectedResponseError, not SessionRejectedError, on a dead session; catch it and raise SessionRejectedError(...) for a dead session.`
  - `same_as_logged_in`: `Logged out, this endpoint answers the same shape as logged in: it is public and cannot tell a dead session (gp observe probe).`

- [ ] **Step 1: Write the failing tests.** Fixture `probed` as in Task 8; `_module(run_dir) -> str` renders `ScaffoldSpec(name="myshop", mode="new_project", backend="nodriver", base_url="https://myshop.example", digest=d)` and returns the plugin module's text; `_stub(text, name) -> str` cuts the text of one command's method out of it.

```python
def test_a_caught_endpoint_needs_no_check(probed) -> None:
    stub = _stub(_module(probed), "api_me")
    assert "request_json raises SessionRejectedError then, so it needs no session check of its own" in " ".join(stub.split())
    assert "GP-FILL: logged out" not in stub

def test_an_auth_path_login_page_names_unexpected_response_error(probed) -> None:
    stub = " ".join(_stub(_module(probed), "orders").split())
    assert f"{GP_FILL_MARKER}: logged out, this endpoint ends on an auth path" in stub
    assert "UnexpectedResponseError" in stub

def test_empty_data_writes_the_check_out(probed) -> None:
    stub = " ".join(_stub(_module(probed), "viewer").split())
    assert 'if not body["data"]["viewer"]: raise SessionRejectedError(...)' in stub

def test_graphql_errors_get_their_check(probed) -> None:
    assert "answers with GraphQL errors and no data" in " ".join(_stub(_module(probed), "cart").split())

def test_html_on_a_text_stub_says_status_will_not_catch_it(probed) -> None:
    stub = " ".join(_stub(_module(probed), "api_export").split())
    assert "return ctx.request_text(" in _stub(_module(probed), "api_export")
    assert "status alone will not catch a dead session here" in stub

def test_html_on_a_json_stub_names_unexpected_response_error(probed) -> None:
    assert "is not a login form, so request_json raises UnexpectedResponseError" in " ".join(_stub(_module(probed), "print_1").split())

def test_a_public_endpoint_says_so(probed) -> None:
    assert "it is public and cannot tell a dead session" in " ".join(_stub(_module(probed), "api_catalog").split())

def test_an_unprobed_run_renders_as_before(tmp_path) -> None:
    run_dir = write_probe_run(tmp_path)
    assert "gp observe probe" not in _module(run_dir)

def test_the_module_still_compiles(probed) -> None:
    compile(_module(probed), "plugin.py", "exec")

def test_plugin_new_prints_the_summary_lines(probed, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("graftpunk.cli.observe_commands.OBSERVE_BASE_DIR", probed.parent.parent)
    result = runner.invoke(_build_app(), ["plugin", "new", "myshop", "--from-run", "myshop", "--dir", str(tmp_path / "out")])
    assert result.exit_code == 0, result.output
    d = digest(DigestSource.from_run_dir(probed, session="myshop", run_id=probed.name))
    for line in describe_summary(d.logged_out_summary):
        assert line in " ".join(result.output.split())

def test_the_digest_and_plugin_new_print_the_same_suggested_check(probed, monkeypatch, tmp_path) -> None:
    # gp observe digest myshop and gp plugin new myshop --from-run myshop on the same run
    def suggested(text: str) -> str:
        return next(line.strip(" -") for line in text.splitlines() if "suggested session check:" in line)
    assert suggested(digest_output) == suggested(plugin_new_output)

def test_an_ignored_file_prints_its_line_on_plugin_new(probed, monkeypatch, tmp_path) -> None:
    (probed / "logged-out.json").write_text("{cut")
    result = runner.invoke(...)  # as above
    assert result.exit_code == 0 and "logged-out.json is ignored" in result.output
```

The `plugin new` invocations build the app as `tests/unit/test_scaffold_cli.py::_build_app` does; the `gp observe digest myshop` output comes from an app that also mounts `observe_app` (as `tests/unit/test_observe_commands.py::_build_app` does), on the same patched `OBSERVE_BASE_DIR`. The command names in `_stub` calls are the ones `_default_name` derives; confirm each in the rendered module on the first run and correct the literal in the test, never the renderer.

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_scaffold_logged_out.py`
Expected: FAIL on the first assertion of each stub test (no logged-out note rendered), and on the summary-line assertions of the CLI tests (plugin new prints no logged-out lines yet).

- [ ] **Step 2: Implement `_logged_out_notes` and the `_print_next_steps` change (no `ScaffoldSpec` change, no new read in `plugin_new`).** Notes go through `wrapped_comment_lines(note, indent=len(L2))` like the other notes.

- [ ] **Step 3: Run the tests and the scaffold suites, the frozen goldens included.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_scaffold_logged_out.py tests/unit/test_scaffold_cli.py tests/unit/test_digest_families.py tests/unit/test_digest_inline_json.py tests/unit/test_digest_after_read.py`
Expected: PASS. Then the full gate.

- [ ] **Step 4: Commit.**

```bash
git add src/graftpunk/devtools/scaffold/render.py src/graftpunk/cli/scaffold_commands.py tests/unit/test_scaffold_logged_out.py
git commit -m "feat: gp plugin new writes a session check note per stub from the logged-out probe"
```

### Task 11: Documentation, the skill, and the changelog

**Files:**
- Modify: `docs/PLUGIN_DEVELOPMENT.md` (a new `### What a dead session answers` under `## Understand`, after the digest options paragraph at about line 400)
- Modify: `skills/graft/SKILL.md` (step 3 and the sentence near line 103 naming where live calls happen), `skills/graft/references/commands.md` (Understand block; the allow-rules paragraph), `skills/graft/references/digest.md`
- Modify: `.claude-plugin/plugin.json` (`0.1.41` to `0.1.42`)
- Modify: `README.md` (the "From recording to plugin" block, lines 433-437)
- Modify: `CHANGELOG.md` (a `## [Unreleased]` section above `## [1.46.1]`)

**Interfaces:**
- Consumes: the digest lines of Task 8; the command and options of Task 9; the stub notes of Task 10.

- [ ] **Step 1: The guide.** The new subsection says, in this order: what the probe is for (learn what each endpoint answers without the session, so the plugin can tell a dead session from a live one); `gp observe probe myshop --dry-run` and `gp observe probe myshop`, with `--yes`, `--limit N` (50), `--delay SECONDS` (1.0); which requests are replayed (one per row; GETs off auth, logout and the listed action segments; GraphQL POSTs whose every operation is a query; never a mutation, a mixed document, or a persisted query) and which are skipped and why; what is sent and never sent (the header lists from Global Constraints, no cookies, proxies from the environment (`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`), or on macOS and Windows from the system proxy settings when none is set, as requests chooses them, `~/.netrc` unused); the stops (429, or 503 with `Retry-After`); that `logged-out.json` (0600) holds no body, header value, or query value; the eleven classes in one list with a clause each; the digest's `- logged out:` line and `## Logged out` section; the stub notes; and the bot-defence warning. Every `gp` invocation in it must pass `tests/unit/test_plugin_development_guide.py`.
- [ ] **Step 2: The skill.** `commands.md` Understand block gains `gp observe probe <session> <run> --dry-run` and `gp observe probe <session> <run> --yes`; the allow-rules paragraph says none is offered for `gp observe probe`, which sends requests to the live site. `SKILL.md` step 3, after the user's keep, rename, or drop answer and before scaffolding: ask in words "send each kept endpoint's recorded request to the live site once, without cookies or credentials, to learn what a dead session gets?"; on yes run the probe's `--dry-run` line, show its plan, then run its `--yes` line; on no, skip it. The sentence near line 103 that names the kick-the-tires step as the only live calls names the probe too. `digest.md`: after the paragraph ending "`content_type` and `shape`, never the call.", one sentence: after a probe, a row's `logged_out.class` says what a dead session gets; show it as a column. `digest.md` is at 119 lines and `test_each_reference_stays_short` requires fewer than 120: tighten the worked example's three-line opening sentence to two lines without changing what it says, so `wc -l skills/graft/references/digest.md` prints at most 119. No run of eight words may repeat the guide (`test_no_run_of_eight_words_from_the_guide`). Bump `.claude-plugin/plugin.json` to `0.1.42`.
- [ ] **Step 3: README and changelog.** README: add `gp observe probe mybank --dry-run` between the digest and `gp plugin new` lines of the block, and one sentence before the block naming it as the optional logged-out check that feeds the stubs' session-check notes, linking the guide's new subsection. CHANGELOG `## [Unreleased]`: an `### Added` list with `gp observe probe` (what it sends, the file, the defaults), the digest's `logged out` line and section and the `logged_out` field of `--json` and `--endpoints-json` (optional, within the current endpoints schema), the stub notes, `graftpunk.har.logged_out`, `graftpunk.har.probe_select`, `graftpunk.har.model`, `is_auth_path`, `is_logout_path`, `in_primary_scope`, `host_in_scope`, `primary_scope_root`, `rejected_status`, `is_json_media_type`, `document_definitions`, and the `logged_out` contracts surface; and an `### Upgrading` note that a run without `logged-out.json` digests and scaffolds byte for byte as before, and that the graft skill is 0.1.42.
- [ ] **Step 4: Run the documentation suites, the skill version check, and the dash check.**

Run: `NO_COLOR=1 PYTHONDONTWRITEBYTECODE=1 uv run -p 3.12 --all-extras pytest -q -rf -n 4 tests/unit/test_plugin_development_guide.py tests/unit/test_guide_harness.py tests/unit/test_graft_references.py tests/unit/test_graft_consent.py tests/unit/test_skill_version_script.py`
Expected: PASS.

Run: `scripts/check-skill-version.sh main`
Expected: exit 0, naming the bump to 0.1.42.

Run: `git diff -U0 origin/main -- docs/PLUGIN_DEVELOPMENT.md README.md CHANGELOG.md skills/graft/SKILL.md skills/graft/references/ docs/superpowers/plans/2026-11-27-logged-out-probe.md | python3 -c "import sys; bad=[l for l in sys.stdin if l.startswith('+') and ('\u2013' in l or '\u2014' in l)]; print(''.join(bad), end=''); sys.exit(1 if bad else 0)"`
Expected: no output. Then the full gate.

- [ ] **Step 5: Commit.**

```bash
git add docs/PLUGIN_DEVELOPMENT.md skills/graft/SKILL.md skills/graft/references/commands.md skills/graft/references/digest.md .claude-plugin/plugin.json README.md CHANGELOG.md
git commit -m "docs: gp observe probe in the guide, the graft skill, the README and the changelog"
```
