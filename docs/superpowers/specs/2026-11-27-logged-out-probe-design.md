---
type: spec
validated:
  sha: ccb86739c278294a8feb031b8ed5f52134c67fb2
  date: 2026-11-28T04:09:13Z
  reviewers: [fact-check, solid-hygiene]
  base_current: true
  behind_default: 0
  findings:
    critical: 2
    important: 1
    medium: 7
    low: 7
    nitpick: 1
  net_negative_raised: 0
  net_negative_addressed: 0
  net_negative_remaining: 0
---

# Logged-out answers per endpoint: `gp observe probe` (#376)

Paths are under `src/graftpunk/` unless they say otherwise. The repository owner decided the seven open questions of the design posted on #376 on 2026-11-27; the decisions are folded in below and listed at the end.

## Goal

A plugin author learns, from a recording, what each endpoint answers when the session is missing, so the generated plugin can tell a dead session from a live one. Today `gp plugin new` says nothing about that, and a dead session is caught only by status, by `request_json` reading a login page, or by code the author writes.

## What exists

- `gp observe` is a Typer group in `cli/observe_commands.py` with `go`, `interactive`, `digest`, `fixtures`, `list`, `show`, and `clean`. The group callback resolves a session name, or with `--no-session` takes `--session` only as the run's directory name.
- A run lives at `<observe dir>/<session slug>/<run id>/` (`observe/storage.py`): `network.har`, `metadata.json`, `bodies/`, `screenshots/`, `snapshots/`, `events.jsonl`, `console.jsonl`, and `page-source.html`. The directory is 0700 and every file 0600 (`PRIVATE_FILE_MODE`; most through `write_private_file`, `network.har` through a 0600 temporary file renamed into place). `network.har` holds request headers, the `Cookie` header included, in plaintext.
- The digest is `har/digest.py`: `DigestSource.from_run_dir` names the files it reads, and `digest()` builds a `RunDigest` of `Endpoint` rows. Each row keeps `statuses`, `content_type`, `shape`, `falsy_first_response`, and `fixture_entry_index`, the HAR index of the recording the generator uses. `har/report.py` renders text (`render_markdown`, `_endpoint_block`), full JSON (`render_json`), and the versioned projection (`endpoints_projection`, `_projected_endpoint`). Fields marked `OMIT_EMPTY` are left out when empty. The endpoints schema is 2 (`contracts.py`, `ENDPOINTS_SCHEMA`), written as 1 when no row carries a GraphQL operation.
- GraphQL detection is `har/graphql.py`. `document_operation` returns the kind of the first operation definition only; `operations_in` reads a JSON body or a batch; a persisted query sent by hash has kind `persisted` (`operation_kind`).
- Dead-session detection is runtime only, in `plugins/site_requests.py` (`SiteRequests`, which `request_json` and `request_text` in `plugins/cli_plugin.py` delegate to): 401 and 403 raise `SessionRejectedError` (`error_for_status`); `request_json` also raises it for a non-JSON 2xx that `is_login_document` (`har/documents.py`) reads as a login page; `request_text` decides by status alone. `LoginConfig` (`plugins/cli_plugin.py`) has no session-check field.
- `gp plugin new` (`cli/scaffold_commands.py`) digests the run, renders stubs (`devtools/scaffold/render.py`, with `GP-FILL` notes), and prints next steps (`_print_next_steps`).

## Structure

The code splits along the package layering that exists today: `har/` is the pure layer over recorded files and holds no import of `observe/` (directly; importing the `graftpunk` package itself loads `graftpunk.observe`); `observe/` records and does I/O and depends on `har/`.

`har/logged_out.py` (new, pure) owns the vocabulary, the file's reading, classification, and the ranking:

- `ProbeClass`, `LoginSignal` (`login_form` or `auth_path`, set only on a `login_page` entry), and `NotProbedReason`: `Literal` types naming every class, login signal, and reason. Every consumer branches on these fields; the file stores only these typed fields (with the emptied paths), and every display line comes from one of two functions here: `describe(entry)` for an entry and `describe_summary(summary)` for a run, which returns the count line, the suggested-check line, and the bot-defence warning. Nothing else words the digest's and the command line's display text. The scaffold owns the wording of the stub comments it generates, and `Ignored` carries its own line. `har/digest.py`, `har/report.py`, and the scaffold import them and match no string literal of their own.
- `LoggedOut` and `LoggedOutEntry`: the file's types. `Endpoint.logged_out` is typed `LoggedOutEntry | None`.
- `classify(response, recorded) -> LoggedOutEntry`: decides the class from the response facts and the logged-in recording.
- `summarize(logged_out) -> LoggedOutSummary`: the only place the ranking and the run-level warnings live. It holds the count per class; the suggested check, which is the probed GET with the smallest recorded body for which `runtime_catches` is true, else the `empty_data` GraphQL query with the fewest emptied paths, else none; and the bot-defence warning when every probed endpoint is `rejected`. The digest's `## Logged out` section, `gp plugin new`'s `_print_next_steps`, and the probe command's closing line all print `describe_summary`'s lines and compute and word nothing themselves.
- `runtime_catches(entry) -> bool`: true for `rejected` and for `login_page` with signal `login_form`, the cases `request_json` already raises `SessionRejectedError` for. `summarize` and the scaffold both use it, and the runtime cross-check test is written against it.
- `ProbeResponse`: the response facts `send` produces and `classify` reads, declared here so `har/` imports nothing from `observe/`.
- `join(entries, rows: Iterable[RowRef]) -> tuple[dict[int, LoggedOutEntry], int]`: maps entries onto rows by HAR index, then by `endpoint_key`, and returns the count that joined neither way. `RowRef` (in `har/model.py`) holds a row's position, `fixture_entry_index`, and key as plain values, so `join` reads no digest type; the digest builds the refs and only attaches the result.
- `LOGGED_OUT_FILE = "logged-out.json"`: the file name, used by the reader, the writer, and `DigestSource`.
- `read_logged_out(run_dir) -> LoggedOut | Ignored | None`: the file's only reader; `None` when there is no file. It calls `refuse_unknown_schema("logged_out", ...)`; on `UnknownSchemaError` it returns `Ignored(line)`, whose line says the file's schema is missing or not one this graftpunk reads (a newer graftpunk wrote it, or it was edited) and that it is ignored. The digest prints that line and renders the run as unprobed, deciding nothing.

