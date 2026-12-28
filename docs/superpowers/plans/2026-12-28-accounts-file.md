---
type: plan
---

# Named accounts in a separate file: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `gp <site> login --as store2`, and a new library call `login_account("<site>", "store2")`, sign in with the details named `store2` in one accounts file.

**Architecture:** The login that lives in `cli/login_commands.py` is first split without changing what it does: field rules go to `plugins/login_fields.py`, and the login itself to `login_run.py`, which returns data and never prints. `accounts.py` reads the file and answers what an account's credentials are. The command and the call are two thin callers of these.

**Tech Stack:** Python 3.11+, `tomllib` (standard library), Typer, structlog, pytest. No new dependency.

**Spec:** `docs/superpowers/specs/2026-12-28-accounts-file-design.md`

## Global constraints

- Python `>=3.11`. No new runtime dependency.
- An account name follows `session_identity.validate_account_label` (`[a-z0-9][a-z0-9_-]*`).
- The file is `<config_dir>/accounts.toml`; `GRAFTPUNK_ACCOUNTS_FILE` names another path.
- The file is read, and its commands are run, once for each login. Nothing is cached between logins.
- An accounts-file stop exits with status 2. A sign-in the site refused exits 1.
- "Secret" is every login field that `session_identity.is_identifier_field` does not name as an identifier. Values shorter than three characters are not scrubbed.
- `login_run.py`, `login_api.py`, `accounts.py`, `command_values.py`, and `plugins/login_fields.py` never import `graftpunk.cli` or `graftpunk.console`.
- With no accounts file, present login tests keep their assertions. Only patch targets that moved may change.
- Importing `graftpunk` must not import `login_run`, `login_api`, or `accounts` (the 1.48.3 import-size work). They are imported inside `login_account`.
- Public text (code, docs, commits, the PR) uses `mysite`, `acme`, `store1`, and `store2`, and never names a private plugin or a real store.
- No em or en dashes in prose. No attribution lines in commits.
- Tests run as `NO_COLOR=1 uv run -p 3.12 pytest <path> -q`. Lint is `uvx ruff check .`, `uvx ruff format --check .`, and `uvx ty@0.0.75 check src/`.

## Review focus

1. **The account's name is not legal in the file** (`[mysite.Store2]`): `--as store2` must say that `Store2` is not a usable name, not just that `store2` is missing. (Task 5)
2. **One field is missing and another is a secret-manager command**: the login stops for the missing field before it runs any command, so no approval prompt appears for a login that cannot start. (Task 5)
3. **A plugin's `login()` calls `sys.exit()`**: `login_account` must raise `LoginInterruptedError`, and must not end the caller's process. (Task 9)
4. **The session store cannot be read just after a good sign-in**: `login_account` must say that it could not confirm the save, not that nothing was saved. (Task 9)
5. **The file was saved by a Windows editor with a byte-order mark**: it must load. (Task 5)

## Files

| File | Responsibility |
|---|---|
| `src/graftpunk/command_values.py` (new) | Whether a value is wholly `$(...)`, and running it |
| `src/graftpunk/plugins/login_fields.py` (new) | A plugin's login fields, their variables, and which credentials are known |
| `src/graftpunk/login_run.py` (new) | Prepare a login, sign in, and report both as data |
| `src/graftpunk/accounts.py` (new) | Read the accounts file, and find a plugin's block and an account's credentials |
| `src/graftpunk/login_api.py` (new) | `login_account` |
| `src/graftpunk/cli/accounts_commands.py` (new) | `gp config accounts` |
| `src/graftpunk/cli/login_commands.py` | Options, prompts, printing, and exit statuses only |
| `src/graftpunk/exceptions.py`, `paths.py`, `workstation_env.py`, `plugins/login_engine.py`, `plugins/login_settle.py`, `cli/plugin_runtime.py`, `cli/config_commands.py`, `cli/errors.py`, `plugins/cli_plugin.py`, `__init__.py` | Small changes named in the tasks |

One detail differs from the spec's design note: `resolve_login_callable` goes to `login_run.py`, not to the field rules, because it needs the login engine and the field rules must not import browser code.

