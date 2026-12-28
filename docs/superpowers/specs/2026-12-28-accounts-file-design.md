---
type: spec
validated:
  sha: 2d18c761502fce3c90c658ea1f5c6f79857ca9b6
  date: 2026-12-28T01:38:02Z
  reviewers: [fact-check, solid-hygiene]
  base_current: true
  behind_default: 0
  findings:
    critical: 0
    important: 5
    medium: 4
    low: 2
    nitpick: 0
  net_negative_raised: 2
  net_negative_addressed: 2
  net_negative_remaining: 0
---

# Named accounts in a separate file

Issue: #419. Status: approved by the owner on 2026-12-28, built in #422. Target release: 1.49.0.

## Intent

graftpunk keeps a separate saved session for each account of one site (`mysite@store1`, `mysite@store2`), but only one set of sign-in details. Signing in to a second account means changing `MYSITE_USERNAME` and `MYSITE_PASSWORD` first. A program that signs in to several accounts has to find the credentials itself and goes without the protections `gp <site> login` has.

After this change the sign-in details of each account have a name, and `gp mysite login --as store2` uses the ones named `store2`.

## Goals

1. Each account of a site has its own sign-in details, in one file made for that.
2. A login never signs in to a different account than the one named.
3. A program signs in to a named account with one call, with the same protections as the command, and is never asked anything.
4. Existing variables, `gp config` entries, and logins work unchanged for anyone who has no accounts file.

## Not goals