`har/logged_out.py` is a leaf under the digest: it imports only `har/model.py`, `har/paths.py` (`printable_name`, `is_auth_path`), `har/documents.py` (`is_login_document`), and `contracts.py`. `ShapeNode`, `endpoint_key`, the field-metadata keys `OMIT_EMPTY` and `INTERNAL`, and the new `RowRef` move from `har/digest.py` into a small `har/model.py`. The new modules import them from `har/model.py`; `har/digest.py` keeps re-exporting the four existing names for the code that already imports them there, marked in a comment as kept for compatibility, so no existing import changes in this feature. `har/digest.py` imports `har/logged_out.py` and never the reverse.

`har/probe_select.py` (new, pure) sits above the digest and imports it and `har/graphql.py`:

- `select(digest, har, secret_values) -> ProbePlan`: the replay list and the skip list with reasons.
- `describe_plan(plan) -> list[str]`: the lines `--dry-run` and the y/N prompt both print.

`har/probe_url.py` (new, pure) holds the URL rules `select` applies, one function per reason, `holds_a_jwt(path, query) -> bool` among them (amendment 32).

`devtools/probe_secrets.py` (new) holds `secret_values(digest, har) -> set[str]`, the values a skip compares against and the only owner of that merge (see Which requests are replayed). `devtools/` already imports `graftpunk.testing` (`devtools/captures.py`), so no package gains a new dependency. A `RunUnreadableError` from `recorded_values` stops the probe before anything is sent, with its message.

`observe/probe.py` (new) owns what touches the network or writes the file:

- `send(plan, *, session_factory) -> list[ProbeOutcome]`: the only code that touches the network, returning one outcome per plan item, a `ProbeResponse` or a `NotProbed(reason)` (a rate-limit stop, an off-scope redirect target). Tests pass a session factory that mounts the local server.
- `write_logged_out(run_dir, entries)`: writes what `har/logged_out.py`'s `to_json(entries)` returns, with `schema` from `current_schema("logged_out")` and the time, through `write_private_file`. The conversion in both directions (`to_json` and the reader's parsing) lives in `har/logged_out.py`, so one module owns the format.

`cli/observe_commands.py` gains the `probe` command, which calls `secret_values`, `select`, `describe_plan`, `send`, `classify`, `write_logged_out`, `summarize`, and `describe_summary` in that order and holds no logic of its own.

`har/paths.py` gains public `is_auth_path(path)` and `is_logout_path(path)`, moved from the private `_AUTH_URL_REGEX` and `_LOGOUT_URL_REGEX` in `har/digest.py`, which imports them; the selection and the classifier use them too.

`contracts.py` gains the surface `logged_out` with `LOGGED_OUT_SCHEMA = 1` in `Surface` and `_CURRENT`, and not in `CLI_SURFACES`: like the sidecar, it is read by graftpunk itself, never by a caller through a `gp` command.