---

### Task 1: One owner for `$(...)` values

**Files:** Create `src/graftpunk/command_values.py`, `tests/unit/test_command_values.py`. Modify `src/graftpunk/workstation_env.py` (`_COMMAND_RE`, `_classify`, `resolve_file_value`).

**Produces:**

```python
def command_in(text: str) -> str | None: ...      # inner text when the whole of *text* is one $(...)

@dataclass(frozen=True)
class CommandResult:
    value: str | None = field(repr=False)         # None when the command failed
    returncode: int
    stderr: str = field(repr=False)

def run_command(command: str) -> CommandResult: ...
```

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize(("text", "inner"), [
    ("$(op read x)", "op read x"), ("$(a)$(b)", "a)$(b"), ("$(a\nb)", "a\nb"),
    ("pre$(a)", None), (" $(a)", None), ("", None), ("'$(a)'", None),
])
def test_command_in(text, inner):
    assert command_in(text) == inner

def test_run_command_drops_one_trailing_newline():
    assert run_command("printf 'a\\n\\n'").value == "a\n"

def test_run_command_reports_a_failure():
    result = run_command("echo why >&2; exit 9")
    assert (result.value, result.returncode, result.stderr) == (None, 9, "why")

def test_repr_holds_no_output():
    assert "s3cret" not in repr(run_command("echo s3cret; echo s3cret >&2"))
