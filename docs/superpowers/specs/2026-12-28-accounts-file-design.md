---
type: spec
---

# Named accounts in a separate file

Issue: #419. Status: awaiting the owner's approval. Target release: 1.49.0.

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
- Settings that belong to a plugin (#74), or a default account for commands. `gp session use` and `GP_SESSION` already choose the session.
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

- The first name is the plugin's `site_name`, as typed after `gp`. The second is the account name, with the rule `--as` already has (`[a-z0-9][a-z0-9_-]*`).
- The keys are the plugin's login fields. A value is text. One that is wholly `$(...)` is a command, run through `/bin/sh` when a login needs it and at no other time. The classification is the env file's own (`workstation_env._classify`), so a value in single quotes inside the string stays literal.
- Two plugins that share one saved session (the same `session_name`) can share accounts: when a plugin has no block of its own under `site_name`, the block named for its `session_name` is used.
- The file is read once per process and path. A mode open to others logs a warning, as for the env file.

### In a container or a CI job

The file does not have to hold a secret. A command value inherits the environment and can read a mounted secret, so the file can be part of the image:

```toml
[mysite.store2]
username = "$(printenv STORE2_USERNAME)"
password = "$(cat /run/secrets/store2_password)"
```

A program that keeps the details itself can write a file for one login and point `GRAFTPUNK_ACCOUNTS_FILE` at it, including a `/dev/fd/N` path, since the file is opened once and read to its end.

## What a login does

| Command | The site has no accounts in the file | The site has accounts |
|---|---|---|
| `gp mysite login` | As today | As today: the variables, then a prompt |
| `gp mysite login --as store2` | As today: `--as` only names the session | Uses `store2`, or stops when there is no `store2` |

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

- It does what the command does, with the same code: the account's credentials, the target session, the saved session kept until the login reports success, and the legacy slot handling. It returns the name of the saved session, for `GraftpunkClient`.
- It never prompts and never prints.
- An account that is missing or incomplete raises `AccountError`; a refused login raises `LoginFailedError` with the reason and the page. Neither message holds a value.
- It is a blocking call. From a running event loop it raises an error that says to use a thread.
- An account is required. A program that uses the variables already has its credentials.

The shared part moves out of `cli/login_commands.py` into a module of its own, which the command and the call both use. The command keeps the prompts, the messages, and the exit statuses.

## Keeping values out of logs

- No log line, error, or listing holds a value. A failed command's error output is logged as the env file's is today.
- An observe run of a login is scrubbed of the credentials it used, as today. A run of any other command is scrubbed of the text values of every account of that site. A command value is not run for this, so it is not known there, as today.

## Testing

- The table above, each stop with its message and status, and that no stop starts a browser or changes a stored session.
- That a named login never reads the variables: with both present, and with the account's password missing.
- The call and the command give the same stored session, and a failed one leaves it as it was.
- A sentinel secret appears in no log, error, listing, or observe run.
- With no file, the present login tests pass unchanged.
- By hand before release: two accounts of a local sign-in page, through the command and the call.

## Left to the builder

Names of internal modules, the exact wording of messages, and how the shared part is divided.