> **Design note (2026-11-27):** this section was added in response to the design review, and its first version was revised after a second review. Each part has one owner; the pure parts (the class names, the file's types and reader, the classifier, and the ranking) sit in `har/`, so `har/` keeps importing nothing from `observe/`; the network and the writer sit in `observe/`; the auth and logout paths are public predicates in `har/paths.py`; and the file's schema number is declared in `contracts.py` with the other surfaces. A third review moved selection into `har/`, a fourth put it in its own module above the digest so `har/logged_out.py` stays a leaf, typed the login-page signal so nothing branches on display text, stored the method and recorded body size so the ranking reads the file alone, and gave the join, the file name, and the response type one owner each in `har/`. The recorded-value lookup stays in `testing/recorded.py` and is passed in, for the reason given under Which requests are replayed.

## Command

`gp observe probe [SESSION] [RUN_ID]` reads an existing run and writes one file into it. A separate command, not a flag on `go`, because recordings come from `go`, `interactive`, and `gp --observe=full http ...`, and a probe can be rerun without re-recording. It needs no browser and loads no cached session: the session argument only names the run directory. The digest stays a pure function over files and sends nothing.

Options: `--yes` (skip the confirmation), `--limit N` (default 50), `--delay SECONDS` (default 1.0), and `--dry-run` (print the plan and exit).

## Which requests are replayed

Selection starts from the run's digest: one request per endpoint row, the row's `fixture_entry_index` recording. Only hosts in the digest's primary scope are probed, decided by a public `in_primary_scope(digest, host)` that `har/digest.py` gains from its private `_in_scope` and `_scope_root`, so the answer is the same whether the digest was built with `all_hosts` or not. A row is replayed when it is one of these:

- A GET whose path is not an auth or logout path, whose row is not `login_flow`, and whose path holds no segment from this list: `unsubscribe`, `confirm`, `verify`, `activate`, `delete`, `remove`, `cancel`, `approve`, and `reset`. A GET whose `query` parameter parses as a GraphQL document holding any mutation is skipped.
- A POST GraphQL request whose every operation is a `query`. A new helper in `har/graphql.py` returns the kind of every definition in a document, and `document_operation` is rewritten to take the first of its answer, so one parser reads the document: a document is replayed only when every non-fragment definition is `query`, and a batch only when every element is. The helper returns a distinct `unparsed` answer for a document that does not parse (`operation_kind` returns `query` for one), and an unparsed document is never replayed. A persisted query sent by hash is never replayed, because its kind cannot be read from the run. Nothing else that is not a GET is replayed.

A selected request is still skipped when any path segment or query value equals a value `flagged_values_of` (`har/digest.py`) records for a flagged name (values only for cookies; `None` where the values are not all known), or a value the recording holds for a token candidate's name (`recorded_values`, `testing/recorded.py`; the digest's `TokenCandidate` keeps no value), or looks like a JWT. Every skip is listed with its reason in the plan and in the output file. `devtools/probe_secrets.py`'s `secret_values` builds the set from those two helpers, and the probe command passes it to `select`. `recorded_values` stays in `testing/recorded.py`, whose package never imports pytest (`graftpunk/testing/__init__.py`), so `gp observe probe` can import it; it is the same lookup the fixture checks use, so the probe skips exactly the values a fixture check would flag. Moving it and `testing/decoding.py` into `har/` would give it a home in the pure layer, at the cost of a refactor this feature does not need.

## How a request is sent

- A fresh `requests.Session` with `trust_env=False`, so `~/.netrc` adds no credentials. Each request passes `proxies=requests.utils.get_environ_proxies(url)`, which reads every `*_PROXY` variable (`ALL_PROXY` included) and `NO_PROXY`, and on macOS falls back to the system proxy settings, plus `verify=` from `REQUESTS_CA_BUNDLE` or `CURL_CA_BUNDLE` when set, so the probe reaches the site the way a plugin session (which keeps `trust_env=True`) does. The output records whether a proxy was used, never its URL.
- A cookie jar whose policy accepts no cookie, so a `Set-Cookie` from one probe is never sent on the next.
- `session.headers` is cleared (a fresh `requests.Session` otherwise sends `User-Agent`, `Accept-Encoding`, `Accept: */*`, and `Connection: keep-alive` from `requests.utils.default_headers()`). The headers set are the recorded `User-Agent`, `Accept`, and `Accept-Language`; `Accept-Encoding: gzip, deflate`, the two encodings the probe decodes itself (amendment 38), set explicitly because `http.client` otherwise adds `Accept-Encoding: identity` on its own; and `Content-Type: application/json` on a GraphQL POST. requests adds `Content-Length` on a POST and the transport adds `Host`. A recording always holds a browser `User-Agent`; were one missing, the run is refused, because urllib3 would add `python-urllib3/<version>`. `logged-out.json` lists the header names on the prepared request plus `Host`, which is every header the probe puts on the wire. No recorded `Cookie`, `Authorization`, `Proxy-Authorization`, `Referer`, `Origin`, or header from the run's custom header set is sent, whatever the recording held. A `Proxy-Authorization` that `requests` builds from a credentialed proxy URL goes to the proxy only. The recorded browser `User-Agent` is used so the probe gets the answers a plugin would get.
- A GraphQL body is the recorded body.
- Redirects are followed by hand, at most 5, and only to in-scope hosts; an off-scope target is recorded and not requested.
- Timeout 10 seconds; the body read stops at 256 KiB.
- One request at a time, `--delay` apart, up to `--limit`. A 429, or a 503 with `Retry-After`, stops the run, and the rest are recorded as `not_probed: rate_limited`.

## What is recorded