```

- [ ] **Step 2:** Run `NO_COLOR=1 uv run -p 3.12 pytest tests/unit/test_command_values.py -q`. Expected: import error.
- [ ] **Step 3:** Implement the module by moving the regex and the `/bin/sh -c` run out of `workstation_env`, which then calls both functions. Memoization, `_memo_stderr`, the `workstation_env_command_failed` log line, and the env file's quote rules stay in `workstation_env`.
- [ ] **Step 4:** Run that file with `tests/unit/test_workstation_env.py` and `tests/unit/test_config_commands.py`. Expected: all pass, the last two with no edits.
- [ ] **Step 5:** Commit: `refactor: one function recognizes and runs a $(...) value`

### Task 2: The field rules leave the command layer

**Files:** Create `src/graftpunk/plugins/login_fields.py`, `tests/unit/test_login_fields.py`. Modify `cli/login_commands.py`, `cli/config_commands.py`, `cli/errors.py`, `cli/plugin_runtime.py`, `plugins/cli_plugin.py`, and the tests that import or patch the moved names.

**Produces**, moved unchanged from `cli/login_commands.py`: `SECRET_KEYWORDS`, `login_method`, `has_login_method`, `resolve_login_fields`, `credential_envvar`, `known_credentials`, `legacy_secret_field_of`.

- [ ] **Step 1: Write the failing test**

```python
def test_the_field_rules_load_no_command_or_login_code():
    code = (
        "import sys, graftpunk; before = set(sys.modules)\n"
        "import graftpunk.plugins.login_fields\n"
        "new = set(sys.modules) - before\n"
        "print(sorted(m for m in new if m.startswith('graftpunk.cli') or m in "
        "{'graftpunk.console', 'graftpunk.login_run', 'graftpunk.plugins.login_engine', "
        "'nodriver', 'selenium'}))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
```

- [ ] **Step 2:** Run it. Expected: `ModuleNotFoundError` in the child.
- [ ] **Step 3:** Move the names and update every importer to the new module. `cli/login_commands.py` keeps no re-exports. The import inside `cli_plugin._records_legacy_secret` stays inside the function, since `login_fields` imports `cli_plugin`.
- [ ] **Step 4:** Run the whole suite. Expected: passes, with only import lines and patch targets edited in tests.
- [ ] **Step 5:** Commit: `refactor: a plugin's login field rules leave the command layer`

### Task 3: The login runs without printing

**Files:** Create `src/graftpunk/login_run.py`, `tests/unit/test_login_run.py`. Modify `cli/login_commands.py`, `plugins/login_settle.py`, `plugins/login_engine.py` (`_warn_missing_login_tokens`), and moved patch targets in tests.

**Consumes:** Task 2's names.

**Produces:**

```python
# plugins/login_settle.py
class LoginVerdict:                                # gains
    advisories: list[str]                          # default_factory=list
def note_login_advisory(text: str) -> None: ...    # as note_login_failure

# login_run.py
@dataclass(frozen=True)
class Advisory:
    level: Literal["info", "warn"]
    text: str

@dataclass(frozen=True)
class PreparedLogin:
    plugin: CLIPluginProtocol
    credentials: dict[str, str] = field(repr=False)
    target_name: str
    identifier: str | None
    migration: LegacySlotMigration | None = field(repr=False)
    stored_before: dict[str, Any] | None = field(repr=False)
    advisories: tuple[Advisory, ...] = ()

@dataclass(frozen=True)
class LoginOutcome:
    status: Literal["ok", "refused", "raised"]
    verdict: LoginVerdict
    landed: bool | None = None                     # None: the store could not be read
    migration: LegacySlotMigration | None = field(default=None, repr=False)
    advisories: tuple[Advisory, ...] = ()
    error_text: str = ""
    error_type: str = ""
    error_reason: Literal["", "timeout", "missing_browser", "other"] = ""
    missing_module: str = ""

def resolve_login_callable(plugin) -> Callable[..., Any] | None: ...
def accepts_headless(login_callable) -> bool: ...
def absent_browser_module(plugin) -> str | None: ... # only for a login generated from login_config
def prepare_login(plugin, credentials: dict[str, str], *, label: str = "") -> PreparedLogin: ...
def sign_in(prepared: PreparedLogin, login_callable, *, headless: bool | None = None,
            observe_mode: str = "off") -> LoginOutcome: ...
```

What moves: `OBSERVE_BASE_DIR`, the legacy slot helpers, the slot-change warning, the held saves, the landed check, and the unexpected-return warning. Where a helper calls `gp_console.info` or `gp_console.warn`, it now appends an `Advisory` with the same text. What stays in the command: `--as`, `--headless`, and `--headful` parsing, the credential loop, `Status`, `_did_not_complete`, `_page_line`, the pin hint, and the exits.

The command prints in this order: `prepared.advisories`; then, after `sign_in` returns, `verdict.advisories`; then the error, or `Logged in to ...` followed by `outcome.advisories` and the pin hint. `KeyboardInterrupt` and `SystemExit` pass through `sign_in`. `error_reason` is `missing_browser` when `_distribution.missing_browser_module(exc)` names one, and `timeout` when a class in the MRO of any exception in the chain is named `TimeoutError`, `TimeoutException`, or `Timeout`.

- [ ] **Step 1: Write the failing tests.** Reuse `Acme` and `_browser` from `test_failed_login_keeps_session.py` by moving them to `tests/unit/login_doubles.py`. In these tests, `run(outcome)` prepares and signs in an `Acme` whose login ends as *outcome*.

```python
def test_nothing_is_printed(capsys): ...            # for True, False, and a raise: out == err == ""
def test_ok_names_the_slot_and_landed():            # status "ok", landed True, target "acme@alice"
def test_false_is_refused_and_keeps_the_saved_session():
def test_a_raise_is_reported_as_text():             # ("raised", "boom", "RuntimeError", "other")
@pytest.mark.parametrize("exc", [TimeoutError(), requests.ConnectTimeout(), wrapped_timeout()])
def test_a_timeout_is_named(exc):                   # error_reason == "timeout"
def test_success_that_saves_nothing_did_not_land(): # landed is False
def test_an_unreadable_store_leaves_landed_unknown():  # the read after the login raises: None
def test_the_engine_records_missing_tokens_and_prints_nothing(capsys):
    # verdict.advisories == ["The login succeeded but did not read token(s) ..."]
```

In `test_login_commands.py`, add `test_messages_keep_their_order`: with a legacy slot to rename and a login that succeeds, stderr holds "Renamed this account's earlier session" before the login callable runs, then "Logged in to acme", then "Session name: acme@alice".

- [ ] **Step 2:** Run both files. Expected: the import of `login_run` fails, and the order test passes already. It pins present behavior, so run it before moving anything.
- [ ] **Step 3:** Implement the split.
- [ ] **Step 4:** Run the whole suite. Expected: passes. In present tests, only patch targets changed (`OBSERVE_BASE_DIR`, `list_sessions`, `legacy_secret_field_of`, `get_session_metadata`, `generate_login_method`). Check with `git diff origin/main -- tests | grep '^-.*assert'`, which must print nothing.
- [ ] **Step 5:** Commit: `refactor: the login runs in a module that returns what happened`

### Task 4: A login's messages hold none of its secrets

**Files:** Modify `login_run.py`. Test: `tests/unit/test_login_run.py`, `tests/unit/test_login_commands.py`.

**Produces:** in `login_run.py`, `def login_secrets(credentials: Mapping[str, str]) -> tuple[str, ...]`, which is `Redaction.from_credentials(credentials).secrets`. `prepare_login` and `sign_in` each run whole inside `log_secrets(login_secrets(credentials))`. `error_text`, `verdict.reason`, `verdict.url`, and every advisory pass through `observe.run.redact_text` with those secrets.

- [ ] **Step 1: Write the failing tests.** `SENTINEL = "s3nt!nel/pass word"`; the fields are `username`, `password`, and `pin`.

```python
@pytest.mark.parametrize("field", ["password", "pin"])
def test_a_raised_error_shows_no_secret(field, capfd):
    # the login raises RuntimeError(f"typed {value}") from ValueError(quote_plus(value));
    # neither the value nor its URL-encoded form is in stderr, the log output, or repr(outcome),
    # and "RuntimeError" is in the log
def test_a_secret_in_the_page_address_is_removed():   # a GET form: verdict.url
def test_an_unexpected_return_value_is_scrubbed():    # login returns {"password": SENTINEL}
def test_the_username_is_still_shown():               # as today
def test_the_scrub_ends_with_the_login():             # a line logged afterwards is untouched
```

- [ ] **Step 2:** Run them. Expected: the sentinel is found.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the whole suite. Expected: passes.
- [ ] **Step 5:** Commit: `fix: a failed login's message and log lines hold none of its secrets`

### Task 5: Read the accounts file

**Files:** Create `src/graftpunk/accounts.py`, `tests/unit/test_accounts.py`. Modify `paths.py`, `exceptions.py`.

**Produces:**

```python
# paths.py
ACCOUNTS_FILE_ENV = "GRAFTPUNK_ACCOUNTS_FILE"
def accounts_path() -> Path: ...          # "~" expanded, relative made absolute, empty is unset

# exceptions.py
class LoginError(GraftpunkError):         # attributes: site: str, account: str
class AccountError(LoginError):           # attribute: field: str | None

# accounts.py
@dataclass(frozen=True)
class AccountValue:
    text: str = field(repr=False)
    command: str | None = field(default=None, repr=False)

@dataclass(frozen=True)
class AccountsFile:
    path: Path
    blocks: dict[str, Any] = field(repr=False)
    def sites(self) -> list[str]: ...     # blocks that hold at least one account

def parse_value(text: str) -> AccountValue: ...
def read_accounts_file() -> AccountsFile: ...
def block_for(plugin, accounts: AccountsFile) -> str | None: ...
def account_credentials(plugin, label: str, accounts: AccountsFile) -> dict[str, str]: ...
```

Rules the tests pin:
- `parse_value`: wholly `$(...)` is a command. Single quotes are removed only when the text inside them is wholly `$(...)`. Everything else is kept exactly, spaces and quotes included.
- `block_for`: an alias of the plugin used as a block name raises `AccountError` naming the right one. An alias counts only when `plugin_names(discover_all_plugins()).resolve(alias)` is this plugin, and when it is neither its `site_name` nor its `session_name`. Otherwise the answer is `site_name` if that block has an account, then `session_name`, then None.
- `account_credentials` checks every field for presence and type before it runs any command. An unknown key logs `account_unknown_field` with the key's name only.
- Every message names the file. A TOML error gives only its line and column, since the parser's error can hold the document.

- [ ] **Step 1: Write the failing tests**

```python
def test_two_accounts_each_give_their_own():
def test_the_default_file_missing_is_no_accounts():        # blocks == {}
def test_a_named_file_missing_is_an_error():               # GRAFTPUNK_ACCOUNTS_FILE
def test_invalid_toml_names_the_line_and_no_value():       # sentinel on the broken line
def test_a_byte_order_mark_is_accepted():
def test_not_utf8_and_not_readable_are_errors():
def test_a_descriptor_is_read_to_its_end_without_a_mode_warning():   # os.pipe(), /dev/fd/N
def test_a_regular_file_open_to_others_warns():            # event accounts_file_permissive_mode
def test_an_unknown_name_lists_the_known_ones():
def test_a_name_that_is_not_legal_is_called_that():        # [mysite.Store2] and --as store2
def test_details_written_without_an_account_name():        # [mysite] username = "a"
@pytest.mark.parametrize("line", ["", 'password = ""', 'password = "$(exit 9)"', 'password = "$(true)"'])
def test_a_field_without_a_value_stops_and_names_it(line, monkeypatch):
    monkeypatch.setenv("MYSITE_PASSWORD", "from-the-variables")
    # AccountError, .field == "password", and "from-the-variables" is not in str(error)
def test_a_failed_command_gives_its_status_and_logs_its_output():
def test_no_command_runs_when_another_field_is_missing(tmp_path):    # the command touches a file
def test_a_value_that_is_not_text_says_to_quote_it():      # pin = 1234
def test_a_shared_session_uses_the_other_plugins_block():
def test_an_alias_as_a_block_name_gives_the_right_one():
def test_an_alias_that_is_another_plugins_site_is_ignored():
@pytest.mark.parametrize(("text", "value", "command"), [
    ("$(x)", "$(x)", "x"), ("'$(x)'", "$(x)", None), ("'abc'", "'abc'", None),
    (' "p" ', ' "p" ', None), ("a$(x)", "a$(x)", None),
])
def test_parse_value(text, value, command):
```

- [ ] **Step 2:** Run the file. Expected: import error.
- [ ] **Step 3:** Implement. Open the path once and decode as `utf-8-sig`. Raise `AccountError` with `from None`.
- [ ] **Step 4:** Run the file. Expected: passes.
- [ ] **Step 5:** Commit: `feat: read named accounts from accounts.toml`

### Task 6: `gp <site> login --as` uses the account

**Files:** Modify `cli/login_commands.py`. Test: `tests/unit/test_login_accounts.py` (new).

**Consumes:** `read_accounts_file`, `block_for`, `account_credentials`, `prepare_login`, `sign_in`.

With `--as`, after the label check and the browser-stack check: read the file. If the plugin has a block, take the credentials from it and skip the variables and prompts. If it has none, go on as today. If the file has other sites, first print the info line `The accounts file has no accounts for mysite (it has othersite), so this login uses the variables, and --as only names the session.` An `AccountError` prints through `gp_console.error` and exits 2. Without `--as`, the file is not opened. The `--as` help text becomes: `Account to sign in as: its details come from the accounts file (gp config accounts path) when the site has any there. Also names the saved session (default: derived from the login identifier).`

- [ ] **Step 1: Write the failing tests**

```python
def test_the_account_signs_in_and_names_the_session():   # credentials bob's, slot acme@store2
def test_the_variables_are_never_used_for_an_account():  # both set; and with the password missing
def test_no_as_ignores_a_broken_file():                  # exit 0, credentials from the variables
def test_as_with_no_file_is_as_today():                  # no notice
def test_as_with_only_other_sites_says_so_and_goes_on():
@pytest.mark.parametrize("contents", [UNKNOWN_NAME, MISSING_FIELD, NOT_TEXT, BROKEN_TOML, ALIAS_BLOCK])
def test_a_stop_exits_2_before_anything_starts(contents):
    # the login callable is never called, typer.prompt is never called,
    # and the stored session's cookies and modified_at are unchanged
def test_a_refused_account_exits_1():
def test_help_names_the_accounts_file():
```

- [ ] **Step 2:** Run the file. Expected: fails, since `--as` still reads the variables.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the whole suite. Expected: passes.
- [ ] **Step 5:** Commit: `feat: gp <site> login --as uses that account's own details (#419)`

### Task 7: `gp config accounts`

**Files:** Create `cli/accounts_commands.py`, `tests/unit/test_accounts_commands.py`. Modify `cli/config_commands.py` (move the body of `edit_cmd` to `open_in_editor(path: Path) -> int`, which both use, and add the sub-app), `accounts.py`.

**Produces:** in `accounts.py`, `def ensure_accounts_file(path: Path) -> None`: creates the parents and an empty file with mode 0600, and never touches one that exists.

`list` prints this, and exits 1 with the reason when the file cannot be read:

```text
mysite
  store1  username [set]  password [command]
other  (no installed plugin has this name)
  a       username [set]  pin [not text]
```

- [ ] **Step 1: Write the failing tests:** the output above, exactly; no value or command text in it, and no command run; an alias block shows `(an alias: use mysite)`; a block that a plugin uses through its `session_name` is not marked; an illegal account name shows `(not a usable name)`; `path` follows `GRAFTPUNK_ACCOUNTS_FILE`; `edit` creates the file with mode 0600, puts 0600 back after an editor that replaces it, and returns the editor's exit status; with no file, `list` prints `No accounts in <path>` and exits 0.
- [ ] **Step 2:** Run the file. Expected: `No such command 'accounts'`.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run it with `tests/unit/test_config_commands.py`. Expected: passes.
- [ ] **Step 5:** Commit: `feat: gp config accounts lists and edits the accounts file`

### Task 8: Other commands' observe runs are scrubbed of accounts

**Files:** Modify `accounts.py`, `cli/plugin_runtime.py` (`_observe_secrets`). Test: `tests/unit/test_observe_credential_scrub.py`.

**Produces:** in `accounts.py`, `def static_credentials(plugin) -> list[dict[str, str]]`: the text values of each account of the plugin's block, with no command run. It raises `AccountError` when the path exists and is not a regular file, or when the file cannot be read.

`_observe_secrets` adds each account's `Redaction.from_credentials` to what it has. On `AccountError` it logs `observe_accounts_unavailable` as a warning and keeps the rest. With `observe_mode == "off"` it opens nothing.

- [ ] **Step 1: Write the failing tests:** with two accounts, a run holds neither password; a command value is not run; a broken file still records the run and logs the warning; a descriptor path is not read (its bytes are still there afterwards); without `--observe`, the file is not opened.
- [ ] **Step 2:** Run them. Expected: the first fails, with a password in the HAR.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the file with `tests/unit/test_secret_command_options.py`. Expected: passes.
- [ ] **Step 5:** Commit: `feat: a recorded command run is scrubbed of the site's accounts`

### Task 9: `login_account` for programs

**Files:** Create `src/graftpunk/login_api.py`, `tests/unit/test_login_api.py`. Modify `exceptions.py`, `__init__.py`.

**Produces:**

```python
# exceptions.py, each a LoginError
class LoginRefusedError:       # reason: str, url: str
class LoginInterruptedError:   # reason: Literal["timeout", "missing_browser", "other"], original_type: str
class LoginNotSavedError: ...

# graftpunk/__init__.py: a small function that imports login_api and calls it
def login_account(site: str, account: str, *, headless: bool | None = None) -> str: ...
```

All five error classes and `login_account` are exported from `graftpunk`.

Order of work: a running event loop raises `RuntimeError` that says to use a thread; `validate_account_label` raises `ValueError`; `get_plugin` raises `PluginError`, as does a plugin with no login. Then, holding one process-wide `threading.RLock`: the browser-stack check (`LoginInterruptedError`, `missing_browser`), the file, `prepare_login`, and `sign_in`. A site with no block is an `AccountError`. Each `warn` advisory is logged as `login_advisory`. `headless` given to a login that does not take it logs `login_headless_ignored`.

An inner function does the work and returns either the session name or a newly built error. `login_account` raises it outside any `except` block, from a frame that never held the credentials. An `AccountError` caught inside is rebuilt from its message and attributes, since the caught one keeps frames that hold credentials. `SystemExit` from the plugin becomes `LoginInterruptedError` with reason `other`. `KeyboardInterrupt` passes through.

- [ ] **Step 1: Write the failing tests**

```python
def test_it_returns_the_session_a_client_can_use():      # "acme@store2"; GraftpunkClient loads it
def test_it_stores_what_the_command_stores():            # cookies, account_identifier, account_rule
def test_each_failure_has_its_kind():                    # one case per class, with attributes
def test_a_failure_keeps_the_saved_session():
def test_success_that_saved_nothing_is_not_saved_error():
def test_an_unreadable_store_says_it_could_not_confirm():# LoginNotSavedError, "could not confirm"
def test_sys_exit_in_a_login_does_not_end_the_program():
def test_nothing_is_printed_and_nothing_is_asked(capfd, monkeypatch):   # typer.prompt and input raise
def test_a_running_loop_a_bad_name_and_an_unknown_site_are_not_login_errors():
def test_two_logins_from_one_path_use_their_own_file():  # rewrite the file between the calls
def test_calls_from_threads_run_one_at_a_time():         # an async login records overlap; none
def test_importing_graftpunk_loads_no_login_code():      # subprocess, as in Task 2

@pytest.mark.parametrize("failure", ["refused", "raised", "account", "not_saved"])
def test_a_logged_error_holds_no_secret(failure):
    with pytest.raises(LoginError) as caught: ...
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    shown = "".join(traceback.format_exception(error)) + repr(error) + repr(vars(error))
    assert SENTINEL not in shown and quote_plus(SENTINEL) not in shown
    # and in no frame of error.__traceback__ below the test does repr(f_locals) hold it
```

- [ ] **Step 2:** Run the file. Expected: import error.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the whole suite and the lint commands. Expected: all pass.
- [ ] **Step 5:** Commit: `feat: login_account signs a program in to a named account (#419)`

### Task 10: Documentation, live check, and release 1.49.0

**Files:** Create `scripts/accounts_login_check.py`. Modify `docs/PLUGIN_DEVELOPMENT.md` ("Secrets and configuration"), `docs/HOW_IT_WORKS.md`, `README.md`, `CONTRIBUTING.md` (beside the other check scripts), `CHANGELOG.md`, `pyproject.toml`, `uv.lock`.

- [ ] **Step 1: Write the live check.** It serves a sign-in page on 127.0.0.1 that accepts two made-up accounts and answers which one is signed in. It runs with a temporary `HOME` and `GRAFTPUNK_CONFIG_DIR`, writes a plugin and an accounts file (one password as text, one as a command), and starts headless Chrome with `--use-mock-keychain --password-store=basic`. It signs in to `store1` with `gp`, and to `store2` with `login_account`. It then checks four things: each session is its own account, a wrong password raises `LoginRefusedError` and keeps the saved session, a missing field exits 2, and no password appears in any output. It exits 0 or 1, and takes `--headful`. Follow `scripts/fill_field_probe.py` for the page and the browser arguments.
- [ ] **Step 2:** Run `uv run python scripts/accounts_login_check.py`. Expected: each check printed as kept, and exit 0. Then change the served page to accept no one and confirm exit 1, so that the check is known to fail.
- [ ] **Step 3: Write the documentation.** Cover the file with two accounts; how to write a password that is itself `$(...)`; the container example with `printenv` and `/run/secrets`; the table of what `--as` does; `login_account` with each error and what to do about it; the thread rule; the two limits for a plugin with its own `login()`; and the two limits of the scrub. The CHANGELOG's Upgrading section leads with what changes for someone who did not choose to upgrade: a failed login's message now hides secrets, `Logged in` prints after the post-login checks have run, and code that imported from `graftpunk.cli.login_commands` finds those names in `graftpunk.plugins.login_fields`.
- [ ] **Step 4:** Set the version to 1.49.0 in `pyproject.toml` and run `uv lock`. Run the whole suite, the lint commands, and `grep -nE '—|–'` over the added lines. Expected: all pass, and no dash found.
- [ ] **Step 5:** Commit: `docs: named accounts, a live check for them, and release 1.49.0`. Push, rewrite the description of PR #422 with a test plan and `Closes #419`, and run polish-pr with `--no-land`.