- Storing secrets in an encrypted form. A value can be a command that asks a secret manager, as in `gp config` today.
- Settings that belong to a plugin (#74), or a default account for commands. `gp session use` and `GRAFTPUNK_SESSION` already choose the session.
- Named accounts in environment variables. The file is the only source of them.

## Approaches

- **Variables with the account in the name** (`MYSITE_USERNAME__STORE2`). It needs no new file and any host can set it. With several accounts it becomes a long flat list, and an account exists only as a name repeated across variables.
- **A separate accounts file.** An account is one block that can be read, copied, and removed whole. It adds a second place for sign-in details, and a container has to be given the file.

The owner chose the file on 2026-12-28.

## The file

`~/.config/graftpunk/accounts.toml`, beside the workstation env file, following `GRAFTPUNK_CONFIG_DIR`. `GRAFTPUNK_ACCOUNTS_FILE` names another path.

```toml
[mysite.store1]
username = "alice@example.com"
password = "$(your-secret-tool read mysite/store1)"

[mysite.store2]
username = "bob@example.com"
password = "$(your-secret-tool read mysite/store2)"
```

- The first name is the plugin's `site_name`, not an alias of it. The second is the account name, with the rule `--as` already has (`[a-z0-9][a-z0-9_-]*`).
- The keys are the plugin's login fields. A value is text. One that is wholly `$(...)` is a command, run through `/bin/sh` when a login needs it and at no other time. Any other value is used exactly as TOML gives it, quotes and spaces included. A password that is itself wholly `$(...)` is written with single quotes inside the string (`"'$(x)'"`), and only then are those quotes removed: the same test for "wholly a command" is applied to the text inside them.
- Two plugins that share one saved session (the same `session_name`) can share accounts: when a plugin has no block of its own under `site_name`, the block named for its `session_name` is used.
- A block named for an alias stops an `--as` login of that plugin, and the message gives the name to use. `gp config accounts list` marks a block that belongs to no installed plugin.
- The file is read, and its commands are run, once for each login. A program that runs for days gets a changed password at its next login, and a path or a descriptor used twice never gives the first file's accounts. A regular file whose mode is open to others logs a warning, as for the env file.

> **Design note (2026-12-28):** Recognizing `$(...)` and running it become one small public function that both files use, so there is one owner of the shell, the trailing newline, and the report of a failure. Remembering results, the order of environment and file, and the env file's own quote rules stay in `WorkstationEnv`.
>
> One function answers which block belongs to a plugin (its `site_name`, then its `session_name`, and the alias check). The login, the listing, and the names in an error all use it. The observe scrub does not: it takes every block named for the plugin (its `site_name`, its `session_name`, or an alias) and every text in it at any depth. That function picks one block and raises on one a login cannot use, and either would leave passwords that can be read from the file in a recording.

### In a container or a CI job

The file does not have to hold a secret. A command value inherits the environment and can read a mounted secret, so the file can be part of the image:

```toml
[mysite.store2]
username = "$(printenv STORE2_USERNAME)"
password = "$(cat /run/secrets/store2_password)"
```

A program that keeps the details itself can write a file for one login and point `GRAFTPUNK_ACCOUNTS_FILE` at it, including a `/dev/fd/N` path, since a login opens the file once and reads it to its end.

## What a login does

| Command | The site has no accounts in the file | The site has accounts |
|---|---|---|
| `gp mysite login` | As today | As today: the variables, then a prompt |
| `gp mysite login --as store2` | As today: `--as` only names the session. When the file has accounts for other sites, the login first says that it has none for this one and that the variables are used | Uses `store2`, or stops when there is no `store2` |

A site with no accounts keeps today's `--as` even when the file has others, so that adding the first account of one site does not break another. The notice lists the sites the file does name, so a misspelled one shows.

For a named account:

- The session is saved as `mysite@store2`, and the recorded account comes from the credentials, as today.
- Every field comes from that account's block. A missing or empty one, or a command that fails or prints nothing, stops the login. The message names the account, the field, and the file. Nothing is taken from the variables, and nothing is asked for.
- A name that is not in the file stops the login, and the message lists the names that are.
- A file that cannot be read or is not valid TOML stops every `--as` login, since graftpunk cannot tell whether the account is in it. A login without `--as` goes on. A `GRAFTPUNK_ACCOUNTS_FILE` that does not exist counts as unreadable; the default path not existing is the ordinary case of no accounts.
- A value that is not text (`pin = 1234`) stops the login and says to quote it. A key that is not a login field logs a warning.
- These stops happen before a browser starts and leave the saved session as it was. They exit with status 2; a sign-in the site refused exits 1, as today.

## Commands

Under `gp config`, because a new top-level command would stop a plugin of the same name from loading:

- `gp config accounts list`: each site, its account names, and for each field `[set]` or `[command]`. It never prints a value or runs a command.
- `gp config accounts path`: the path in use.
- `gp config accounts edit`: opens it in the editor, creating it with mode 0600 if absent.

There is no `set`: an account is added in the editor. `gp mysite login --help` names the file in the text of `--as`.

## For programs

```python
from graftpunk import login_account

session_name = login_account("mysite", "store2", headless=True)
```

- It does what the command does, with the same code: the account's credentials, the target session, the saved session kept until the login reports success (for the saves graftpunk holds, see below), and the legacy slot handling. It returns the name of the saved session, for `GraftpunkClient`.
- graftpunk itself never prompts and never prints here. The generated login's console warning about tokens it did not read (`login_engine._warn_missing_login_tokens`) prints today. The engine will instead log it (`login_tokens_missing`, as now) and record it on the verdict it already reports through (`LoginVerdict`); the command prints it from there, so the engine never needs to know its caller. What a plugin's own `login()` does is the plugin's.
- A login that does not end with a saved session raises a `LoginError`, always one of these four, so that a program can tell what to do next:
  - `AccountError`: the account is missing or incomplete, or the file cannot be read. No sign-in was attempted.
  - `LoginRefusedError`: the login reported failure (it returned False). It carries the reason and the page, when they are known.
  - `LoginInterruptedError`: the login raised (a timeout, a browser that stopped), or its session could not be stored. It carries the original error's text with the login's secrets removed, the name of its type, and a reason a program can branch on: a timeout, a missing browser package, or other.
  - `LoginNotSavedError`: the login reported success and saved nothing under the account's session. A returned name always has a session this login wrote. The command warns and exits 0 there, as today.
- A raised `LoginError` is safe to log as it stands. It holds no reference to the original error (neither `__cause__` nor `__context__`) or to the credentials, because a program that logs an error usually prints the whole chain. The original's traceback goes to graftpunk's own log, with the secrets removed.
- Mistakes in the call itself are not `LoginError`s: an unknown site, or one without a login, raises `PluginError`; an account name that breaks the naming rule raises `ValueError`; and a call from a running event loop raises `RuntimeError`.
- It is a blocking call. Called from a running event loop, it says to use a thread. Calls from several threads of one process run one at a time.
- An account is required. A program that uses the variables already has its credentials.

The shared part moves out of `cli/login_commands.py` into a module of its own, which the command and the call both use. The command keeps the prompts, the messages, and the exit statuses.

> **Design note (2026-12-28):** Two boundaries of that module are fixed. It never imports from `graftpunk.cli`, so the rules it needs (a plugin's login fields, its login callable, `SECRET_KEYWORDS`, and `known_credentials`) move out of `cli` with it, into a small module of their own with no login or browser code, since the config commands, the error display, and the observe scrub use them without running a login. It returns what happened, advisories included, as data: the command prints it, and the call turns it into a returned name or an error.
>
> It works in two steps, so that the command's messages stay where they are today. The first prepares: the target session and the legacy slot handling, with their messages. The second signs in and returns the outcome. The command prints between the two; the call runs both.

## A plugin with its own `login()`

Named accounts work the same for it: it is handed the account's credentials. Two protections depend on how it is written, today and after this change:

- The saved session is held until the login reports success when the plugin signs in through `browser_session()`. A `login()` that calls `cache_session` or `cache_login_session` itself saves at once.
- Its observe run is scrubbed by the shape of what is posted, not by the values, since `browser_session()` is not given the credentials.

The documentation of `login_account` says both. Changing them is not part of this work.

## Keeping secrets out of logs

"Secret" here is every login field that `session_identity.is_identifier_field` does not name as an identifier, the rule observe runs are already scrubbed by (`Redaction.from_credentials`), so a `pin` or a one-time code counts; the narrower `SECRET_KEYWORDS` keeps its present uses (masked prompts, the `gp config set` warning, and the legacy slot rule). An account's identifier, such as a username or an email address, is recorded, printed, and logged as today.

- No listing holds any value, secret or not.
- No log line or error holds a secret. This is partly new: the login command prints and logs a failed login's exception text, its traceback, and an unexpected return value as they come. They are scrubbed of the login's secrets, for logins with and without `--as`. Some limits stay as they are: values shorter than three characters are not scrubbed, a message gives the name of the login's session whole even when a secret is part of it, and a failed command's error output is logged as it comes, since graftpunk has no value to look for. What a plugin's own code prints, or logs with the standard library, is not scrubbed. Neither is what a thread that outlives the login writes. The raised `AccountError` gives only the command's exit status.
- A run of a command that is not a login is scrubbed of the text values of every account of that site. A command value is not run for this, so it is not known there, as today.

> **Design note (2026-12-28):** The shared login registers its secrets once, for its whole duration, with the scoped scrub that exists (`graftpunk.logging.log_secrets`), and the text it gives to the console or to an error goes through the same redaction. No log line in the login engine has to remember this.
>
> A command that is not a login reads the accounts file only while it records an observe run. If it cannot read the file, it logs a warning and carries on. It skips a path that is not a regular file, since reading a descriptor would use up what a login needs.

## Testing

- The table above, each stop with its message and status, and that no stop starts a browser or changes a stored session.
- That a named login never reads the variables: with both present, and with the account's password missing.
- The call and the command give the same stored session, and a failed one leaves it as it was, for a generated login and for one that uses `browser_session()`.
- Two logins in one process from two files at the same path each use their own file.
- Each kind of error from the call, checked as a caller would log it: `traceback.format_exception` of the raised error, its whole chain included, holds no sentinel secret, and neither does its `repr` or any of its attributes. The login in this test raises an error that holds the secret, itself caused by another that does.
- A sentinel secret appears in no log, error, or listing, nor in the observe run of a generated login, including when the login raises an error that holds it.
- With no file, the present login tests pass with their assertions unchanged; the only edits are to patch targets in `graftpunk.cli.login_commands` that moved to the new module (`OBSERVE_BASE_DIR`, `list_sessions`, `legacy_secret_field_of`, `get_session_metadata`).
- By hand before release: two accounts of a local sign-in page, through the command and the call.

## Left to the builder

Names of internal modules, the exact wording of messages, and how the shared part is divided.