One file, `logged-out.json` in the run directory, written with `write_private_file`. It holds `schema`, read through `current_schema("logged_out")`, the time, the names of the headers sent (those on the prepared request plus `Host`), whether a proxy was used (the proxy `requests.utils.select_proxy` chose for the URL, not whether any proxy variable is set), and one entry per probed endpoint holding its `endpoint_key` (`har/digest.py`) and the HAR entry index of the replayed request (the row's `fixture_entry_index`). `join` matches an entry to its row by HAR index, which does not change across graftpunk versions, and falls back to `endpoint_key`; the digest prints one warning line naming the count that joined neither way. Each entry holds the method; the logged-in recorded body size (so `summarize` ranks from the file alone); the first status; the first hop's `Location` as scheme, host, and templated path with the query dropped; the final status, media type, and body length; and its class, login signal, and not-probed reason as typed fields; it holds no display text. It never holds a body, a header value, or a query value. Skipped and not-probed endpoints carry their reason.

Classes, decided in this order on the final response:

- `rejected`: 401 or 403.
- `redirect_offsite`: the chain left the scope; the target host is kept.
- `login_page`: a final response with status below 400 and a non-JSON media type that either `is_login_document` accepts (signal `login_form`) or ended on a path `is_auth_path` matches (signal `auth_path`). Those two conditions are the ones under which `request_json` raises `SessionRejectedError` and `UnexpectedResponseError` respectively (`SiteRequests.json` checks the status first and reads a login document only from a non-JSON body), so the stub comments hold by construction. A login page served with a 4xx or 5xx falls to `rejected`, `not_found`, or `server_error`.
- `rate_limited`, `not_found` (404), and `server_error` (5xx), recorded as they are.
- `graphql_error`: JSON whose top-level object has a non-empty `errors` array with `data` null or absent.
- `empty_data`: JSON where at least one path (depth 3, key names only) held a non-empty value in the logged-in recording and is null, `[]`, `{}`, or missing logged out, and no such path holds a non-empty value. The emptied paths are stored when their names pass `printable_name`, for example `data.viewer`.
- `html_for_non_html`: an HTML body that is not a login page, where the logged-in recording was not HTML.
- `same_as_logged_in`: JSON whose `ShapeNode` equals the logged-in recording's to depth 3, compared structurally (not through `summarize_shape`, which is display code), and that is not `empty_data`. The endpoint is public and cannot tell a dead session.
- `other`: anything left, with its media type.

The design posted on #376 had two more rules, both dropped because each guessed: an app-shell fingerprint (a hash of `<title>` and script `src` list compared across paths), and an error rule for an object holding only `error`, `message`, or `code` keys. Answers those rules caught are `other` with their media type.

A 403 from bot defence looks the same as a 403 for a missing session. When every probed endpoint is `rejected`, `summarize` carries a warning that the site may be refusing the client rather than the session, and every place that prints the summary prints it.

## How the digest states it

`DigestSource` gains `logged_out: Path | None`, declared with `OMIT_EMPTY` metadata and set by `from_run_dir` when the run holds `logged-out.json`, so `render_json`'s `source` object is unchanged, and `Endpoint` gains `logged_out` (`OMIT_EMPTY`), so a run without the file renders byte for byte as before, in text, `--json`, and `--endpoints-json`. `logged_out` is added to schema 1 projections (runs with no GraphQL row) as well as schema 2. Text adds one line to each probed endpoint block, for example `- logged out: 200 application/json, empty_data (data.viewer null)` or `- logged out: 302 to /login, login_page`, and a `## Logged out` section with the count per class, the suggested check, and any warning, all from `summarize`. `--json` carries the object. `--endpoints-json` carries `logged_out` on probed entries only, built field by field in `_projected_endpoint` as `class`, `login_signal`, `final_status`, `media_type`, and `emptied_paths` (so a later `LOGGED_OUT_SCHEMA` change does not reach the projection by itself), within the current endpoints schema: the field is optional and changes no existing field, and the one reader, the graft skill, reads the fields it knows.

## What the scaffold suggests

Each stub gets one comment from its class:

- An entry for which `runtime_catches` is true, on a `request_json` stub: no check is needed, because `request_json` already raises `SessionRejectedError`.
- `login_page` with signal `auth_path`: a `GP-FILL` saying `request_json` raises `UnexpectedResponseError` there (the page has no password form for `is_login_document` to find), and the check to write.
- `empty_data`: a `GP-FILL` with the check written out, for example `if body["data"]["viewer"] is None: raise SessionRejectedError(...)`.
- `graphql_error`: a `GP-FILL` saying a logged-out call answers with GraphQL `errors`, and the check to write.
- `html_for_non_html` on a `request_text` stub: a `GP-FILL` saying status alone will not catch a dead session there.
- `same_as_logged_in`: the endpoint is public.

`_print_next_steps` prints `describe_summary`'s lines for `summarize(read_logged_out(run_dir))`, which `gp plugin new` reads beside the digest and passes in on `ScaffoldSpec` (a new `logged_out_summary` field, `None` for an unprobed run); it ranks nothing itself.

## Safety and privacy

Before replaying, the command prints the host, the number of requests, each method and templated path, and the skip list, then this warning, and asks y/N: the requests go to the live site from this machine; no cookies or credentials are sent; URLs and GraphQL variables are sent as recorded and may hold account ids; and the site may log them or rate-limit this address. `--dry-run` prints the same plan and sends nothing. Nothing from the responses is stored beyond the fields above. The graft skill's consent rule for live calls (`skills/graft/SKILL.md`) applies: the skill asks the user before it runs `probe`.

## Tests

A local `ThreadingHTTPServer` like `tests/unit/observe_http_site.py`, with a synthetic `network.har` for `https://myshop.example`. A test adapter mounted through the probe's session factory sends every `myshop.example` connection to the local server, so nothing leaves the machine. Routes: `/api/me` 401; `/graphql` answering a query with `{"data": {"viewer": null, "orders": []}}` and another with `{"errors": [...], "data": null}`; `/print/1` HTML where the recording held JSON; `/download/1` 403; `/account` 302 to a login form; `/api/catalog` the same JSON logged in and out; and a route that answers 429. The HAR also holds a mutation, a document with a query and a mutation, a persisted query, a DELETE, `/logout`, and a GET whose query carries the recorded cookie value.

Assertions: each class is as listed; the server log never shows the skipped requests and never shows a `Cookie`, `Authorization`, or recorded custom header; the 429 stops the run; `logged-out.json` is 0600 and holds no body text, cookie value, or proxy URL; with `HTTPS_PROXY` set the request goes through the proxy, and with the host in `NO_PROXY` it does not; a `~/.netrc` in a temporary `HOME` adds no `Authorization`; the server log shows no `Connection` header and `Accept-Encoding` only as `gzip, deflate`, and the header names it shows equal those `logged-out.json` lists; a redirect to an auth path with no password form is `login_page` with signal `auth_path` and its stub gets the `UnexpectedResponseError` `GP-FILL`; the digest and `gp plugin new` print the same suggested check for the same run; no module in `har/` holds an `import` or `from` statement naming `graftpunk.observe` (an AST test; a `sys.modules` check cannot work, since importing `graftpunk` loads `graftpunk.observe`); a `logged-out.json` whose `schema` is newer than this graftpunk's is ignored with one line; an entry whose `endpoint_key` no longer matches still joins by HAR index; `--json` for a run without the file is byte for byte unchanged; the digest text and JSON carry the new lines; a run without the file digests unchanged against the existing fixtures; and the scaffold emits the expected comments; and, on the same fixture bodies, `request_json` raises `SessionRejectedError` for each `login_page` with signal `login_form` and `UnexpectedResponseError` for each with signal `auth_path`, so the stub comments cannot drift from the runtime.

## Out of scope

- A declarative session check on a plugin, run by graftpunk: #407, written after the probe has run on real sites.
- Replaying anything that is not a GET or a GraphQL query.
- A browser-based logged-out probe for pages that need JavaScript.

## Known limits

- The time limits bound each socket read and the reads of a body, not a whole request. A server that keeps sending a byte within each socket timeout can hold the probe in the response headers, in repeated `100 Continue` answers, or in a chunk-size line. Ctrl+C ends such a run.
- An answer whose fields say it is logged out while one of them is filled, such as `{"loggedIn": false, "user": null}`, is `other`: `false` is a value. Whether to read such flags is to be judged once the probe has run on real sites (#407).

## Decisions (repository owner, 2026-11-27, recorded on #376)

1. A separate `gp observe probe` command, not `gp observe go --logged-out-probe`.
2. GraphQL POST queries are replayed only when every operation is a `query`; never a mutation, a mixed document, or a persisted query.
3. The recorded browser `User-Agent`.
4. `logged_out` is added within the current endpoints schema.
5. Defaults: 50 requests, 1 second apart, stop at the first 429 or 503 with `Retry-After`.
6. Proxies from the environment are passed through explicitly, with `trust_env=False` kept.
7. The declarative session check is its own spec, after the probe has run on real sites (#407).

Also agreed: the two guessing rules above are dropped.

## Amendments from planning (2026-11-28)

Writing the plan (`docs/superpowers/plans/2026-11-27-logged-out-probe.md`, Rulings) found five places where this spec contradicts itself or cannot be built as written. The plan's rulings stand; this section records them so the spec and the plan agree.

1. An off-scope redirect is a `ProbeResponse` whose `offsite_host` is set, not a `NotProbed`: only `classify` can produce `redirect_offsite` with its host. `send` does not request that hop.
2. `--limit` is applied by `select` (rows past it are skips with reason `over_limit`, so `--dry-run` prints the true count), and `--delay` by `send`.
3. `to_json` and `write_logged_out` also take the run's two file-level facts (the header names sent and whether a proxy was used), as a `RunFacts` value that `run_facts(outcomes)` reduces from the responses, so no response body reaches the writer.
4. `empty_data` compares paths only while both sides are objects and depth is under 3; a parent object that is non-empty on both sides is descended into, not counted as a path still holding a value.
5. The file stores emptied path names and an `emptied_count`, not whether each path was null, `[]`, `{}`, or missing, so a digest line reads `empty_data (data.viewer, data.orders)`; the ranking compares `emptied_count`.
6. The digest is the only reader of `logged-out.json` for display. The probe command and `gp plugin new` print `RunDigest.logged_out_summary` and call neither `read_logged_out` nor `summarize`; `ScaffoldSpec` gains no field.
7. Building a plan from a run (`plan_for`, in `devtools/probe_secrets.py`) and turning a plan and its outcomes into entries and facts (`finish`, in `observe/probe.py`) are named functions the command and the tests share. `host_in_scope` lives in `har/paths.py`.
8. An answer of 400 or more whose class is not `rejected` gets no scaffold note, and is not suggested as the session check: the call raises an HTTP status error before the body is read.
9. An emptied path with a key that holds a dot is counted in `emptied_count` and not named, because stored paths are dot-joined.
10. The `same_as_logged_in` note states only what the shape shows: the shape cannot tell a dead session, and the endpoint may be public or a value in the answer may differ.
11. For an IP primary host the scope is exactly the recorded host and port, because another port of an IP is another service. A named host keeps its rule: subdomains are in and the port is ignored. Hosts are compared in their IDNA form.
12. A body is attached only to a POST, and a GET recorded with a body is skipped as `method`. The path checks, the `login_flow` check, and the URL's GraphQL checks run for a GraphQL POST as they do for a GET.
13. A query or matrix parameter whose name reads as a credential (`names_a_credential` in `har/digest.py`) skips the request as `secret_value`, whatever its value.
14. `secret_values` also holds every recorded `Authorization` value (whole, without its scheme, and for Basic the user and the password) and every recorded value of each flagged name, those only a `Set-Cookie` carried included. A value shorter than 6 characters is left out whatever its name, except a Basic user or password: `remember_me=1` must not skip every `/items/1`. Secrets are compared with each path segment, query value, and bare query name, as written and percent-decoded on both sides, without surrounding double quotes.
15. The action words match any word of a path segment or of a query parameter's name or value, split on every character but letters and digits and at each change of case, not only a whole segment. The auth and logout path checks also read the path without its `;params` and file extensions.
16. `describe_plan` lists every host requests go to and puts the host in front of the path on each line whose host is not the plan's.
17. Any requests, urllib3, `ValueError`, or `OSError` failure of one request, its redirects included, is `request_failed` for that endpoint, and the run goes on. So is a redirect to the site's own host with port 0 or a port over 65535.
18. A response body gets 10 seconds in total as well as 256 KiB, checked between short reads of the wire, before decoding, so the last read can overrun it by one socket timeout. A compressed body is decoded afterwards, up to the same 256 KiB. What arrived is kept, and `ProbeResponse.cut` says the body was ended early.
19. The command prints one line before each endpoint's request, `[2/4] GET /account`, worded by `describe_request` and printed through a callback `send` takes. `--limit` counts endpoints, not requests on the wire: a redirect chain is one endpoint.
20. The request replayed, and the baseline its answer is compared with, are one recording: the row's last 2xx recording in the logged-in part of the run, not its fixture recording. The logged-in part follows the last login post up to the next logout when the digest knows the login (a post the user marked failed, or answered 400 or more, starts none), and otherwise is everything before the first logout. Every skip rule judges that recording, and `entry_index` stays the row's fixture recording, which is what joins an entry to its row.
21. A row with no such recording is replayed from its fixture recording without a baseline: `empty_data`, `html_for_non_html`, and `same_as_logged_in` are then never given. The file stores the baseline's `recorded_status` and `recorded_media_type`, null and empty without one, and `recorded_size` is then 0.
22. The suggested check needs a baseline: a GET only when its baseline is JSON with a body, then a GraphQL query with an entry in `emptied_paths`, then one classed `graphql_error` with a final status below 400, worded as its stub's check (`GRAPHQL_ERROR_CHECK`). When none qualifies the line reads `suggested session check: none chosen; see the note on each endpoint`.
23. An answer is not `login_page` for a login form the baseline holds too, nor `graphql_error` when the baseline is itself one; both fall through to the later rules. The final path is read without its `;params` when it is matched as an auth path.
24. A path recorded as a list and answered `[]` is stored in `emptied_lists`, every other emptied path in `emptied_paths`, and `emptied_count` counts both. When only lists were emptied the class stays `empty_data`, but the note writes no check and the endpoint is never suggested, because a live session with nothing in the list answers the same.
25. `same_as_logged_in` compares every key; the twelve-key cap of a shape is for display.
26. A list of emptied names shows at most five, then `N more`.
27. The stub note of an endpoint probed without a baseline ends by saying that the run holds no successful logged-in answer to compare with, so a live session may be answered the same way.
28. The file stores `final_path`, the path the chain ended on, templated the way `location` is, and the auth-path note names that path instead of the first redirect's.
29. The file stores `cut`, and a digest line says `cut` after the media type. For an HTML or JSON answer cut short, `runtime_raises` names no exception unless the status decides.
30. A failed request is not a skip: its digest line reads `logged out: request failed`, and the count line reads `probed logged out: N (...); failed: F; not probed: M (...)`, a part of zero left out. The stored reason stays `request_failed`.
31. `read_logged_out` takes the file's path, so `DigestSource.logged_out` may name any file.
32. The URL rules live in `har/probe_url.py`, one function per reason, and `select` applies them. Each judges the path and the query as recorded and after each of up to three rounds of percent-decoding. `holds_a_jwt(path, query)` replaces `looks_like_jwt`: a token is found inside a larger piece too.
33. A recorded secret of 12 characters or more skips the request when it is anywhere in the path or the query; a shorter one must be a whole piece, as in amendment 14. The parameter names of a query inside a value, or inside the path, are judged by the credential-name rule too.
34. A logout is read by its words, as an action is, in the path and in the query's names and values: `/doLogout`, `/signoff`, and `?action=logout` are `logout_url`. The same rule ends the logged-in part of amendment 20, because an answer taken for a logged-in one after a logout gives a wrong check, and a missing one only a weaker note.
35. The URL's GraphQL parameters are split on `;` as well as `&` and named in any case. A `batch`, `queries`, or `operations` parameter that holds GraphQL is `not_a_query`, whatever its documents are.
36. `secret_values` also holds the value of every request header whose name reads as a credential, each treated as an `Authorization` value is, and each quoted or `key=value` part of such a value except a Digest's `uri`, which is the path the request was sent to. A Basic user name now has the 6-character minimum; only the password is exempt.
37. `pass`, `passkey`, `pin`, `ticket`, `appkey`, and `authcode` are credential names, and `code` counts as a whole bracketed part (`user[code]`) as well as a whole name.
38. The probe sends `Accept-Encoding: gzip, deflate` and decodes one layer of either itself, with the standard library's zlib and a length limit, so no installed urllib3 or brotli version decides how far a small body expands. A body under any other encoding, or under more than one, is not read: its text is empty and `cut` is true, and its status and redirects count.
39. A compressed body whose stream has no end is `cut` even when the server ended the answer. One that is not what its encoding says is `cut` too, with an empty text (amendment 51).
40. In place of amendment 20's rule for several login posts: a refused one (marked failed, or answered 400 or more) changes nothing, so a wrong password typed later does not end the session, and before any accepted login nothing is logged in. Answers after an earlier accepted login stay candidates after a later one, and the last is still preferred.
41. The baseline is the last 2xx recording in the logged-in part that has a body, and the last of any kind only when none has one.
42. In place of the second sentence of amendment 34: skipping a request uses the wide rule, and ending the logged-in part a narrow one, `is_the_logout`. It takes a logout word in any segment of the path (`/api/logout/all`, `/logout/callback`), or a query parameter whose whole name or value is one, so `/help?returnUrl=/logout` ends nothing. A `DELETE` on an auth path and a GraphQL mutation whose name starts with a logout word (`LogoutUser`, `SignOutAll`) end it too; an operation without a document counts as a mutation there.
43. A GraphQL POST whose body holds a recorded secret of 12 characters or more, as written or in one of its JSON strings unescaped, is skipped as `secret_value`. Other variables are sent as recorded.
44. The note of amendment 27 reads: `The run holds no answer from this endpoint known to come from a live session, so a live session may be answered the same way.`
45. A generated check passes the live answer it came from. A path recorded as an object or a non-empty string is checked by its truth. One recorded as a number, a boolean, or a list and answered null or missing is checked with `is None`, and the suggestion line says `is not missing or null` in place of `is not empty`. One answered `[]` or `{}` where a number, a boolean, or (for `{}`) a list was recorded has no check, and is not suggested.
46. `emptied_paths` is ordered: what has a check first, and within that objects, strings, numbers and booleans, then lists. The file stores the first path's check as `emptied_check`: `empty`, `null`, or null for none.
47. The file stores `recorded_json`, whether the baseline's body parsed as JSON. In place of the size and status tests of amendment 22, every suggested check requires it, for a GET and for a GraphQL query alike.
48. An answer is not `graphql_error` when the baseline parsed to something other than an object, since the check reads named keys.
49. In place of the one recording of amendments 20 and 41: the recordings are tried in that order of preference, and the first that passes every URL and body rule and was recorded with a `User-Agent` is sent and is the baseline. When none that passes has one, the run is refused. A row is skipped only when none passes, for the reason of the preferred one. A recording made logged out never stands in for an unsafe logged-in one.
50. In place of the exception in amendment 36: a header value's `uri` and a Digest's `realm`, `algorithm`, `qop`, and `nc` are no secrets, unless another part of the header holds the same value.
51. Only a failure before the response headers is `request_failed`. Whatever the status, an error while the body is read or decoded gives an empty body with `cut` true and keeps the status, the media type, and the redirects, so a 429, or a 503 with `Retry-After`, with a broken body still stops the run. A `Content-Type` whose charset cannot be read is decoded as UTF-8.
52. `send` also drops the cookies, `auth`, `params`, `cert`, and `hooks` of a session its factory made.
53. A redirect whose target names an action (amendment 15), or that goes from https to http, is not followed, a login page's address with an action word included. The chain ends there as it does after five redirects: the final status is the redirect's own and `offsite_host` stays empty. A redirect to a login or a logout is followed.
54. With amendment 30: a failed request keeps the type name of its exception, never its text, which may quote the URL. It is logged at info, stored as `error`, and printed in the digest line: `logged out: request failed (SSLError)`.
55. An answer or a baseline without a `Content-Type` has an empty media type.
56. `logged-out.json` is written to a private temporary file in the run directory and renamed into place, so a write that fails or is interrupted leaves the earlier file. The recorder's files that are replaced whole go through the same helper, `replacing` in `observe/storage.py`.
57. In place of amendment 43: a GraphQL POST's body is judged as a URL is, by `body_reason`. A recorded secret of 12 characters or more in any string or a decoded form of it, a credential name among the keys at any depth or the document's argument and input field names (whether the value is inline or a variable), and a credential name in a query inside a string are `secret_value`; a JSON Web Token in a string is `jwt`. An inline string of the document is read unescaped. The GraphQL in a URL is judged the same way.
58. Every password the run sent is a recorded secret whatever its length: a value under a password's name in any request body, the value a login post sent under the name of a recorded login form's password input, and the password of a Basic header. One under 12 characters must be a whole piece of a URL or a whole string of a GraphQL request. `select` takes them as `passwords`, beside `secret_values`, which holds them too.
59. On a GraphQL path a GET is sent only when its URL holds a document that is a query, or has no query string and no segment after the one naming `graphql`. Every other one is `persisted_query`, since an operation stored on the site may be named in any parameter (`documentId`, `doc_id`, `query_hash`) or segment (`/graphql/<hash>/CreateTweet`) and may be a mutation. `document`, `doc`, and the document inside a JSON `body` parameter are judged as `query` is.
60. With amendments 15 and 34: a space joins the words of a logout as `-` and `_` do (`?btn=Log+Out`), and an action or logout word after a run of capitals is found (`/APIdelete`, `/APIlogout`).
61. `pw`, `assertion`, and `samlresponse` are credential names. The key of a sort, an order, a group, or a cache (`sort_key`, `sortKey`, `cacheKey`) is not one: `sortKey` is on most shops' product queries.
62. With amendment 16: each request line of the plan ends with its URL's query, `GET /index.php (query: do=purge_account, uid)`, so a plan shows an action that the word rules miss. It gives at most five names that may be printed, each with its value only when that is a plain word, then `N more`, or `N not shown` when no name may be printed.
63. The prompt says: `No cookies or credential headers are sent.`, `URLs and GraphQL bodies are sent as recorded and may hold account ids.`, and `A redirect within the site is followed.`
64. With amendments 20, 21, and 49: a row holds one template of every host of the site and is named by one of them, so only the recordings of that host are replayed or compared with. When the fixture recording is another host's, a row without a baseline is replayed from its own host's first recording.
65. The recordings of a row are judged in order only until one passes with a `User-Agent`.
66. With amendment 57: in a GraphQL body, a variable or argument named exactly `key` or `code` is not a credential name (`metafield(key: "color")`, `country(code: "US")`). Every other rule still applies to the request, and a URL is judged as before, the GraphQL in it and a URL inside a body's string included.
67. A chain that ends on a redirect the probe did not follow, with its host in scope (amendment 53, or a sixth redirect), is not a page: its class is `other` whatever the redirect declares, `runtime_raises` names no exception, it is never suggested, its stub has no note, and its digest line says `redirects did not end`. The file stores `unfollowed`.
68. In place of amendment 25: `same_as_logged_in` compares shapes at every depth and with every key. Both caps of a shape are for display. JSON nested too deep to compare is `other`.
69. The file stores `withheld_headers`, the custom headers (as the digest lists them, without `Authorization` and `Cookie`) that the replayed recording sent and the probe did not. When a 401 or 403 has any, the stub note names at most five, says that the refusal may be for the missing header, and no longer says that the endpoint needs no session check; an `html_for_non_html` note gains the same sentence. Such a refusal is suggested only when nothing else is, and the line then ends with `the refusal may be for a header the probe left out`. A `login_page` is judged as before, because a login page is not an answer to a missing header. `--endpoints-json` carries the field.
70. The note of a `graphql_error` says `GraphQL errors` only for a GraphQL operation, and `errors` for any other endpoint.
71. A digest line gives each status its own redirect target: `301 to /start, then 302 to idp.example, redirect_offsite`. A target on another host of the site is printed with its host. The file stores `redirects` (how many were followed), `final_location` (the last answer's own target), and `host` (the request's), and the suggested check names the host when it is not the primary one.
72. In place of amendment 22's last sentence: the line is `suggested session check: none chosen`.
73. An ignored `logged-out.json` is also said in one line on stderr by `gp observe digest --json` and `--endpoints-json`, whose JSON does not change, and by `gp plugin add-command`.
74. With amendment 51: an answer whose headers the HTTP client refuses (a `Content-Length` of two lengths, too many headers, or one too long) is `request_failed`, and ends the run as a rate limit does, because its status is lost and may have been a 429. Every later endpoint is `unreadable_answer`, a new not-probed reason.
75. With amendments 16 and 62: in the plan and the progress lines, a path segment, an operation's name, or a query parameter's name or value that contains, in any letter case, a recorded password of 4 characters or more, or another recorded secret of 6 or more, is printed as `{hidden}`; the error for a missing `User-Agent` hides them too. `ProbePlan` holds the secrets as `hidden`, left out of its repr. The endpoint key in `logged-out.json` is the digest's own and stays.
76. With amendment 58: `true`, `false`, `on`, `off`, `yes`, `no`, `0`, and `1`, in any case, are no passwords unless they were sent under the name of a recorded login form's password input.
77. With amendment 57: a variable declared with a default is judged by name as an argument is, and `variables` sent as a JSON string is parsed before its keys and strings are judged. With amendment 66: `login` joins `key` and `code` (`user(login: "ada")`).
78. With amendment 69: `X-Requested-With` counts among `withheld_headers`, though the digest calls it standard, because sites answer 403 for lack of it. `Referer` and `Origin` do not: a browser sends them on nearly every request, so they would put every refusal in doubt.
79. With amendment 69: the headers a browser adds by itself are not withheld ones: the conditional, range, and prefetch names (`graftpunk.client_headers.REQUEST_STATE_HEADERS`, which the header profiles leave out too), `DNT`, `Sec-GPC`, `Save-Data`, and the hints and state of the browser itself (`DPR`, `Device-Memory`, `Service-Worker`, `X-Client-Data`, and the like).
80. The file and `--endpoints-json` store `withheld_unnamed`, how many withheld headers have a name the digest does not print. It counts as `withheld_headers` does, and the stub note says `a header whose name is not shown`.
81. The file stores `holds_login_form`, whether the answer was a page with a password form, whatever its class. `runtime_raises` gives `SessionRejectedError` for `request_json` on such a page. When the page is not classed by its form, because the baseline page holds one too, the stub note says that the call raises on the recorded page as well.
82. With amendment 69: the note of an `html_for_non_html` answer says that `this answer` may be for the missing header, since a 200 is no refusal.
