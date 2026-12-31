# Writing a graftpunk plugin

This guide takes one site from a blank directory to an installed, tested plugin.
It is a how-to. For the reference description of each subsystem, see
[How graftpunk Works](HOW_IT_WORKS.md) and the [Reference](#reference) section at
the end.

Every example uses placeholder names: the site is `myshop` at
`https://myshop.example`, the account is `alice@example.com`.

## What a plugin is

A plugin is a Python package that registers one class on the `graftpunk.plugins`
entry-point group. The class subclasses `SitePlugin` and declares what the site
is and what you want to do with it:

```python
from graftpunk.plugins import CommandContext, SitePlugin, command


class MyshopPlugin(SitePlugin):
    site_name = "myshop"
    session_name = "myshop"
    help_text = "Commands for myshop"
    base_url = "https://myshop.example"
    backend = "nodriver"
    api_version = 1

    @command(help="List recent orders")
    def orders(self, ctx: CommandContext) -> dict:
        return ctx.request_json("GET", "/api/orders")
```

The attributes that matter:

- `site_name` is the CLI command group: this plugin is `gp myshop`.
- `session_name` is the base name of the cached session. It defaults to
  `site_name` and is a base, not a storage key: one login per account produces a
  slot per identifier: `myshop@alice-example-com` beside `myshop@bob-example-com`.
- `base_url` is what a relative URL in `ctx.request_json` resolves against.
- `backend` is `"selenium"` or `"nodriver"`. The `SitePlugin` class default is
  `"selenium"`; `gp plugin new` writes `"nodriver"`.
- `api_version` is `1`.
- `requires_session` is `True`. Set it to `False` for a plugin whose commands
  need no cached session.
- `login_config` and `token_config` are optional, and are covered in
  [Login](#login) and in [How graftpunk Works](HOW_IT_WORKS.md#token-and-csrf-support).
- `aliases` is optional: more names `gp` runs the plugin by (see
  [Give the plugin a shorter name](#give-the-plugin-a-shorter-name)).

### Give the plugin a shorter name

A plugin named `myshop-storefront` can also answer to `gp shop`:

```python
from graftpunk.plugins import SitePlugin


class MyshopStorefrontPlugin(SitePlugin):
    site_name = "myshop-storefront"
    session_name = "myshop"
    aliases = ("shop",)
```

In a YAML plugin, `aliases` is a list:

```yaml
site_name: myshop-storefront
session_name: myshop
aliases: [shop]
```

An alias is another name for the same plugin, not a second plugin. `gp shop
orders` and `gp myshop-storefront orders` run the same command on the same
session slot, and `gp session show shop` shows the plugin's session. Credential
variables are still named for `site_name` (`MYSHOP_STOREFRONT_USERNAME`), never
for an alias. `GraftpunkClient("shop")` resolves to the same plugin. `gp --help`
and `gp plugins` list the plugin once, with its aliases beside its name, and
`gp plugin info --json` reports them as `aliases`.

Canonical names and core commands always win. When an alias names a core `gp`
command (`http`, `session`, ...), another installed plugin's `site_name` or
`session_name`, or an alias another installed plugin also declares, gp does not
register it (for either plugin, in the last case), prints one warning saying
why, and runs every plugin under its `site_name` as before. A `session_name` is
reserved because `gp session` and `gp http` take a plugin's session base as a
name: an alias equal to another plugin's would send `gp session clear` to the
wrong session. An alias may equal its own plugin's `session_name`. Every
installed plugin holds its names, including one gp skips because its `setup()`
or a contract check failed, so neither `gp` nor `GraftpunkClient` resolves a
name to a different plugin because one failed to load. `gp plugin check` reports
the same collisions among the plugins in the project, and an alias `gp plugin
new` would refuse as a plugin name.

Declare aliases by assignment in the class body. A `SitePlugin` whose aliases
come from a property or an attribute set in `__init__` gets none, and gp warns
once naming the plugin.

A plugin's aliases are the ones its own class declares. Like the rest of its
configuration, they are not inherited: a subclass with its own `site_name` (a
`myshop-staging` variant of `myshop-storefront`) has no aliases unless it
declares them. An annotation with no value (`aliases: tuple[str, ...]`) is no
aliases. A method named `aliases` (a command of that name) is a command, not
aliases. One alias is written with a trailing comma, `("shop",)`. A value that
is not a list or tuple of names (a bare string, a mapping, a number) never
costs the plugin its load: gp leaves the attribute as it is, so the plugin's
own code reads it as before, registers no aliases, still holds the plugin's
`site_name` and `session_name`, and prints one warning naming the plugin and
the fix, in the same words for a `SitePlugin`, a YAML plugin
and a plugin written against `CLIPluginProtocol`. `gp plugin check` reports it.

Registration happens in the plugin's own `pyproject.toml`:

```toml
[project.entry-points."graftpunk.plugins"]
myshop = "graftpunk_myshop.plugin:MyshopPlugin"
```

### Register through an entry point, not through the plugins directory

graftpunk finds plugins from three sources. The first is the entry-point group
above. The other two are a file loader that imports every `*.yaml` and `*.yml`,
and every `*.py` whose name does not start with an underscore, under
`~/.config/graftpunk/plugins/` (or under `$GRAFTPUNK_CONFIG_DIR/plugins/` when
that variable is set).

Use the entry point. Build the plugin as its own distribution and install it
editable into that project's virtual environment:

```bash
uv pip install -e .   # or: pip install -e .
```

A plugin requires `graftpunk[browser]>=X` (the requirement `gp plugin new`
writes), since logging in needs the browser stack, so installing a plugin
installs `graftpunk`, the full install. Install plugins into an environment with
`graftpunk`, not `graftpunk-lite`: installing one where `graftpunk-lite` is
already installed puts both distributions in the same environment, and
uninstalling either then deletes files the other needs, unless the installer is
told to leave `graftpunk` out (see [Run a plugin on
graftpunk-lite](#run-a-plugin-on-graftpunk-lite)). `graftpunk-lite` is for
using a saved session without a browser: with `load_session_for_api_from_bytes`
under Pyodide or Cloudflare Python Workers, and through the `gp` commands below.
On graftpunk-lite, `gp version`, `gp session list`, `gp session show`,
`gp session use`, `gp config`, `gp plugins`, `gp http` (with or without a stored
session, including one named by `--session`, `GRAFTPUNK_SESSION` or
`.gp-session`), a plugin command (with or without its stored session),
`load_session_for_api` and `load_session_for_api_from_bytes` work, for a session
stored in either format (a pickle or a record). A plugin command that refreshes
cookies or tokens saves them back from lite when the session is stored as a
record. A stored pickle of a browser session needs the browser package to be
written back, so the save is skipped with a `session_save_skipped_load_failed`
warning and the command still exits 0; `copy_session` of it raises
`RealSessionClassUnavailable` (an `ImportError`) and leaves the source slot as
it was. A stored pickle of an API session (`GraftpunkSession`) or of a plain
`requests.Session` is written back and copied as a pickle. Commands that drive a
browser or need a browser session object (recording with `gp observe`,
`gp session export`, and a plugin's `login` command) need
`graftpunk-lite[browser]` or `graftpunk`; without it, those commands print the
install command and exit 1.

The file loader is for a throwaway script that imports nothing but graftpunk.
It has two failure modes that cost real time:

- A loose or symlinked file is imported into whichever interpreter is running
  `gp`. If the file imports a package that interpreter does not have, every
  `gp` invocation in every other environment prints the import error and a
  traceback, including `gp --help`. The other plugins still load, so the
  breakage is noise rather than an outage, and it follows you everywhere.
- A symlink pointing into a working checkout serves whatever is on that branch
  right now. You get stale or half-finished code with no indication that it is
  not what you installed.

After installing, check which file is actually being imported:

```bash
python -c "import graftpunk_myshop; print(graftpunk_myshop.__file__)"
```

The path it prints must be the project you are editing. If it points into a
`site-packages` copy, the editable install did not take and your edits are not
the code being run.

For a tool that drives `gp`, `gp version --json` prints the installed graftpunk
version and the schema number of each payload it reads through `gp`.

#### Run a plugin on graftpunk-lite

A service that only runs a plugin's commands with a session stored elsewhere needs
no browser package. The plugin still declares `graftpunk[browser]`, so tell the
installer to leave `graftpunk` out and name `graftpunk-lite` yourself. In a uv
project, the override's marker is false everywhere, so nothing that requires
`graftpunk` installs it:

```toml
[project]
dependencies = ["graftpunk-lite>=1.47.0", "graftpunk-myshop"]

[tool.uv]
override-dependencies = ["graftpunk ; sys_platform == 'never'"]
```

`uv.lock` still lists `graftpunk` and the browser packages, and `uv sync` installs
none of them. `uv pip install` takes the same line from a file:

```bash
echo "graftpunk ; sys_platform == 'never'" > no-graftpunk.txt
uv pip install --override no-graftpunk.txt "graftpunk-lite>=1.47.0" graftpunk-myshop
```

pip has no override, so install the plugin without its dependencies, and name any
it has besides graftpunk. `pip check` then reports `graftpunk` as missing:

```bash
pip install "graftpunk-lite>=1.47.0"
pip install --no-deps graftpunk-myshop
```

The plugin's lower bound on `graftpunk` is not checked in any of these: keep the
`graftpunk-lite` one at least as high. Store the session as a record
(`GRAFTPUNK_SESSION_FORMAT=record` where the login runs) when a command refreshes
it. Installing `graftpunk` into such an environment later, or a plugin without the
override, puts both distributions there.

The extras a plugin asks of `graftpunk` are left out with it. Name the ones a command
needs on `graftpunk-lite` instead: `graftpunk-lite[s3]` or `graftpunk-lite[supabase]`
for sessions stored there, and `graftpunk-lite[jmespath]` for a YAML command with
`jmespath:` (without it the filter is ignored, with a warning) or a view whose path is
more than dot notation.

## The six steps at a glance

1. [Frame](#frame): pick the name, the commands, the account, and the login shape.
2. [Capture](#capture): record a real browser session against the site.
3. [Understand](#understand): read the recording into a digest of endpoints, login, and tokens.
4. [Scaffold](#scaffold): generate a project filled in from that digest.
5. [Implement](#implement): fill the stubs and make the commands do the real work.
6. [Harden](#harden): tests against fixtures, a green gate, and a check before you publish.

Steps 2 and 3 repeat. One recording rarely covers every flow, and a second
recording aimed at one flow is the fastest way to answer a question the first
digest left open.

## With the skill

graftpunk's repository is also a Claude Code plugin marketplace with one skill.
Install it with `/plugin marketplace add stavxyz/graftpunk` and
`/plugin install graftpunk@graftpunk`. Run
`/graftpunk:graft myshop https://myshop.example/` in an empty directory to create
a plugin, or `/graftpunk:graft` inside a plugin project to add commands to it.
The skill needs graftpunk 1.42.2 or later and `uv` on your PATH.

## Frame

Decide the following before you record anything.

**The name.** It starts with a letter, uses letters, digits, hyphens, and
underscores, does not end with a hyphen or underscore, and is at most 40
characters. It cannot be a reserved top-level `gp` command name (`plugin`,
`plugins`, `session`, `http`, `config`, `keepalive`, `observe`, `version`, and
anything else registered by the time plugins attach). It cannot be `lite` (in
any case), because a standalone project for it would be named `graftpunk_lite`,
which is graftpunk's own browser-free distribution, `graftpunk-lite`. A
hyphenated name maps to an importable package: `my-shop` becomes the package
`graftpunk_my_shop`, the class `MyShopPlugin`, the entry-point key `my-shop`,
and the CLI command `gp my-shop`. `gp plugin new NAME --check-name` checks a
name against these rules and writes nothing.

**The commands.** Write down what you want to get out of the site, in the words
you would use at the shell: `gp myshop orders`, `gp myshop order --order-id
1001`. This list decides which flows you need to exercise while recording.

**The account.** One account per session slot. If the site distinguishes
accounts you care about, plan on logging in as each of them; graftpunk caches
them side by side as `myshop@alice-example-com` and `myshop@bob-example-com`.
`gp myshop login --as alice` names the slot explicitly when the derived label is
not the one you want, which is how you get a short label such as
`myshop@alice`.

**The login shape.** Five shapes come up:

- A plain form: one page, a username field, a password field, a submit button.
  Declarative `LoginConfig` handles it.
- An identifier-first form: the username page submits, then the password page
  appears. Two `LoginStep` entries handle it.
- An identity-provider redirect: submitting sends the browser through one or
  more other hosts before it lands back on the site. Declarative login handles
  it, but see [Login](#login) for `success_url` and `timeout`.
- MFA or a CAPTCHA: the flow needs a human. Leave the browser window visible
  (`headless=False`, which is the default) and let the person solve it.
- No login at all: a site whose data needs no session. Set `requires_session =
  False` on the plugin, leave `login_config` unset, and skip [Login](#login)
  entirely.

**The backend.** Use `nodriver` unless you have a reason not to; it drives
Chrome over the DevTools Protocol with no WebDriver in the picture, which is
what sites with aggressive bot protection look for. Choose `selenium` when you
are writing a login by hand against a synchronous WebDriver API, or when you
need `driver.get_log()` style diagnostics. Both are described in
[How graftpunk Works](HOW_IT_WORKS.md#browser-backends).

## Capture

Record a real browser session against the site:

```bash
gp observe --session myshop --no-session interactive https://myshop.example/
```

`--session` and `--no-session` belong to the `observe` group, so they go before
the subcommand. `--no-session` opens the browser with no cached cookies, which
is what you want the first time: you are recording the login as well as the
flows behind it, and there is no cached session yet. With `--no-session`,
`--session myshop` loads nothing and only names the recording: the run is filed
under `myshop`, the name every later step takes (`gp observe digest myshop`,
`gp plugin new myshop --from-run myshop`). Give the plugin's name, not an
account's: `--session myshop@alice --no-session` is refused, since the label
names an account to load. Without `--session`, a `--no-session` recording is
filed under the name graftpunk infers from the host, the second-to-last label
(`myshop` for `www.myshop.example`, but `example` for `myshop.example.com`),
which `gp observe list` prints. Once the plugin exists and `gp myshop login`
has cached a session, `gp observe -s myshop interactive ...` records with that
session's cookies and files the run under `myshop` too.

Naming a `--no-session` run with `--session` needs graftpunk 1.44.0 or later.
An earlier release refuses the pair (`Cannot use --session and --no-session
together.`): there, run `gp observe --no-session interactive
https://myshop.example/` and use the name `gp observe list` prints wherever this
guide says `myshop` for the recording.

A browser opens at the URL. Log in. Then exercise every flow you listed in
[Frame](#frame): open each page, page through a list, apply a filter, download
an export. The recording is only as good as what you clicked. Press Ctrl+C in
the terminal to stop and save.

When it saves, graftpunk reads the password and username you typed from the
run's credential posts only: each POST, PUT, or PATCH that meets the digest's
rule for a login, by a password field in its body (in a JSON body at any depth,
such as a GraphQL login's `variables.password`) or by being sent where a
recorded login form posts (the digest itself reports POSTs only; the scrub
applies the same rule to PUT and PATCH). It takes a value whose own field name holds `password`, `passwd`,
or `pwd` and no setting's word (`rememberPassword`, `savePassword`,
`passwordless`), or is the name of a recorded page's password input (`pin`),
when it is at least three characters and not `true`, `false`, `yes`, `no`,
`on`, `off`, or `null`; an email address under any field name that is not a
password's (`email`, `username`, `emailOrPhoneNumber`); the email address of an
earlier step posted at a path or with field names holding a step word such as
`login` or `signin`; and with `--wrong-password-first` the
password of the post marked failed. It scrubs them from `network.har`, the
request bodies in `bodies/`, `page-source.html`, `snapshots/`, and
`console.jsonl`, keeping the field names so the digest still finds the login. It leaves any password sent
by a request that is no credential post (a login a script posts elsewhere, a
sign-up, a password change); a password under a name without `password`,
`passwd`, or `pwd` that is not the name of a recorded password input; a
password under three characters, a boolean one, or a flag word; a password
that is part of a field name (`pass`), which it replaces only in its request's
own body; a username that is not an email address (`admin`); the email
address of an earlier step with no step word (`POST /identify`); a credential post whose body it could not read; a value
that `console.jsonl` holds as a number or as an object's key; and response
bodies in `bodies/` and the screenshots. It prints a line
when a credential post's body could not be read (not valid JSON, a body file
it cannot read, or a body not captured). When a recorded page had a password
field, it always prints a note saying how many values it scrubbed and where
from (credential posts, earlier login steps, the post marked failed), and that
the run can still hold a password it did not recognise; the note never says the
run is clean. The note names some of what can remain (a password sent by a
request that is no credential post, one under a name with no hint that is no
password input's name, a boolean or under-three-character one, a username that
is not an email address, copies in response bodies and the screenshots, and one that
`console.jsonl` holds as a number or as an object's key); docs/HOW_IT_WORKS.md lists the rest. A password that is also
an ordinary word is scrubbed everywhere it appears, URLs included, an email
address everywhere but the HAR's URL fields, and a numeric password inside
every number that holds its digits, which leaves such a JSON body invalid. A
password input's name counts on its own page too: a form with no `action`
holding a password input named `code` makes a coupon `code` posted to that page
a password, scrubbed everywhere. The run still holds the session's cookies and tokens, so keep it on
your machine and delete it when you are done.

To have the recording suggest the `failure` text, add `--wrong-password-first`
(`gp observe --session myshop --no-session interactive https://myshop.example/ --wrong-password-first`,
or without `--session myshop` before graftpunk 1.44.0, as above).
Before you log in, submit the login once with the throwaway wrong password the
command prints (`wrong-` and six random letters and digits; never your real one
with a typo), wait for the error to show, and press Enter in the terminal; then
log in for real and go on as above. The attempt counts against the
site like any failed login, so skip the flag when a lockout is close. graftpunk
keeps only up to three short texts from the page after that attempt and no other
text of that page. It scrubs the wrong password from that attempt's own request
body (and from a 307 or 308 resend of it), but not from `page-source.html` or
from response bodies that echo it, which is why it must be a throwaway. The
command needs a terminal to press Enter in.

One recording is usually enough. Take several when the flows are genuinely
separate, or when a first digest leaves a question you can answer by recording
one flow on its own with nothing else in the way.

Runs live under `~/.local/share/graftpunk/observe/<name>/<run id>/`, where
`<name>` is the name `--session` gave and the name inferred from the host
otherwise. A run holds `network.har` plus whatever else that run captured:
`bodies/` for request and response bodies too large to inline in the HAR or
not text, `snapshots/` for the page's DOM at each credential post, read by a
listener gp observe installs in an isolated world of the page as you click or
press Enter (values, scripts, and most text dropped, link and form URLs cut to
their path, and the post's own values redacted, though not one the page renders
across elements; see
[HOW_IT_WORKS.md](HOW_IT_WORKS.md#interactive-mode-gp-observe-interactive))
and for the page read a few seconds after that post's response (structure only,
with no text at all), `page-source.html`, `screenshots/`, `console.jsonl`,
`events.jsonl`, and
`metadata.json`. The same listener reports your clicks and focus moves, and each
credential post's HAR entry keeps those of the two minutes before it as
`request._loginInteractions`: a kind, a selector the page computed (an id or a
name it spells, or a short `tag:nth-of-type(n)` path), the milliseconds before
the post, the page's path, and for a click what it revealed (whether it was on a
button or a link, inside the login, inside a dialog, or on a control the click
before it showed, and the selectors of the fields shown on the page), never text
or a value, with a selector that holds an account value stored as null.

```bash
gp observe list           # every session and its runs
gp observe show myshop    # the newest run for this name
```

A capture holds cookies, tokens, session identifiers, and whatever account data
the pages showed. Treat one as a credential. Never commit one, and never paste
one into an issue. `gp observe fixtures`, the command that derives test files
from a run, is built around that rule: it adds its target directory to
`.gitignore`, refuses to write onto a path git already tracks unless you pass
`--allow-tracked`, and warns when it is writing somewhere no work tree protects.

## Understand

Read the run into a digest:

```bash
gp observe digest myshop
```

It takes the recording's name and, optionally, a run id; without one it reads
the newest run. `--har PATH` digests a bare HAR file from any tool instead of a
run. `--json` prints the complete model rather than the markdown summary,
`--endpoints-json` prints the versioned projection a program reads (uncapped,
not combinable with `--json`, and listing as the login's URLs only the login's
own observations, never a logout or a cart redirect recorded beside it),
`--all-hosts` models every host instead of only the primary host's domain,
`--limit N` raises the cap on how many endpoints the markdown form lists (60 by
default), and `--output PATH` writes to a file. To learn what each endpoint
answers without the session, see [What a dead session
answers](#what-a-dead-session-answers).
Each endpoint in `--endpoints-json` carries the `host` it was recorded on,
beside the run's one `primary_host`, so a program can see a site whose pages
and JSON come from different hosts. Its `body_not_captured` is true when a
recording of the endpoint sent a request body whose fields the digest could not
read. The markdown digest says which of three cases it was:

- `body not captured`: the recorder could not get the body, or the file it was
  written to under `bodies/` is missing or unreadable.
- `body not text`: the body is binary. Every gp recorder keeps it in the
  run's `bodies/` directory, and the line names the file and its size; read it
  there.
- `body left out`: the body was over the capture's max body size, or not text,
  and the capture had no `bodies/` directory to keep it in. gp's own recorders
  (`gp observe go`, `gp observe interactive`, an observed login, and
  `gp --observe=full`) all have one, so this comes only from a capture backend
  that library code built without `bodies_dir`.

`gp plugin new` leaves a `GP-FILL` in the endpoint's stub for each, naming the
stored file for a binary body.

The digest is redacted by construction. It records header names, cookie names,
form field names, query parameter names and observed types, and response shapes.
It never retains a header value, a cookie value, a query value, or a body value,
and every URL it keeps is scheme, host, and path only, with no query string,
fragment, userinfo, or `;params` in any segment, and with a segment that holds
an email address replaced by its placeholder (`/users/{user_id}`). The markdown
digest and `--json` print other path segments as recorded in six places: the
example paths under each endpoint, the URL and redirect target of each login
step, each login form's action line, the login form selectors scoped to that
action, each login form's `source` (the page it was on), and each token's `seen
on` (the page a meta tag or hidden input token was on). A digest of a site whose
URLs carry account or document identifiers is not safe to paste anywhere a
capture would not be. `--endpoints-json` and every generated file print those
paths templated.

An observed type is `str`, `int`, `float`, `bool`, `object` (a JSON object),
`mixed` (JSON values no one type sends), or `list[<element>]` for a query or
form key repeated in one request or a JSON array, where the element is one of
those, `list` (an array inside an array), or `unknown` (only empty arrays were
seen). A query or form value gets a type only when the typed value is sent back
spelled exactly as recorded, so `07030` is a `str` (as an `int` it would go out
as `7030`), and `bool` means the lowercase `true` or `false`; a query or form
parameter that two requests to the same endpoint type differently is a `str`,
which re-sends each value as recorded. A JSON body field keeps its JSON type: a
`null` is not an observation, `int` and `float` together are `float`, two arrays
merge their element types the same way (`list[int]` and `list[float]` give
`list[float]`, and elements of two other types give `list[mixed]`), and any other
disagreement is `mixed`.

Path segments and names are judged apart, because they cost different things: a
name read as an id costs a field the site expects, and a path segment read as an
id costs only an extra placeholder, while a path segment missed keeps its value
in every generated file. A path segment fails closed. One that holds a digit
stays literal only when every part of it (split on `_`, `.`, `-`, `~`, and `$`)
holds no digit, is a word spelled with the consonant pairs English uses and no
run of four or more capitals followed by a digit run of at most two (`address2`,
`windows10`, `ec2`), is a version of at most two digits (`v2`, `v1beta1`;
`v40912` is not), or is a digit run of at most two standing alone, and a lone
digit run is the only part holding a digit (`/page/2` and `step-2` stay literal;
`03-14-87`, `10.0.0.1`, and `acct-12-34` do not). Every other segment holding a
digit becomes a placeholder: a date, a card, phone, or national id number
written in digit groups, a long number, a short random token (`kqzpwmab47`,
`x7Kq29Lp`), or three or more short letter-and-digit parts (`ab12-cd34-ef56`). A
segment the name rule below reads as an id (an email, for one) becomes one too.
The path rule's known limits: a letters-only segment that holds no id stays
literal, and so does a word with one or two digits after it (`smith42`,
`mary12`). A family of many sibling segments that each carry a digit
(`red-widget-1`, `red-widget-2`, ...) collapses by count.

Letters-only siblings get a row of their own beside theirs. When two or more
endpoints agree on method, host, content type, top-level response shape,
trailing slash, and every path segment but one, and that one is letters only in
each (`/search/north-region/items/`, `/search/south-region/items/`), the digest
adds `/search/{search_slug}/items/` and keeps both literal rows as they were.
The placeholder is the segment before it, singular, plus `_slug`
(`/categories/{category_slug}/items/`), or plain `{slug}` when that segment is
not a plain word (`/stores/{store_id}/{slug}/items`); the recording cannot know
what the segment means, so rename the argument in the generated command. A
routing word such as `api` or `search` is never the varying segment, nor is a
file name such as `intro.html` at the end of a path, nor are two spellings of
one word that differ only in case. A one-segment path, a login-flow endpoint, or
a path that would fit two such families never joins one, and when two families
would share one template, both are left out. Sibling HTML pages
(`/account/profile`, `/account/settings`) form families too, and so do JSON
endpoints that wrap different data in one response envelope, though they are
usually separate pages or resources: a family row is an alternative to its
members, never a default. In the markdown digest the family row comes just
before its first member and lists each member's value; in `--endpoints-json` it
is the one row with a `family_members` key. Pass its template to `--command` to
get one command taking the segment as an argument, or pass the literal
templates to get one command each; nothing picks a family for you.

A name is dropped only on strong evidence. Every name position goes through one
rule, `graftpunk.har.paths.holds_an_id`: query, JSON body, and form keys;
response keys; request header names; cookie and token candidate names; and a
login form's element ids, input names, and hidden input names. A name holds an
id when, percent-decoded, it or one of its parts (split on `_`, `.`, `-`, `~`,
and `$`, so a file extension splits off) is an email; a run of six or more
digits (`user_40912873`); hex of twelve or more characters mixing digits and
letters (`a3f9c2d1e0b4`, which also catches a UUID by its last group), or `0x`
and twelve or more hex digits; three or more all-digit parts totalling seven or
more digits (`4111-1111-1111-1111`, `123-45-6789`; a date such as `2024-01-15`
as a whole is a name), or a phone number with its area code in parentheses
(`(555)123-4567`); a prefixed id whose tail is twelve or more characters mixing
upper case, lower case, and digits (`cus_NffrFeUfNV2Hib`), at the start of the
name or of any `_`/`-` part (`otp_cus_NffrFeUfNV2Hib`); or a base64-like token
of twenty-four or more characters switching between letters and digits at least
five times. A response object whose keys are ids as a group (three or more keys
of one length of twelve or more, each an alphanumeric run mixing letters and
digits that does not read as a word with a short number, and not one name with
different trailing numbers such as `addressLine1` to `addressLine3`; push ids
and record ids are such groups) has every key replaced by `{key}`.

A path segment that holds an id becomes a placeholder; a query, body, or form
key or a header name that holds one is dropped and counted, and so is a key that
is not a field name at all (one starting with a digit, holding a character
outside the field-name alphabet, or longer than 64 characters; `$` is inside it,
so OData's `$filter` and WebForms' `ctl00$Main$txtSearch` are field names), each
cause counted apart and stated in its own `GP-FILL` comment in the generated
stub; a response key that holds one becomes `{key}` in the shape; a cookie or
token name that holds one is left out and counted, written in no form (not even
hashed: a hash of a short id is reversed by brute force); and a hidden login
input whose name holds one is dropped and counted.

A login form's roles follow HTML semantics, anchored on its password input: the
one marked `autocomplete="current-password"`, else the first password input. The
username is the input `autocomplete="username"` names anywhere in the form; else
the one `autocomplete="email"` names nearest before the password; else the
text-like input nearest before the password with a username hint (an `email`
type, or a name holding user, email, login, or account); else the text-like
input nearest before it; else, when nothing text-like precedes the password, the
first input after it named exactly `username`, `email`, `login`, or `user`. The
submit is the first submit control after the password (an image input counts),
and a control whose `form` attribute names the form belongs to it wherever it
sits; one outside its form is selected by its id, else by `tag[form="id"]` with
its name or type when that picks it alone on the page, else it is unresolved.
Each other text-like input between the username and that submit is a role keyed
by its name. A checkbox, radio, file, image, reset, range, or hidden input is
never a field role, each role is assigned once, and an empty `type=""` counts as
no type. A registration form (no input marked `current-password`, and either one
marked `new-password` or a second password input named as a confirmation) is
left out, and so is a lone one with a confirmation password; a lone form with
one password marked `new-password` is kept (the attribute misused on a login
form), and a password-plus-PIN form is a login form; a change-password form (a
`current-password` input, a new password, and no username-like input) is not a
login form at all; a stale-session check still counts any form with a password
input as a login page (a `<form>`; inputs outside one do not count there). These
rules are judged on the page's forms alone, so nothing outside a form changes
what a form gives. A login modal that a script sends, whose inputs sit in no
`<form>`, is read only when it is marked as a dialog: a `<dialog>`, or an
element whose `role` starts with the token `dialog` or `alertdialog`, or with
`aria-modal` `true` (in any case). The controls with no form owner (in no
`<form>` and with no `form` attribute, or with a `form` attribute naming no form
on the page) inside one dialog, and not inside a dialog nested in it, make one
more login form, listed after the page's forms. A dialog ends at the end tag
that closes its own element, counting only the start and end tags of its own tag
name, so an unclosed `<p>` or `<li>` or a stray end tag of another element
cannot move it; a self-closing `<div .../>` opens as a browser reads it, outside
`<svg>` and `<math>`; and parsing stays linear in the page's length, however
many dialogs are open. The limit: a dialog element missing its own end tag runs
on to the end of the page, where a browser closes it with the element around it,
so controls after it join its group. The rules above judge its controls (with
its username lookup, extra fields, and submit search ending at its first
button-like control after the password, below), and a dialog with no password,
with a sign-up or password-change shape, or with two password inputs and none
marked `current-password` gives none. Its submit is an explicit one after the
password: an `<input type="submit">` or `<input type="image">`, or a `<button
type="submit">`. Outside a form a typeless or `type="button"` button submits
nothing by itself and may be a show-password or a close button, so one is the
submit only when it says so or stands alone
([#375](https://github.com/stavxyz/graftpunk/issues/375)). Only the buttons
between the password and the next field after it (any input but a hidden one, a
checkbox, or a radio) count, and never one with no text and no `aria-label` (an
icon), one whose `role` is `switch`, `checkbox`, `radio`, `tab`, or
`menuitemcheckbox` or that carries `aria-pressed` or `aria-checked`, or one
holding any of the words `show`, `hide`, `toggle`, `reveal`, `eye`, `visibility`,
`forgot`, `reset`, `help`, `cancel`, `close`, `back`, `remember`, `register`,
`sign up`, `create`, `join`, `with`, `sso`, `passkey`, or a sign-in provider's
name (`google`, `apple`, `facebook`, `microsoft`, `github`, `twitter`, `linkedin`,
`amazon`, `okta`). Of the rest, the submit is the one whose class token, text, or
`aria-label` says it signs in by a whole word (`sign-in-btn`, `SignIn`, "Log
in", "Log on"; "design", "Blog" and `login-help` do not); else the only button
in that range when it says `submit`; else the group's one button-like control
when it is the first after the password. Otherwise the submit is a `GP-FILL`,
as a missing username is. A button's text is its content up to its own end tag,
through any `div`, `p`, `span` or `label` inside it, and is read only to judge
it, never written into the plugin. Its username lookup and its extra fields end at the
first button-like control after the password (any `<button>`, or a submit,
image, button, or reset input): that control is the submit when it is an
explicit one, and otherwise the rule above decides; a username found nowhere
before it is a `GP-FILL` too. So a hidden reset panel's input after a typeless
"Sign in" is never taken (the "Sign in" is the submit), and a show-password
toggle or a Close button right after the password ends the fields there, so an
input after it (a one-time code) is left out, and no button after that input is
taken: a `GP-FILL` is the safer failure than a wrong selector. Each of its
inputs is selected by its id, else by a name no other input on the page shares,
else by a stable attribute (see the fallbacks below), else it is unresolved; a control inside `<noscript>` is left out; its `action`
and `method` are empty; and several such dialogs are listed with one holding a
`current-password` input first, then one whose id or class and whose controls'
ids and names do not name a sign-up (`signup`, `register`, `create`, `join`, and
the like), then in document order. Only a page the run opened with a GET, the
saved page source, or a DOM snapshot (below) shows a dialog login: one in a
POST's HTML response (a failed attempt re-rendered, a search result) is not
read. In recorded HTML, a password outside every form and every dialog gives no
login form: a login built from inputs in a plain `<div>` is not found there, and
neither is a modal that a script renders only after a click, which is in no
recorded HTML response and is in the page source saved when the recording stops
only if it is still open then. `gp observe go` and `gp observe interactive` save
that page too: when the page sends a POST whose body makes it a credential post
by its field names (below), the recorder saves the page's DOM as the user sent
it as `snapshots/<request id>.html`, and the digest reads it as a page the run
opened with a GET, at the URL it was taken on, just before that post, so these
rules and the ones below apply to it unchanged. A form that a recorded GET of
the same page (by host and path) already held is not read from the snapshot
again: the same target, the same visible input names, and the same roles is the
same form, whatever hidden inputs or attributes the page's script added after
load. In a snapshot, and only there, a password outside every form and every
dialog also makes a login group, when it is the snapshot's only one: exactly one
input the role rules take for a password (a password input, or any input marked
`current-password`, whatever its type, a hidden one included) with no form owner
and in no dialog, asking for no new password. With two or more such passwords
there is no such group, since nothing on the page tells a sign-up's passwords
from a login's reliably, and with no other login form the scaffold writes "No
login form detected" with the observations and a commented-out `login_config`
for the author to fill in; a form's or a dialog's inputs belong to it and never
count. The group is bounded by an ancestor element holding at most four such
text-like and password inputs (buttons, checkboxes, radios, and hidden inputs do
not count), never `<html>` or `<body>`: a login block asks for a username and a
password, and a page's wrapper asks for more. The group is the controls inside
the nearest such element that holds a username-like input before the password (a
`username` or `email` autocomplete, an email type, or a name, id, placeholder,
or `aria-label` holding `user`, `email`, `login`, or `account` once hyphens
are taken out, as in `placeholder="Enter your email"` or `placeholder="E-mail"`),
a button-like control after it, and no
button-like control between that input and the password, starting after the last
button-like control before that input (an input with a button of its own, such
as a search box, belongs to something else); else, from the password on, those
inside the nearest such element holding a button-like control after the
password, a password-only group; else the password alone. Only a username-like
input is ever its username, the one with the strongest hint (a `username`
autocomplete, then an `email` autocomplete or an email type, then a name or id),
the last of equal ones before the password. The group's other text-like inputs
after the username (with none, after the password) up to the first button-like
control after the password are extra fields, hinted or not; those before the
username are left out, and with no username-like input the username is a
`GP-FILL`. The snapshot is taken as the user submits, so the control they
pressed is likely near the password, and a show-password toggle's wrapper, which
holds no input before the password, does not stop the walk. A password-only
group or a password alone gets a `GP-FILL` for each missing role saying which it
was. In recorded HTML such an element is as likely the page's layout. The click
that opened a login form is only ever suggested, never generated as a step: a
single recording does not tell reliably which click opened a login (a consent
banner, a hover or press-opened menu, a sign-up-first modal, and an autofilled
username each make the last click before the login a wrong one). The suggestion
comes from the clicks and focus moves `gp observe interactive` keeps before the
form's credential post (`request._loginInteractions`), never from the page's
markup, and only for a login a click can open: a formless group (a dialog's, or
a snapshot's), or a real `<form>` whose password input sits inside a
dialog-marked element (a `<dialog>`, a `role` whose first token is `dialog` or
`alertdialog`, or `aria-modal="true"`), in the HTML the page served or in a
snapshot of the page; a served form whose snapshot copy on the same page is so
marked (a modal its script marks as a dialog when it opens) counts too. Any
other real `<form>` is the login as its page shows it. The candidate is the last
click on a control, not flagged inside the login, before the first focus on one
of the form's field selectors (the recorded ones and their unscoped forms; an id
spelled `#id` or `[id="..."]`, and a `tag[name="..."]`, compare equal whatever
scope comes before them). There is no suggestion when there is no candidate, or
when it picks one of the form's fields or its submit; a click on no control came
after it and before that focus (a `div` or a menu item with a handler may have
opened the login); a navigation of the run started between the click and that
focus, both ends included (a request whose `_resourceType` is `Document`; in a
HAR without it, one sent with `Sec-Fetch-Mode: navigate` or `Sec-Fetch-Dest`
`document` or `iframe`; in a HAR with neither, a GET answered 2xx with HTML; an
HTML fragment a script fetched on the click is no navigation); one of the form's
fields was among the fields shown at it; its page path differs from the first
focus's; the form has no username and a field was focused before the click or
shown at it; the click was inside a dialog or its control was not drawn when the
page was last read before it (`revealed`); or it has no usable selector. A field
the page could select only by a structural path (no id, and a name another input
on the page shares) matches none of the form's selectors, so that form gets no
suggestion. `--endpoints-json` prints the suggestion as the form's
`opener_candidate`, null when there is none. The generated login is the one-step
login it would be without it: above the form's step, a `GP-FILL` says a click
recorded before the form's first field was on that selector, to uncomment the
click-only `LoginStep` written commented out below it if that click opens the
form, and, if it does not, to find the control that does and add a click-only
`LoginStep` with its selector; under nodriver the form's step has a commented
`wait_for` naming its first field, and under Selenium, which refuses a step
`wait_for`, the commented step pauses 2 seconds after the click (`delay`), with
a comment saying to raise it if the form takes longer to appear. The author, or
the graft skill after asking the user whether that click opens the login,
confirms it by uncommenting those lines. A selector in a comment has every
character that is not printable ASCII escaped, and in the commented step and
`wait_for` it is a Python string literal escaped to ASCII the same way and
wrapped as a real argument is (an implicit string concatenation, one chunk a
line), so the generated project passes its own `ruff check` and compiles
commented or not. The step built from a form read from a snapshot carries a
`GP-FILL` saying a click may open the form, with a suggestion or without. In a
`<form>`, each
input is selected by its id, else its name (when no other control inside any
form with the same action shares it: a header mini-login and the main form can
post to one action), else its type (the same way) (`input:not([type])` for a
typeless input), and an id or a name that holds an account value is never used;
a name that holds one, or no name, gets a neutral role key (`field_1`, never a
name another input of the form has) and a `GP-FILL` naming which of the two it
was. A selector by type is used only when it picks one input of the form, and is
never printed without the form scope: when the form's action holds an id the
printed selectors drop the scope, so only an id selector, or a name no other
input on the page shares, is printed. A form whose action is empty or only a
fragment (`#`, `#login`) is scoped to match that, and one whose action names
another scheme than `http` or `https` has no path to template: it keeps its
scope and is printed as written (`javascript:void(0)`), unless its text holds an
id or a token by the path rule (`javascript:go(12345678)`) or an email anywhere
(`javascript:go('alice@example.com', 'ref')`), when it is printed as
`javascript:{id}` and its selectors lose the scope. A role left without a
selector is listed in `LoginForm.unresolved_roles` and the projection's
`unresolved_roles`, and the generated `LoginStep` carries a `GP-FILL` naming it
and why; a username the form has no input for (the password page of a multi-step
login) gets its own `GP-FILL` saying so. Since 1.38.0 (#365), a control the
rules above leave without a selector (one with no usable id or name outside
every form, as a script-rendered login often is, or one of two inputs of a form
that share its type) is selected by the first of these that no other control of
its tag on the page shares, printed unscoped: its `autocomplete` (not `on` or
`off`), its type for a password input (`input[type="password"]`) and for a
`<button type="submit">`, its `placeholder`, its `aria-label`, then a class
token every part of which (split on `-` and `_`) reads as words by
`graftpunk.har.paths.reads_as_words` and holds no digit
(`graftpunk.har.documents.is_build_hashed_class` is False for it): `sign-in-btn`,
`btn-primary`, and `card__title` are used; `css-1x9k3tq`, `sc-bdVaJa`, `kAzCrH`,
`jss123`, `svelte-1x2y3z`, `Button_primary__3kR9v`, and also the written
`col-md-6` and `navbar` are not. A letters-only hash whose parts happen to read
as words can still pass (about 4% of generated emotion `css-` hashes, 1% of
styled-components ids, 3% of Svelte hashes, measured on 100,000 each on
2026-11-04), so a class is the last fallback, used only when it picks one control
on the recorded page. Each value is spelled as the page writes it (a padded
placeholder keeps its spaces), with each CRLF and lone CR read as LF, as the HTML
standard's input stream preprocessing reads them (WHATWG HTML 13.2.3.5; that
Chrome's DOM holds the same is per the standard and not checked against a
browser), and CSS-escaped. These values are never used: one of only whitespace,
one over 80 characters, one holding an id, an email address, or a long number
(`graftpunk.har.paths.holds_an_id`), one holding the `***REDACTED***` a stored
snapshot writes in place of a posted value, and a button's `aria-label`, which
is its text by another name. The digest then leaves a role unresolved when its
selector's value holds a value a credential post of the run sent (the password,
the username, or an email address, compared as
`graftpunk.har.login_signals.holds_an_account_value` compares them), so a
placeholder that shows the username on a recorded HTML page never reaches the
plugin. A label naming the person that holds no posted value
(`placeholder="Welcome back Jane Doe, your username"`) is used as it reads: a
known gap. Reading a label's words through the name gate
(`graftpunk.har.paths.printable_name`) does not close it, because a person's name
reads as words; a rule against a capitalised word after the first separates the
recorded fixtures, but only by that one capital, so it misses a name written in
lower case and drops every title-case label (`Email Address`), and it is not
used ([#375](https://github.com/stavxyz/graftpunk/issues/375)). A submit button none of these picks gets a `GP-FILL` saying it has no
stable selector and naming what was tried; its text is never written into the
plugin, since it can name the account (`Continue as ...`) and a CSS selector
cannot match text. A POST to where a login form a GET
served posts (the same host and path, the action resolved against the page as
requested and compared before any email in it is masked) is the credential post
whatever its password field is named; a form in a POST's own response never
marks that POST, and a slash-less action from a saved page source (`session`,
`./session`), which has no page URL to resolve against, matches any POST path
ending in `/session`, a wider match than a resolved action gets. Each credential
post makes one earlier page the login form's page: among the pages whose form
posts where the post went, the one whose matching form sits on the fewest
recorded pages (a dedicated login page's form, not a site-wide header form),
then the one whose form covers more of the post's body names, then the nearest,
however many assets lie between; a post found by its field names alone (no
recorded form, a saved page source's included, posts where it went) promotes
only the nearest page whose form does not post where the credential post went
(an empty, `#`, or `javascript:` action, or one naming the page itself), and no
page when every earlier form posts somewhere real. When no earlier page holds
such a form, a post found by its field names alone is credited instead to an
earlier page holding a dialog login (above) that shares at least one input name
with the post's body: the dialog sharing the most names, then the page whose
path has the fewest segments (`/` when it was recorded), then the earliest
recorded. A dialog whose inputs have no names is never credited. No dialog is
credited at all when a real login form recorded anywhere in the run (a saved
page source's included) shares a visible input name with any credential post of
the run; a hidden input, such as a site-wide CSRF field, is no shared name. In
such a run the login, the login flow, and `login_config` are as before dialogs
were read: a post that is not credited to a dialog goes to whatever the rules
above give, often no form, and the real form is the login by ranking; the dialog
is still listed in `forms`. When the credited dialog is on more than one
recorded page, counted by host and path, so a reload or a landing back on the
page keeps one page (a login modal shown site-wide), no page's GET is part of
the login flow, since none of them is a login page. A real form a credential
post went to ranks above any dialog a post was credited to, and with no dialog
credited a real form ranks above a dialog; a credited dialog ranks above a real
form that no post went to, which then shares no visible name with any credential
post. When a dialog is the login, every credential post is part of it, as when
no form was recorded, since a later password post cannot be told apart from the
login's; and a page holding only dialogs that a login's redirect chain lands on
stays a hop of that chain. `login_config.url` opens the page of the copy of the
form the generator uses, which for a form on several pages is the copy whose
selectors resolve best (below), not always the page the post was credited to. A
POST whose body asks for a new password (`new_password`, `password_confirm`) is
never a credential post by its field names. Every other page carrying a login
form is an ordinary page and keeps its stub. The same form on several pages is
one form, told by its structure (its element id and each control's tag, type,
name, and id), and is kept as the copy whose selectors resolve best. Among the
forms, one a credential post went to is listed first; among those, the one on
the page that post promoted, then the one the earliest credential post went to
(a login precedes a password change; a post found by its field names alone went
to the form with no target of its own on the page it promoted, so a script
login's form ranks ahead of a later form posting to its own page, such as a
change-email form), then the one whose control names cover the most of the
post's body, then one that sits on no page a credential post did not promote (a
site-wide header form ranks below the main form), then the one with fewer
unresolved roles, so the generator's `login_config` is built from the form the
recording used. Only that login is the login flow: its promoted page; the
credential posts that went to its form, or,
when none did, the posts found by their field names alone to the first target no
recorded form posts to (a script posting elsewhere than the form says); and each
hop of those posts' redirect chains, a request to where the previous hop sent
the client (on the same host) or a POST that submits an OAuth `form_post` page's
form (a post form of hidden inputs only, a `<noscript>` submit button aside and
a `<select>` or `<textarea>` counted as visible, on the previous hop's page,
carrying only the hidden names of that page's forms posting there, to another
host than the page's, hosts compared without case or a default port, as an
identity provider's page posts to the app; a cart or logout form on a landing
page is not one, and neither is a same-site form a script submits). A POST
carrying a password field is never such a hop. A password change, an account
edit, a later password-confirmed action (whatever the login form's action, its
own page's or none), or any later POST answering with a redirect keeps its
commands, and its redirect is not the login's landing page. When the landing is
ambiguous, none is taken and `success_url` gets a `GP-FILL` saying why: a
missing success signal is visible, and a wrong one would fail every login. A
credential post answering 200 (a script login) starts no chain, whatever its
page holds; a chain that rests on a 200 page holding a `form_post`-shaped form
it did not follow (a same-host identity provider's, or a hidden-only logout form
on the landing page) may or may not continue past it; and a chain whose last hop
is a `form_post` submission answering without a redirect leaves the client on a
URL no redirect named; so none of these takes a landing. Each credential post
starts over, so a later post never brings back a landing an earlier post's chain
refused. A landing whose glob would match the login page takes none either,
since a failed login returns there: a later attempt redirecting back to
`/login`, or a landing on `/account` for a login at `/account/login`, whose
`*/account*` matches `/account/login?error=1`.

Each rule is measured in the position it guards
(`tests/unit/test_id_miss_rates.py`). Every entry of a key-position table of
those shapes must be caught as a name, and each sub-rule of the name rule must
be the only catch of one entry. The share of ordinary names read as ids is held
under a ceiling on three corpora: the regression corpus (the names reviewers
raised), a tuned corpus of public SDK and API names (written as a held-out
corpus, and then the name rule's thresholds were set against it), and a fresh
corpus of 229 field, header, and cookie names written after those thresholds
were set and not tuned against. When the rule last changed they read 0 of 482, 0
of 259, and 0 of 229 as ids. Random tokens are covered where they occur, in
paths: the path rule's miss rate on seeded random tokens of each shape is held
under a ceiling (8.2% of eight-character lower-case base36 tokens, most of them
letters only). The name rule's known limit: a short random token used as a field
name (`kqzpwmab47`, `x7Kq29Lp`, `usr_8fk2x9qa`) is kept, and so is any account
value in a shape it does not list.

Here is the output from a recording of `myshop`, with three non-JSON endpoint
blocks elided:

```text
# Observe digest

## Summary
- source: `myshop/20260915-100000-1`
- primary host: `myshop.example`
- hosts: 2, endpoints: 5
- dropped: static=2, third_party=0, other_scheme=0, error=0

## Login
1. GET https://myshop.example/login [200] form_page
2. POST https://myshop.example/session [302] credential_post (email, password) -> /dashboard

- form at `/session` (POST), source: https://myshop.example/login
    - password: `#password`
    - username: `#email`

## Tokens
- header `X-Csrf-Token`, seen on: GET /api/orders, GET /api/orders/{order_id}

## Cookies
- `myshop_session`: set by POST /session: HttpOnly=yes Secure=yes SameSite=Lax Path=/ expiry=session

## Endpoints
### GET /api/orders

- host: `myshop.example`, count: 2, statuses: [200]
- content type: `application/json`
- query params: archived: bool, page: int, per_page: int
- custom headers: X-Csrf-Token
- shape: object{orders, page, total}
- examples: /api/orders

### GET /api/orders/{order_id}

- host: `myshop.example`, count: 2, statuses: [200]
- content type: `application/json`
- custom headers: X-Csrf-Token
- shape: object{id, items, placed_on, total}
- examples: /api/orders/1001, /api/orders/1002

## Other hosts
- `analytics.example.net`: 1 request(s)
```

How to read it:

**Summary** names the run, the host the digest decided the recording was
against, and the counts. The `dropped` line is the honest part: `static` counts
assets and trackers, `third_party` counts requests to hosts outside the primary
host's domain (compared by name, so `api.myshop.example:8443` is inside
`myshop.example`'s domain whatever its port), `other_scheme` counts non-HTTP entries such as the browser's own
new-tab page, and `error` counts entries the parser could not read. A large
`third_party` number on a site you know is single-host means the primary host
was decided wrong; rerun with `--all-hosts` and look again. Do the same when
something you did in the browser has no endpoint: a page can save straight to a
hosted database outside the site's domain, and such a call is only counted, under
**Other hosts**. `gp plugin new` and `gp plugin add-command` refuse that call,
since they read the digest without `--all-hosts`, so write its command by hand.

**Login** is the credential post and the entries around it, in order, with field
names but never field values, plus the CSS selectors of any login form found in
the captured HTML. This is what fills in `LoginConfig`. The `-> /dashboard` on a
redirecting credential post is where the login landed, and is what
`success_url` is derived from.

**Tokens** lists header, meta-tag, hidden-input, and cookie candidates whose
names look like tokens (a hidden input in a form or not), and the endpoints or
pages each was seen on. A candidate is a name, not a value, and not yet a
decision: see [How graftpunk Works](HOW_IT_WORKS.md#token-and-csrf-support)
for turning one into a `Token`. A line such as ``- header `x-csrf` carried the
value of hidden input `csrf` on GET / on 8 of 8 requests`` is a pairing by
value: on 8 of the 8 requests that sent the header, its value equalled that
source's as `Token.from_hidden_input` reads it (the value itself is never
printed). A paired source is listed as a candidate whatever its name. The
scaffold writes it as
`Token.from_hidden_input(name="csrf", header="x-csrf")`, with `page_url=` when
the page is not `/`; a cookie pairing is `Token.from_cookie` and a meta tag's is
`Token.from_meta_tag`. A header no source matched pairs by name with a meta or
cookie candidate as before, never with one the recording shows it did not carry.

**Cookies** has one line per cookie a host the digest kept (the primary host's
domain, or every host with `--all-hosts`) set or sent, never its value. A cookie
a response set shows the endpoints that set it and the attributes they gave it:
`HttpOnly`, `Secure`, `SameSite`, `Path`, and `expiry` (`session`,
`persistent`, or `past` for a response that deletes it). When responses gave it
different attributes, each set follows its own `set by`, separated by `;`.
`unknown` is an attribute the recording does not settle, `-` one the response
did not set, and `Path=(not shown)` a path holding anything outside a plain
path. A cookie no response the digest kept set says so (a recording made with a
cached session never sees the session set, and the digest leaves static and
third-party responses out). A name that reads as a value is counted here and
printed in no section, Login and Tokens included. A header name that reads as a
value is held back the same way: an endpoint's block and the Tokens section
each say how many they leave out. So is a meta tag's or hidden input's
token candidate name, counted in the Tokens section, and a query parameter's or
posted body field's name, counted in the endpoint's block and the login step; a
generated stub does not send such a parameter and says how many it left out, so
add it by hand. See
[How graftpunk Works](HOW_IT_WORKS.md#building-a-plugin-from-a-recording) for
each word.

**Endpoints** is one block per method and templated path. Path segments that
look like identifiers collapse into named parameters, so five requests for
five order ids become one `GET /api/orders/{order_id}` with a count of five. The
rule is the path rule above: a segment collapses when it holds a digit outside
the literal shapes (`/orders/1001`, `/products/red-widget-2024`, `2026-09-23`,
`4111-1111-1111-1111`), when the name rule reads it as an id (a UUID, a hex or
random token, a prefixed id such as `cus_NffrFeUfNV2Hib`), or when it holds an email
address (percent-encoded or not); `/page/2` and `/api/v2` stay literal. It errs
toward collapsing: a route segment that carries a digit beyond a short trailing
run (`html5player1`) becomes a parameter too, which costs a readable name and
never commits an id.
Each block carries the observed statuses, the content type, the query and body
parameter names with the types the recording showed, the names of any
non-standard request headers, a summary of the JSON response shape, and up to
three real example paths.

An HTML page that keeps its data in an inline script gets one more line under
its `shape: non-JSON`, `inline JSON state:` followed by the target and the shape
(`window.App.props` and `object{results, search, total}`). Its
`--endpoints-json` entry carries the same as `inline_json`, with `target` and
`shape`; no other entry has the key. Such a page is often the
one holding a site's results even though its shape line reads like navigation
chrome. Two forms are recognised: a script assigning a JSON object to a dotted
name of two or more parts (`window.App.props = {...}`, `App.props = {...}`), and
a `<script type="application/json">`, named by its id (`script#__NEXT_DATA__`)
or, without one, as `script[type="application/json"]`. Scripts a browser would
not run are skipped: one inside an HTML comment, an attribute, a `<template>`, or
a `<textarea>` or other text element, and an assignment inside a JavaScript
string or comment. Two limits remain (docs/HOW_IT_WORKS.md has them): a regular
expression literal is read as code, and the HTML parser's escaped-script states
are not modelled. A `var`, `let`, or `const` declaration, a bare or
bracketed name, `JSON.parse("...")`, a JavaScript object literal that is not
JSON, an array, a script with a `src`, and `application/ld+json` are not read.
An object spelled in fewer than 512 characters is ignored, and of the rest the
largest is reported. Only names and kinds are kept, by the response shape's
rules. An assignment's target is printed as written when it is a plain dotted
name of at most 64 characters, with a part that looks like an id printed as a
placeholder (`window.{window_id}.props`); a JSON script's id is printed when it
is a plain HTML id (letters, numerals, `_`, `.`, and `-`, such as
`script#app-state`), and as `script#{id}` when it is not or looks like an id
(`k3-m9-p2-q7`). `gp plugin new` and `gp plugin add-command` keep such a page's
request as it is and add a comment naming the target and the shape, then a
commented `inline_state(page)` function that calls `read_inline_json` from
`graftpunk.har.inline_state`, the digest's own scan, so it returns the object
the digest reported. To return the object, uncomment the function, return
`inline_state(ctx.request_text(...))` with the request's own arguments, and set
the return annotation to `dict`.

What the digest cannot tell you:

- What a parameter means. `archived: bool` says the site sent `archived=false`,
  not what archiving does or what `true` returns.
- How pagination terminates. You can see `page` and `per_page`; whether the
  last page is an empty list or a 404 is something you have to try.
- Which endpoint you actually want. A page load fans out into a dozen requests,
  and the one carrying the data you saw on screen is not always the one with the
  highest count.
- Anything about a flow you did not exercise. An endpoint that is not in the
  recording is not in the digest.

The fastest way to answer any of these is another recording aimed at one thing.
Record a session where you do nothing but page to the end of the order list, and
the digest of that run answers the pagination question with no other traffic in
the way.

### What a dead session answers

Run `gp observe probe` to find out what each endpoint answers when the session is
gone. A site can answer such a request with a 401, with a login page, or with a
200 whose data is empty, and your plugin has to tell that from a live answer.
The probe replays a run's safe requests without the session and records each
answer. The step is optional.

```bash
gp observe probe myshop --dry-run
gp observe probe myshop
```

Start with `--dry-run`, which prints the plan and sends nothing, and read the
plan before you send it: the skip rules below work on names and words, and only
you know what a path does on this site. Without `--dry-run` the command prints
the same plan, asks, and sends:

```text
hosts: myshop.example, api.myshop.example
requests: 4, one at a time
  GET /account
  GET /api/me
  POST /graphql (Viewer)
  GET api.myshop.example/stock
skipped: 6
  GET /login: auth_url
  POST /login: method
  POST /graphql (AddToCart): not_a_query
  GET /reset-guide: unsafe_segment
  GET /export: secret_value
  GET /logout: logout_url
These requests go to the live site from this machine.
No cookies or credential headers are sent.
URLs and GraphQL bodies are sent as recorded and may hold account ids.
A redirect within the site is followed.
The site may log them or rate-limit this address.
Send these requests? [y/N]: y
[1/4] GET /account
[2/4] GET /api/me
[3/4] POST /graphql (Viewer)
[4/4] GET api.myshop.example/stock
```

The first line names every host the planned requests go to, and a line whose
endpoint is on another host than the primary one starts its path with that host.
A request whose URL has a query ends with the query's parameters, such as
`GET /index.php (query: do=purge_account, uid)`, because the path alone can hide an
action. At most five names are shown, each with its value only when that is a plain
word, and then how many are left. In the plan and the numbered lines, a path segment,
an operation's name, or a parameter's name or value that contains a recorded password
of 4 characters or more, or another recorded secret of 6 or more, is printed as
`{hidden}`.

The command prints a numbered line before it sends each endpoint's request. It
then prints the path of the file it wrote and the summary described under
[Reading the result](#reading-the-result).

The command takes the recording's name and, optionally, a run id; without one it
reads the newest run. `--yes` sends without asking. `--limit N` caps how many
endpoints are probed (50 by default); one endpoint can take up to five more
requests when the site redirects. `--delay SECONDS` is the wait between two
requests, redirects included, from 0 to 3600 (1.0 by default).

#### What is sent

The requests go to the live site from your machine. A site can count them against
its rate limit or its bot protection, and a site that judges by address could then
refuse a session signed in from the same machine. Whether a given site does so was
not measured. The delay keeps the rate low, `--limit` caps the number of endpoints,
and the probe stops at the first 429. On a site where a refused session is costly,
lower `--limit`, or do not probe it.

Each probed endpoint gets
one of its recorded requests: a `GET`, or a GraphQL `POST` whose every operation
is a query. The URL goes out as recorded. A GraphQL `POST` sends its recorded
body, so its variables go out as recorded too, and both may hold account ids.

A request carries the recorded `User-Agent`, and the recorded `Accept` and
`Accept-Language` when there are any; `Accept-Encoding: gzip, deflate`;
`Content-Type: application/json` on a GraphQL `POST`; and what the HTTP client
adds itself, such as `Host`. It carries no cookie, neither a recorded one nor
one the site sets along the way, and none of the recording's `Authorization`,
`Proxy-Authorization`, `Referer`, `Origin`, `X-Requested-With`, or custom headers.
`~/.netrc` is not used. Proxies come from the environment (`HTTP_PROXY`, `HTTPS_PROXY`,
`ALL_PROXY`, and `NO_PROXY`) or, on macOS and Windows when none is set there,
from the system settings, as requests chooses them. When an endpoint it would probe
has no recording it may send with a `User-Agent`, the command refuses the run before
it sends anything.

Requests go only to the digest's default scope: the primary host's domain and its
subdomains, on any port. When the primary host is an IP address, the scope is
that address and port alone.

A redirect is followed within that scope, at most five times for one endpoint,
and a 307 or 308 repeats a GraphQL `POST` with its body. A redirect to another
site, to a scheme other than `http` and `https`, or to a URL with a username or
password in it is recorded and not requested. Neither is one whose path or query
holds an action word of `unsafe_segment` below, or one that goes from https to
http. The other rules below do not apply to a redirect's target, so a redirect to
a login or a logout path is followed.

The probe stops sending when the site answers 429, or 503 with a `Retry-After`
header, and marks the endpoints left `rate_limited`. It also stops at an answer whose
headers cannot be read, such as one with two lengths in `Content-Length`, because the
status is lost and may have been a 429. That request is `request_failed`, and the
endpoints left are marked `unreadable_answer`. Ctrl+C stops the command
with exit code 130 and writes nothing, so an earlier probe's file stays as it
was.

#### What is skipped

Every other endpoint is skipped, with one of these reasons:

- `off_scope_host`: the host is outside the scope, or two URL parsers read a
  different host from the URL.
- `method`: it is neither a `GET` nor a GraphQL `POST`, or it is a `GET` that was
  recorded with a body.
- `auth_url`: the path names a login (`/login`, `/login.php`, `/session`,
  `/token`, `/sso`, and the like).
- `logout_url`: a word of the path, or of a query parameter's name or value,
  names a logout: `/logout`, `/doLogout`, `/sign-off`, and `?action=logout`. A
  page that only links back to one (`/help?returnUrl=/logout`) is skipped too.
- `login_flow`: the request was part of the recorded login.
- `unsafe_segment`: a word of the path, or of a query parameter's name or value,
  is `unsubscribe`, `confirm`, `verify`, `activate`, `delete`, `remove`,
  `cancel`, `approve`, or `reset`. Words end at every character that is not a
  letter or a digit and at a change of case, so `/removeItem`, `/delete.json`,
  and `?delete=3` are skipped, and so are harmless pages such as `/reset-guide`
  and `?sort=delete_date`.
- `not_a_query`: its GraphQL holds a mutation or a subscription, alone or beside
  a query, or its URL carries a batch of operations.
- `persisted_query`: the request names a GraphQL operation stored on the site
  instead of carrying its text, so what it does cannot be read. A `GET` on a
  GraphQL path gets this reason unless its URL carries a query's text, or has
  neither parameters nor a segment after the one that names `graphql`.
- `unparsed_document`: its GraphQL document cannot be parsed. For a `GET` this
  applies only when the path contains `graphql`; elsewhere `query` is taken for
  a search term.
- `secret_value`: the URL or the GraphQL body holds a credential, by the rules
  below.
- `jwt`: the URL or the GraphQL body holds a JSON Web Token.
- `no_recording`: the run holds no request to replay, for example for a GraphQL
  operation recorded only inside a batch.
- `over_limit`: `--limit` was reached.

A `secret_value` skip has three causes:

- The URL holds a username or password before its host.
- A name reads as a credential's, such as `token`, `key`, `code`, `password`,
  `signature`, or `session_id`, whatever its value. In a URL that is the name of a
  query or path parameter. In a GraphQL body it is the name of a variable that is
  sent or has a default, of an argument, or of any other key at any depth.
  `sortKey`, `cache_key`, and the keys of a group or an order are not credentials,
  and in a GraphQL body neither is a name that is exactly `key`, `code`, or `login`,
  as in `metafield(key: "color")` or `user(login: "ada")`.
- The URL or the GraphQL body holds a recorded secret: the value of a cookie or
  token the digest flags or of a request header with a credential's name
  (`Authorization`, `X-Api-Key`), or a password the run sent. One of 12 characters
  or more is found anywhere in the path, the query, or the body. One of 6 to 11
  characters counts in a URL only as a whole path segment, parameter name, or
  parameter value. A password counts whatever its length: a short one as such a
  whole piece of a URL, or as a whole string of a GraphQL body. A flag sent under a
  password's name (`true`, `false`, `on`, `off`, `yes`, `no`, `0`, or `1`) is no
  password unless it was typed into a recorded login form's password field.

The rules read the path and the query as recorded and after up to three rounds
of percent-decoding. The word and credential rules also read the parameters of a
URL given as a value, and the credential rules those of a URL in a GraphQL
body's string.

The rules cannot catch everything. An action under another word (`/purge`,
`/disable`) or run together in lower case (`/deleteitem`) is sent. A secret is
also sent, under a parameter name that does not read as a credential's, when it
is shorter than 6 characters and no password, differs in letter case from the
recorded value, or is held by no flagged cookie, token, or header. In a GraphQL
body one shorter than 12 characters is sent unless it is a password. When the plan
lists a request you do not want sent, answer no.

#### What the answer is compared with

The probe compares each answer with a baseline: the last recording of that
endpoint that answered with a 2xx while you were logged in. It is also the
request that is sent. A recording with a response body is preferred to one
without, and when the skip rules refuse the preferred recording the next one is
tried, so an endpoint is skipped only when they refuse all of them.

You count as logged in from an accepted login to the next logout. When the
digest found no login in the run, everything before the first logout counts.

- A login is a credential post the digest reads as the login's. One that
  answered 400 or more, or that you marked as the wrong password while recording
  with `--wrong-password-first`, is refused and changes nothing. A site that
  answers a wrong password with a 200 or a redirect looks as if it accepted it,
  unless you marked it.
- A logout is a request whose path holds a logout word in any segment, such as
  `/logout` or `/api/logout/all`, or that has a query parameter whose whole name or
  value is one; a `DELETE` on a login path,
  such as `DELETE /api/session`; or a GraphQL mutation whose name starts with a
  logout word, such as `LogoutUser`.

When one path was recorded on several hosts of the site, only the recordings made
on the endpoint's own host are sent or compared with.

An endpoint with no such recording is still probed, with the recording the
digest would write a fixture from. There is then nothing to compare with: the
answer is never classed `empty_data`, `html_for_non_html`, or
`same_as_logged_in`, and is never the suggested check. A stub note, when there is
one, also says that a live session may be answered the same way.

#### What is recorded

The answers go to `logged-out.json` in the run's directory, readable only by you
(0600), and a new probe replaces it. It is written to a temporary file there and
renamed, so a write that fails leaves the earlier answers. It holds no body, query
value, or cookie, and no value of a header, only the names of the headers that were
sent and those in `withheld_headers`, and whether a proxy was used. For each
endpoint it keeps:

- `endpoint_key`, `entry_index`, `method`, `graphql`, and `host`, which say which
  endpoint it is.
- `withheld_headers`, the custom headers and `X-Requested-With`, when the recording
  sent them and the probe did not, and `withheld_unnamed`, how many more there are
  whose name the digest does not print. The headers a browser adds by itself, such as
  `If-None-Match`, `Range`, `DNT`, and `Device-Memory`, are not among them, and
  neither are `traceparent`, `tracestate`, `baggage`, and `sentry-trace`.
  `Referer` and `Origin` are withheld too and are not listed: a browser sends them
  on nearly every request, so they would put every refusal in doubt. A site that
  refuses for lack of one of them reads as `rejected` with no such doubt.
- `recorded_status`, `recorded_media_type`, `recorded_size`, and
  `recorded_json` (whether the body parsed as JSON), which describe the baseline.
  Without one they are null, empty, 0, and false.
- `not_probed`, the reason of an endpoint that got no answer, with `error`, the
  type of the failure when its request failed; or `class` and `login_signal` for
  one that did.
- `first_status` and `location`, the first answer and its redirect's scheme, host,
  and templated path; `redirects`, how many were followed; `final_status`,
  `final_path`, and `final_location`, the same of the last answer; `offsite_host`,
  the host of a redirect to another site; `unfollowed`, true when the last answer
  is a redirect within the site that was not followed; `media_type`;
  `holds_login_form`, whether the answer was a page with a password form;
  `body_length`; and `cut`.
- `emptied_paths`, the fields that came back empty; `emptied_lists`, the lists
  that came back as `[]`; `emptied_count`, which also counts the fields whose
  name does not read as a name; and `emptied_check`, how to check the first of
  `emptied_paths` (`"empty"`, `"null"`, or no value when no simple check works).

The probe reads at most 256 KiB of a body, for at most 10 seconds. An answer it
did not read to the end has `cut` set and is judged on what arrived, so a long
JSON answer cannot be parsed and is classed `other`. A body that breaks off, that
is not what its encoding says, or that is in an encoding other than gzip or
deflate is not used at all: it is `cut`, and only its status, its media type, and
its redirects count.

A request that cannot be made, that waits more than 10 seconds to connect or for
the answer to begin, or whose connection breaks before the answer's headers is
marked `request_failed` with the type of the failure, such as `ConnectionError`,
and the run goes on, except after an answer whose headers cannot be read. The
10-second limit on a body is checked between reads, so the last read can overrun it
by 10 seconds. Nothing limits a server that keeps sending a byte within each 10
seconds in its response headers or in the line that gives a chunk's size; Ctrl+C ends
such a run.

A `logged-out.json` that graftpunk cannot read, because it was edited or written in
another version's schema, is ignored: the run digests as one that was not probed.
The digest says so in one line, which `--json`, `--endpoints-json`, and
`gp plugin add-command` print on stderr. Run the probe again to replace the file.

#### Reading the result

Each answer gets the first of these eleven classes that fits:

- `rejected`: 401 or 403.
- `redirect_offsite`: a redirect to another site, or to a URL with another scheme
  or a username or password in it.
- `login_page`: a page with a password form (`login_form`), unless the baseline
  holds one too, or a page on a login path (`auth_path`).
- `rate_limited`: 429, or 503 with `Retry-After`.
- `not_found`: 404.
- `server_error`: any other status of 500 or more.
- `graphql_error`: JSON with a list of `errors` and no `data`, unless the
  baseline answered with errors too.
- `empty_data`: a JSON object in which every field the baseline filled is now
  null, `[]`, `{}`, or missing. Fields are compared three levels deep.
- `html_for_non_html`: some other HTML page where the baseline is another type.
- `same_as_logged_in`: JSON of the same shape as the baseline's, compared at every
  depth, with the first item standing for its list. Only the shape is compared, so
  the endpoint may be public, or a value in it may differ.
- `other`: anything else. A site that says a session is dead in a value, such as
  `{"loggedIn": false, "user": null}`, is here, because `false` is a value.

An answer that ends on a redirect within the site is `other` too, whatever type it
declares: the sixth redirect in a row, one to an action, or one from https to
http. Its line says `redirects did not end`.

After a probe, the digest adds one line to each endpoint's block. Some examples:

```text
- logged out: 401 application/json, rejected
- logged out: 302 to /login, then 200 text/html, login_page (login_form)
- logged out: 302 to elsewhere.example, application/json, redirect_offsite
- logged out: 200 application/json, empty_data (data.viewer, data.orders)
- logged out: 200 text/html, cut, other
- logged out: request failed (ConnectionError)
- logged out: not probed (method)
```

Each status is followed by the target of its own redirect, as in
`301 to /start, then 302 to elsewhere.example`. A target within the site has its
host before the path when that is not the host the request went to.

An `empty_data` line names at most five fields and then says how many more there
are.

The digest also adds a `## Logged out` section, and `gp observe probe` and
`gp plugin new` print the same lines:

```text
probed logged out: 4 (rejected 1, login_page 1, empty_data 1, same_as_logged_in 1); not probed: 6 (auth_url 1, logout_url 1, unsafe_segment 1, not_a_query 1, method 1, secret_value 1)
suggested session check: GET /api/me, rejected: request_json raises SessionRejectedError on a dead session there
```

Failed requests have a count of their own (`failed: 1`). The suggested check is
an endpoint whose baseline is JSON, chosen in this order:

1. A `GET` on which `ctx.request_json` already raises `SessionRejectedError` for
   a dead session. The one with the smallest baseline is taken.
2. A GraphQL query whose data comes back empty. The line names the field to
   check and what a live session gives: `check that data.viewer is not empty`,
   or `check that data.cartCount is not missing or null` for a number, a
   boolean, or a list, since a live session may answer `0`, `false`, or `[]`
   there. A list that came back as `[]` is never the check, because a live
   session may have nothing in it either.
3. A GraphQL query that answers with `errors` and no `data`.
4. A `GET` that answered 401 or 403 and whose recording sent a header counted in
   `withheld_headers` or `withheld_unnamed`. The line ends with `the refusal may be for a header the probe left out`.

The line names the endpoint's host when that is not the primary one.

When none qualifies, the line says so:

```text
suggested session check: none chosen
```

A 401 or 403 does not always mean the missing session. A site can refuse a request
that lacks a header such as `X-Api-Key` or `X-Requested-With`, which the probe never
sends; the stub's comment then names the headers the recording had and the
probe left out, and says `a header whose name is not shown` for one the digest does
not print. A site with bot defence can refuse the probe itself, which is a plain HTTP client.
When every probed endpoint answered 401 or 403, a warning after these lines says
so. Compare with what a logged-in command gets before you rely on the result.

`gp plugin new` and `gp plugin add-command` write a comment in the stub of a
probed endpoint. It says that the request call already raises
`SessionRejectedError` (and, when the recorded page holds a login form too, that it
raises on that page as well), or it is a `GP-FILL` with the check to add, or it says
that the answer cannot tell a dead session:

```python
        # GP-FILL: logged out, this endpoint answers 200 with data.viewer, data.orders empty, which
        #   no status check sees; check it, for example: if not body["data"].get("viewer"): raise
        #   SessionRejectedError(...)
```

There is no comment when the endpoint was not probed or the answer gives nothing
to act on: `redirect_offsite`, `other` (unless it is a page with a password form and
the stub calls `request_json`), an HTML page that was cut (in a stub that
calls `request_json`), and any status of 400 or more except 401 and 403, since
the request call raises for the status before it reads the body.

In `--endpoints-json`, a row that got an answer carries `logged_out`, with
`class`, `login_signal`, `final_status`, `media_type`, `emptied_paths`,
`emptied_lists`, `withheld_headers`, and `withheld_unnamed`. In `--json`, every row
the file has an entry for carries `logged_out` with all the fields listed under [What is
recorded](#what-is-recorded), where `class` is named `probe_class`, and
`logged_out_summary` holds the counts and the suggested check.

## Scaffold

Generate the project from the run:

```bash
gp plugin new myshop --from-run myshop
```

The two `myshop`s are different arguments that happen to coincide here. The
first is the plugin name you chose in [Frame](#frame); the second is the
recording's name from `gp observe list`.

The options:

- `--from-run SESSION` fills the scaffold from that recording's newest run.
- `--run RUN_ID` picks a specific run instead of the newest. It requires
  `--from-run`.
- `--url URL` sets `base_url`. Without `--from-run` it is the only source of
  one. With `--from-run`, `base_url` comes from the digest's primary host, and
  an explicit `--url` overrides it (use that when the primary host is a CDN or
  an API subdomain you do not want as the base). It must be an `http://` or
  `https://` URL with a valid host and port; `--url myshop.example` is refused,
  since no path resolves against it. A site whose pages and JSON come from
  different hosts needs no `--url`: each stub requests the host its endpoint was
  recorded on (see [What gets filled in](#what-gets-filled-in)).
- `--dir PATH` is the target directory (the working directory by default).
- `--backend nodriver|selenium` sets the generated `backend` attribute
  (`nodriver` by default).
- `--new` is a guard: a new project, never an addition to a suite. With a
  `--dir` that itself holds a `pyproject.toml`, where the command without it
  adds a member to that suite, `--new` refuses, writes nothing, and prints the
  same command with a `--dir` beside that project to run instead. Only `--dir`
  itself is checked, so `--new` with a subdirectory of a project writes there.
  Elsewhere it writes in `--dir`, as without it.

### The two modes

With no `pyproject.toml` in `--dir`, it writes a new project:

```text
.gitignore
README.md
pyproject.toml
src/graftpunk_myshop/__init__.py
src/graftpunk_myshop/plugin.py
tests/conftest.py
tests/fixtures/myshop/.gitkeep
tests/test_plugin.py
```

With a `pyproject.toml` that already declares the `graftpunk.plugins`
entry-point group, it adds a plugin to that suite instead, writing only the new
files and editing the existing `pyproject.toml`:

```text
src/graftpunk_otherstore/__init__.py
src/graftpunk_otherstore/plugin.py
tests/fixtures/otherstore/.gitkeep
tests/test_otherstore.py
```

The edit adds the entry point and the wheel package:

```toml
[project.entry-points."graftpunk.plugins"]
myshop = "graftpunk_myshop.plugin:MyshopPlugin"
otherstore = "graftpunk_otherstore.plugin:OtherstorePlugin"

[tool.hatch.build.targets.wheel]
packages = ["src/graftpunk_myshop", "src/graftpunk_otherstore"]
```

Each plugin gets its own `tests/fixtures/<name>/` directory, in a new project
and in a suite alike, because fixture filenames are derived from endpoint paths
and two plugins in one suite can share a path; `<name>` is the plugin's module
name (`my_shop` for `my-shop`). A project generated before graftpunk 1.44.0 keeps
its first plugin's fixtures directly in `tests/fixtures/`, and every gp command
reads it that way for as long as it has no `tests/fixtures/<name>/`. Suite mode
does not touch `tests/conftest.py`, which was written for the first plugin. The new plugin's test module binds its own environment
scrubber and fixtures check instead, over its own directory alone
(see [Keep the developer's own environment out of the tests](#keep-the-developers-own-environment-out-of-the-tests)).

A directory holding a `pyproject.toml` that is not a plugin suite is refused
with a message saying so. Nothing is overwritten, ever: if any target path
exists, the command refuses and writes nothing at all.

### What gets filled in

From the digest above, `src/graftpunk_myshop/plugin.py` comes out as this, with
the `api_orders_by_order_id` and `dashboard` stubs elided:

```python
"""myshop plugin.

Verified against a real account on: (none yet)
"""

from __future__ import annotations

from graftpunk.plugins import (
    CommandContext,
    LoginConfig,
    LoginStep,
    PluginParamSpec,
    SitePlugin,
    command,
)


class MyshopPlugin(SitePlugin):
    """Commands for https://myshop.example."""

    site_name = "myshop"
    session_name = "myshop"
    help_text = "Commands for myshop"
    base_url = "https://myshop.example"
    backend = "nodriver"
    api_version = 1

    login_config = LoginConfig(
        steps=[
            LoginStep(
                fields={
                    "password": "#password",
                    "username": "#email",
                },
                submit="#sign-in",
            ),
        ],
        url="/login",
        failure="GP-FILL: text on the page indicating login failure",
        # GP-FILL: success, a CSS selector for an element that is on the page this login lands on
        #   and not on the login form itself.
        success_url="*/dashboard*",
    )

    # token_config = TokenConfig(tokens=[Token.from_meta_tag(name="...", header="...")])
    # GP-FILL: unpaired token candidate: header 'X-Csrf-Token'

    @command(
        help="GP-FILL: describe api-orders",
        params=[
            PluginParamSpec.option(
                "archived",
                type=bool,
                click_kwargs={"is_flag": True, "flag": "--archived/--no-archived"},
            ),
            PluginParamSpec.option("page", type=int),
            PluginParamSpec.option("per_page", type=int),
        ],
        endpoint="GET /api/orders",
    )
    def api_orders(
        self,
        ctx: CommandContext,
        archived: bool | None = None,
        page: int | None = None,
        per_page: int | None = None,
    ) -> dict:
        """
        GET /api/orders: seen 2 time(s) in run myshop/20260915-100000-1.

        Shape: object{orders, page, total}.
        """
        # This request is the endpoint= declared on @command above: change both together.
        return ctx.request_json(
            "GET",
            "/api/orders",
            role="xhr",
            params={
                "archived": archived,
                "page": page,
                "per_page": per_page,
            },
            headers={
                "X-Csrf-Token": "GP-FILL",
            },
        )
```

What came from the digest: `base_url` from the primary host; the `LoginStep`
selectors from the captured login page, the submit selector too, which the
digest's markdown form does not print; `url` from the page the form was on (the
page the engine opens, not the `/session` the form posts to), or, for an
identity provider's form page that an app GET on another host redirected to,
that app GET, since the provider's page opened directly lacks the state the
redirect carried; `success_url` from the redirect the credential post answered
with; one command stub per endpoint, the login flow's own endpoints excluded,
JSON endpoints first, up to twelve, each with the observed query parameters as
typed keyword arguments (and, for a `POST`, `PUT`, or `PATCH`, the observed body
fields too, sent as `data=` when the recording posted a form and as `json=`
otherwise, either way with only the fields the caller gave, and a body field no
option can send as recorded, such as a JSON object, left out with a `GP-FILL`
comment naming it), an explicit `params=` list whenever one of them is an `int`,
a `float`, a `bool`, or a list (see [CLI parameter
types](#cli-parameter-types)), the observed custom headers, the endpoint it
calls declared as `endpoint=` on its decorator (method and path only), and a
request for a path, which `ctx.request_json` or `ctx.request_text` joins to
`base_url`, or, for an endpoint recorded on a host other than `base_url`'s, for
the absolute URL on that host; a docstring recording the method, the path, how
many times it was seen, which run it came from, and the
response shape; and, for an HTML page whose script holds its data, the commented
`inline_state` reader described under [Understand](#understand). Each path value
is percent-encoded before it goes into the URL
(`_quote_path(order_id, safe="")`, `urllib.parse.quote` imported under a private
name so a site parameter called `quote` cannot shadow it), so a `/`, `?`, or `#`
in it stays in its segment. A command's name is a Python identifier (`import`
becomes `import_`, a leading digit gains `n_`) and never one of `SitePlugin`'s
own attributes (`setup` becomes `setup_2`) or a root command graftpunk adds
itself (`login` becomes `login_2`). A generated test reads the fixture
`gp observe fixtures` writes without a suffix: the endpoint's one fixture
recording, decided over the recordings the digest kept (in scope, not static,
and with text to write), media types compared normalised (parameters stripped,
case-insensitive). Its type is the most-recorded one among the types with a
recording that carries a body, a count tie going to a JSON type and then to the
type whose winning recording came first; only when no type has a body at all
does the same rule run over every recorded type instead. Within that type, the
fixture is the first recording with a body, or its first recording when the
type is empty-only. The stub's request method and return type, the test's
assertion, the fixture name `gp plugin new` lists, and the docstring's response
shape (shown only when the fixture recording is JSON) all read that one
recording. For an endpoint whose fixture recording has no body (every
recording answered with a redirect or a 204), the test asserts `result == ""`,
with a `GP-FILL` saying to assert on what the call should return, and a JSON
endpoint recorded that way reads its response as text, since there is no JSON
to parse. An endpoint `gp observe fixtures` writes no fixture for, because no
recording kept any text and none was a redirect or a 204 (a third-party HAR
that kept no text for a 200, say), gets no test: a `GP-FILL` stands in its
place, and its fixture is not in the list `gp plugin new` prints. A recording
with empty text, which graftpunk's own recorders keep for a body-less
response, is written, so its endpoint keeps its test. When the fixture's
recording is JSON and parses to a falsy value, the test asserts that value
(`assert result == {}`, `== []`, `== ""`, `== 0`, `is False`, or `is None`),
with a `GP-FILL` saying to assert on the shape you expect; a text response is
never read as JSON, so a `text/plain` `0` keeps `assert result`.

A site whose pages are on `myshop.example` and whose JSON is on
`api.myshop.example` gets `base_url = "https://myshop.example"` and, for each
JSON endpoint, a request for `f"https://api.myshop.example/api/orders/{order_id}"`
in place of the path. Its generated test is unchanged, since `FixtureSession`
finds a fixture by method and path. `gp plugin new` prints one line for each
such command:

```text
api-orders-by-order-id calls api.myshop.example, not myshop.example; its request is an absolute URL
```

Everything the digest could not decide carries a `GP-FILL` marker: the failure
text (nobody recorded a failed login), the success selector (commented-out
suggestions when the run holds a logged-in page; see [Getting the signals
right](#getting-the-signals-right)), the help text for
each command, and the value of any custom header. The command names themselves
carry no marker, because the generator derives them from the endpoint path and
they are usually wrong for a human to type: see [Check the CLI surface you
shipped](#check-the-cli-surface-you-shipped). A token candidate that could not
be paired with a source is left as a commented `GP-FILL` line rather than a
guess. Search for `GP-FILL` and you have your to-do list.

The `endpoint=` keyword is a declaration, not a check: nothing compares it with
the request below it, and it is never used when the command runs. Tooling that
reads the plugin's source takes the endpoint from it, so when you change the
request, change the declaration with it.

The command also prints the fixtures the generated tests will look for:

```text
Next: the endpoint tests fail until these fixtures exist:
  tests/fixtures/myshop/get_api_orders.json
  tests/fixtures/myshop/get_api_orders_{order_id}.json
  tests/fixtures/myshop/get_dashboard.html
Derive each one from a capture of the same name: gp observe fixtures --help
```

Until those files exist, the generated suite fails. That is deliberate: a
generated test that passed against nothing would be worse than one that fails.

Every line the generator emits is either a fact about the site (a URL, a
selector, a parameter name, a header name) or a call into graftpunk's public
API. None of graftpunk's own logic is copied into your project, so there is
nothing in a generated file that has to stay in step with a graftpunk release.
Edit any of it freely; rename the commands, merge two stubs, delete the ones you
do not want.

### Choose the commands yourself

Left to itself, `gp plugin new` writes a stub for each endpoint it keeps, up to
twelve, under names derived from the path. When you already know which
endpoints you want and what to call them, name them:

```bash
gp plugin new myshop --from-run myshop --command "orders=GET /api/orders" --command "order=GET /api/orders/{order_id}"
```

`--command` takes `"NAME=METHOD template"`, with the method and the template
written exactly as `gp observe digest` prints them, and it needs `--from-run`.
It is repeatable. With it, the scaffold holds only the endpoints you named, in
the order you gave them, under your names, and the twelve-stub cap does not
apply. A name may use hyphens: `order-detail` becomes the method
`order_detail` and registers as `gp myshop order-detail`. The command prints
what it always prints, with only your endpoints in the fixture list:

```text
New Project:
  .gitignore
  README.md
  pyproject.toml
  src/graftpunk_myshop/__init__.py
  src/graftpunk_myshop/plugin.py
  tests/conftest.py
  tests/fixtures/myshop/.gitkeep
  tests/test_plugin.py
Next: the endpoint tests fail until these fixtures exist:
  tests/fixtures/myshop/get_api_orders.json
  tests/fixtures/myshop/get_api_orders_{order_id}.json
Derive each one from a capture of the same name: gp observe fixtures --help
```

Every value is checked before anything is written. The first one that fails is
refused with exit status 1, and nothing is written. A template has to be one
the digest holds, spelled the same way, so a typo or a glob such as
`GET /api/ord*` (which `gp observe fixtures --match` would accept) is refused:

```text
GET /api/order is not an endpoint in this run's digest; gp observe digest lists the ones it holds.
```

A name has to start with a letter, hold only letters, digits, hyphens, and
underscores, and be at most 40 characters long. It cannot be a Python keyword
or soft keyword (`match`, `case`, `type`, and `_`), a name every generated
module binds at its top level (`command`, `SitePlugin`, and the like), a name
given twice, or a name `SitePlugin` or graftpunk already uses:

```text
Command name 'login' is reserved: every public SitePlugin attribute, and the commands graftpunk registers for every plugin (login), cannot be a command name.
```

An endpoint the digest marks as part of the login flow is refused as well,
because `login_config` drives it. A value that does not split into a name, an
`=`, a method in capitals, and a template is refused with the form spelled out:

```text
--command: 'get /api/orders' is not a "METHOD template" pair. Write the method in capitals, a space, then the template, as in "GET /orders/{order_id}".
```

### GraphQL operations

A GraphQL site sends most of its requests to one path, so the digest does not
make that path one row. A request whose JSON body holds a `query` that parses as
a GraphQL document, or an `operationName` beside `extensions.persistedQuery`, is
filed under its operation, and each operation is a row of its own with its own
count, variables, and response shape. A document that is only the `{ ... }`
shorthand, sent with no `operationName`, counts only on a path holding `graphql`
or beside a `variables` or `extensions` object, so a search API's
`{"query": "{name:jane}"}` keeps its plain row:

```text
### POST /graphql (OrdersByCustomer)

- GraphQL operation: query
- host: `myshop.example.com`, count: 3, statuses: [200]
- content type: `application/json`
- variables: customerId: str, first: int, status: str
- shape: object{data}
```

The operation is the request's `operationName`, else the name in the document,
else `(anonymous)`. Each element of a batch (a JSON array of operations) counts
for its operation, but a batch is never an operation's fixture, since its one
response answers them all. A JSON POST to the same path that is not GraphQL
keeps a plain `POST /graphql` row. `--endpoints-json` carries `operation` on these
rows, and their `body_params` are the variables; a projection holding any of them
is schema 2.

Take the whole row as the key:

```bash
gp plugin new myshop --from-run myshop --command "orders=POST /graphql (OrdersByCustomer)" --command "add-to-cart=POST /graphql (AddToCart)"
```

Each GraphQL command calls one helper on the plugin class, `_graphql`, with its
operation, its variables, and its document file's name. The helper sends
`operationName`, the document it reads from
`src/graftpunk_myshop/graphql/<path>_<Operation>.graphql`
(`graphql_OrdersByCustomer.graphql` here; the command's name stands in for an
anonymous operation), the variables you gave, the `extensions` the recording
sent unchanged on every operation, less any part that is not form state, and the
custom header names the GraphQL requests carried, whose values you fill in.

Only form state, the same for every account, is written into the plugin as a
value: a bool or null under any name; an integer under 1000 under a paging or
size name (`first`, `last`, `limit`, `offset`, `page`, `pageSize`, `perPage`,
`size`, `count`, `take`, `skip`); or a capitalised enum value such as `OPEN`
under a setting name (`status`, `state`, `sort`, `sortBy`, `order`, `orderBy`,
`direction`, `type`, `kind`, `mode`, `filter`, `format`, `locale`, `currency`,
`category`) that no login, cookie, or token header carried. Names compare in any
case and with any separator. A float, an id of any length, a name, an email
address, and any other value stay out of the source. That rule decides three
things:

- A variable is an option, and its recorded value is the option's default only
  when it passes. Otherwise the option defaults to None, and a `GP-FILL` names
  the variable and its type and says a value was recorded.
- A value written inline in the document (a number, a string, or an enum value
  such as `owner: JSMITH`) is read under its argument's name
  (`first` in `orders(first: 10)`), an input object field's name, or, for a
  variable's default, the variable's name. One that fails is taken out of the
  `.graphql` file, which stays valid GraphQL: an argument's value becomes a new
  variable (`customer(id: 40213)` becomes `customer(id: $id)`, with `$id: ID!`
  added to the operation, a type guessed for you to check) and an option of the
  command, and a variable's default is removed. A `GP-FILL` comment at the top of
  the file lists each, without its value.
- An extension's keys and values go through it one by one, and one that fails is
  left out and named in a `GP-FILL` in the helper.

A persisted query recorded with no document is sent by its hash. One recorded
with neither a document nor a hash gets a stub that raises until you add one,
and no generated test.

To find where such a value comes from, read the digest's Shared values section
(and `--json`'s `shared_values`): each pair of a response field and a later
operation's variable that carried the same value in the recording, by name only,
such as ``LoginMutation `data.login.customer.customerId` -> OrdersByCustomer
`variables.customerId` ``. The values themselves are never printed.

`gp observe fixtures` names a fixture by its operation, so
`--match "POST /graphql (OrdersByCustomer)"` writes
`post_graphql(OrdersByCustomer).json`, and `--match "POST /graphql (*)"` writes
one per operation. `FixtureSession` answers a GraphQL request from that file
only. When it is missing it raises `FixtureNotFoundError` rather than answer
404, so a command that sends an operation nobody recorded fails its test. It
records every request it is sent in `session.requests` (method, path,
operation, variables, and body), a request that raised or was answered 404
included, and `session.answer("POST /graphql
(OrdersByCustomer)", status=400, body=...)` answers one row without a file,
for an error path.

### Add a command to an existing plugin

Once the project exists, a later recording can supply more commands. Say a
second recording of `myshop` opened the invoices page:

```bash
gp plugin add-command myshop --from-run myshop --command "invoices=GET /api/invoices"
```

The first argument is the plugin's entry-point name: the key of its line under
`[project.entry-points."graftpunk.plugins"]`, which `gp plugin info --json`
reports as `entry_point`. In a suite it picks the plugin that gets the
command. `--from-run SESSION` and `--command` are required, and the
`--command` value follows the rules above. Repeat `--command` to add several in
that order; when one is refused, none is added. `--run RUN_ID` picks a
run other than the newest, and `--dir PATH` is the project directory (the
working directory by default).

It writes the stub `gp plugin new` would have written for that endpoint, after
the plugin class's last command, adds any import the stub needs, and prints
the fixture its test should read:

```text
Added invoices to src/graftpunk_myshop/plugin.py
Next: write its test against tests/fixtures/myshop/get_api_invoices.json
```

It writes no test. Add one to the plugin's test module in the shape of the
generated ones (see [Test against fixtures, not against the
site](#test-against-fixtures-not-against-the-site)), and derive the fixture
with `gp observe fixtures` as for the others. When `gp observe fixtures` writes
no fixture for the endpoint, by the rule in [What gets
filled in](#what-gets-filled-in), the `Next:` line says so instead:

```text
Added export to src/graftpunk_myshop/plugin.py
Next: gp observe fixtures writes no fixture for this endpoint; write its test against a fixture of your own.
```

The stub requests the host its endpoint was recorded on, by the rule
`gp plugin new` follows: a path on the host of the plugin's `base_url`, and an
absolute URL on any other host, under the scheme the endpoint was recorded with
(an API recorded over `http` beside `https` pages is called over `http`), with a line after `Added` naming the command and
the host it calls, and the plugin's base host when the plugin has a readable
`base_url`. A plugin has no readable `base_url` when `gp plugin info --json`
cannot report one as a URL that `gp plugin new --url` would accept: none, one
built from an expression rather than a string, or a string that is not an
`http://` or `https://` URL with a valid host and port (no scheme, no host, a bad
port, or whitespace in it). Every stub added to such a plugin requests an
absolute `https://` URL, and the line says the plugin sets no `base_url` gp can
read as a URL.

The stub needs the graftpunk you run the command with. When the project's
`[project] dependencies` holds a plain `graftpunk>=` lower bound below that
release's `major.minor.0`, the same write raises it, and a last line says so
and tells you to reinstall the project:

```text
Added invoices to src/graftpunk_myshop/plugin.py
Next: write its test against tests/fixtures/myshop/get_api_invoices.json
pyproject.toml: graftpunk>=1.17.0 (was >=1.15.0); reinstall the project
```

That project's requirement was `graftpunk[browser]>=1.15.0`, and it is now
`graftpunk[browser]>=1.17.0`: extras and an environment marker are kept. A
`graftpunk-lite>=` bound is raised the same way and keeps its name. What
happens to any other form of requirement is in [The gate](#the-gate).

The refusals are those of `--command` above, plus a few of its own, each
writing nothing: a name the plugin already uses, as a command, a class
attribute, or a module-level name; an entry-point name the project does not
have; and a directory that is not a plugin project.

```text
src/graftpunk_myshop/plugin.py already has a command named 'orders'.
No plugin has the entry-point name 'shop' in .; its entry points are: myshop.
. is not a graftpunk plugin project (empty).
```

### Read a project with gp plugin info

`gp plugin info --json` describes the project in the working directory, or in
`--dir PATH`, as JSON. JSON is its only form; without `--json` it says so and
exits 1. For the project above, after both commands were added:

```bash
gp plugin info --json
```

```json
{
  "directory": "plugin",
  "plugins": [
    {
      "aliases": [],
      "base_url": "https://myshop.example",
      "commands": [
        {
          "endpoint": "GET /api/orders",
          "name": "orders"
        },
        {
          "endpoint": "GET /api/orders/{order_id}",
          "name": "order"
        },
        {
          "endpoint": "GET /api/invoices",
          "name": "invoices"
        },
        {
          "endpoint": "GET /api/export",
          "name": "export"
        }
      ],
      "entry_point": "myshop",
      "module": "src/graftpunk_myshop/plugin.py",
      "site_name": "myshop"
    }
  ],
  "schema": 1
}
```

`schema` is the version of the `info` payload, now 1. Within one version,
fields are added and never renamed or removed. `directory` classifies the
directory itself, and no parent of it: `plugin` when its `pyproject.toml`
declares the `graftpunk.plugins` entry-point group, `foreign` when it has a
`pyproject.toml` without that group, and `empty` when it has no
`pyproject.toml` at all. `plugins` is an empty list for the last two.

Each plugin carries its `entry_point` (the name `gp plugin add-command` takes),
its `module` (the path of the module, relative to the project), its
`site_name` and `base_url` (the string the class assigns, or `null` when it
assigns anything other than a string literal), its `aliases` (the list the
class assigns, empty when it assigns none, or `null` when it assigns anything
other than a literal tuple or list of strings), and its `commands`. A command's
`name` is the one the CLI registers, and its `endpoint` is its `endpoint=`
declaration, or `null` for a command that declares none (a hand-written one,
or a command group). Everything is read from the source: nothing is imported
or installed, so the answer is the project as it is on disk, installed or not.
A plugin module that does not hold exactly one plugin class is refused, rather
than left out of the list.

## Implement

### Making requests

Command handlers call two `CommandContext` methods rather than touching
`ctx.session` directly:

```text
ctx.request_json(method, url, *, role="xhr", **kwargs)          -> parsed JSON
ctx.request_text(method, url, *, role="navigation", **kwargs)   -> the body as text
```

Both take a URL relative to `base_url` or an absolute one, and pass everything
else through to `requests`. The `role` decides which set of browser headers the
request carries: `"xhr"` for a site's own JSON endpoints, `"navigation"` for a
page a browser would load, `"form"` for a form submission. Those three are the
built-ins, and a role name can be any string a plugin has registered with
`graftpunk.register_role(name, headers)`.

Each role captured at login is taken from a request to the site's own origin
(`base_url`'s scheme, host, and port) where the login made one, and graftpunk
records the origin it came from; only that origin gets the captured headers. A
request to any other origin, such as an `api.` subdomain, another port, or
another site, gets the role the plugin declared in `header_roles`, or else the
registered role (a role that was only captured sends no role headers there), as
Chrome on the site's page
would send it there: `Sec-Fetch-Site: same-site` when both share a scheme and a
registrable domain and `cross-site` otherwise,
`Origin: <base_url's origin>` on a CORS-mode request (the `xhr` role) and on
every method but GET and HEAD, and no `X-Requested-With` unless the plugin
declared it. The same rule applies to every redirect hop, so a request
redirected to another origin loses the captured headers on the way. Headers the
caller passes still win. The registrable domain comes from a short built-in list
of two-label suffixes (`co.uk`, `com.au`, and the like), not the full Public
Suffix List, so two hosts under a private suffix such as `github.io` count as
one site.

A plugin's `header_roles` (a dict of role name to headers on the plugin class)
reach every command and the Python client, and `gp http`.

In a command and in the client, a request to the plugin's own origin is what it
was before 1.42.9: the captured roles and the built-in ones as before, and the
role auto-detected for a plain request only when the login captured roles. A
declared role changes that in one case: a name that is neither captured nor
built-in (nor registered with `graftpunk.register_role`), such as `api`, is used
when a request names it, `ctx.session.request_with_role("api", ...)`, where
naming it sent no role headers. On any other origin a declared role of the
requested or detected name is used, whether or not the login captured one of
that name, ahead of the registered role; the captured headers never go there. A
declared role whose name is a built-in one (`xhr`, `navigation`, `form`, or one
registered with `graftpunk.register_role`) is layered there: the declared
headers are merged over the built-in role's (less its `X-Requested-With`), the
declared value winning for a header of the same name in any case. The
cross-origin rule then runs once on the result, for a declared custom name
too: `Sec-Fetch-Site` is always the computed `same-site` or `cross-site`,
whatever the declaration says, since a declaration cannot know the target, and
an `Origin` goes where Chrome sends one by the merged `Sec-Fetch-Mode` and the
method (a declared `Origin` wins). A declared `xhr` that holds only
`X-Api-Version` therefore still goes out with `Sec-Fetch-Mode: cors` and an
`Origin`, and one copied from the site's own pages with
`Sec-Fetch-Site: same-origin` goes out `same-site`.

In `gp http` a declared role replaces a captured role of the same name, as
before, so `--role` picks the plugin's version; on another origin it is layered
over a built-in role of its name the same way.

A CSRF token from the plugin's `token_config` goes only to the site it was
obtained for: `base_url`'s origin, an `api.` subdomain, or another port get it,
another registrable domain does not, on a first request or a redirect hop.
graftpunk logs `csrf_token_withheld_cross_site` at warning level, once per token
and target site, naming the token and the host. To send a token to another site
on purpose, pass it in `headers=`.

Both normalise a `params` or `data` mapping before sending it:

- `True` and `False` go out as `true` and `false`. Python's own `str(True)`
  produces `True`, which a site that recorded `archived=false` does not
  recognise.
- A key whose value is `None` is dropped from the request entirely. This is what
  makes a generated stub's `archived: bool | None = None` mean "leave this
  parameter out unless the caller asked for it", rather than sending an empty
  value the site never saw.

### What they raise, and what the user sees

- `SessionRejectedError` on a 401 or 403 from either method, and, from
  `request_json` only, on a 2xx whose body is a login page (a stale session's
  tell). Its message names the status, the method and path, and the command to
  run: `Run: gp myshop login`.
- `UnexpectedResponseError` on a 2xx that is neither JSON nor a login page, or
  that declares JSON and does not parse as JSON (a truncated response).
- `RateLimitedError` on a 429. Its message says the site is rate limiting
  requests and, when the response carries a `Retry-After` header (seconds or an
  HTTP date), how long to wait; `retry_after` holds that wait in seconds, or
  `None` when there is no usable header. A wait over one day is treated as no
  usable header. Neither method retries on its own.
- `SiteServerError` on a 500, 502, 503 or 504. Its message says the site is
  having trouble and to try again later.
- `HTTPStatusError` on any other 4xx or 5xx, with the message
  `GET /api/orders/42 returned 404`.

These three are graftpunk 1.42.5 and later; 1.42.4 and earlier raise a plain
`CommandError` for every one of those statuses. `RateLimitedError` and
`SiteServerError` are `HTTPStatusError` subclasses, and all three carry
`status`, `method` and `path`, so a command can treat one status differently
without reading the message:

```python
from graftpunk.exceptions import CommandError, HTTPStatusError


@command(help="One invoice by id")
def invoice(self, ctx: CommandContext, invoice_id: str) -> dict:
    try:
        return ctx.request_json("GET", f"/api/invoices/{invoice_id}")
    except HTTPStatusError as exc:
        if exc.status == 404:
            raise CommandError(f"No invoice {invoice_id}") from exc
        raise
```

`SessionRejectedError`, `UnexpectedResponseError` and `HTTPStatusError` are
`CommandError` subclasses, and the CLI prints a `CommandError`'s message as one error line and
exits 1, with no traceback. A `PluginError` prints
as `Plugin error: <message>` and exits 1. A `requests.HTTPError` carrying a
response (a handler's own `response.raise_for_status()`, or a YAML command's
`raise_for_status`) prints the same line `request_json` would raise for that
status, also with no traceback, from graftpunk 1.42.5; a token 403 retry runs
before it. Anything else is a crash: the CLI logs a full traceback and prints
`Command failed: <message>`.

So raise `CommandError` for a failure the user can act on, and `PluginError` for
a broken plugin or configuration. Never raise a bare `ValueError` from a
handler; it reaches the user as a crash report for what is usually a bad
argument.

```python
from graftpunk.exceptions import CommandError
from graftpunk.plugins import CommandContext, command


@command(help="One order by id")
def order(self, ctx: CommandContext, order_id: str) -> dict:
    if not order_id.isdigit():
        raise CommandError(f"Order id must be numeric, got {order_id!r}")
    return ctx.request_json("GET", f"/api/orders/{order_id}")
```

### CLI parameter types

A handler's parameters become CLI options automatically, typed by their
annotations: `int`, `float`, `bool`, and `str`, bare, as `X | None` or
`Optional[X]`, or as `Annotated[X, ...]`, in any nesting and quoted or not,
carry through, with or without `from __future__ import annotations` (which the
module `gp plugin new` writes starts with). Any other annotation gives a `str`
option, and so does a default the type cannot take without changing it
(`limit: int | None = "all"`, or `1.5` on an `int`), so the command keeps
running without the option; a default it converts, such as `page: int = "1"`,
keeps the type. A bare `int`, `float`, or `str` written without the future
import keeps its type whatever the default, as it always has, and a bare `bool`
written without the future import, with a default that is not a `bool`, is still
refused when the command is registered; under the future import it gives a `str`
option. A name the module imports only under `TYPE_CHECKING` gives a `str`
option under the future import or on Python 3.14 and later, and so does a name
local to an enclosing function under the future import, and an annotation whose
`Annotated` metadata names either; a name defined in the plugin class's body
resolves. A `bool` parameter becomes a flag: `dry: bool = False` gives `--dry`,
and any other default (`None` from `bool | None`, `True`, or none at all) gives
the pair `--dry/--no-dry`, so every value the handler accepts can be passed.
When another option of the command is already `--no-dry`, the negative is
`--dry-false`; when that is taken too, the parameter stays a `str` option, whose
text is truthy whenever it is not empty, and graftpunk logs a warning naming the
handler. An explicit `params=` list replaces introspection entirely; use it for
a positional argument, help text, a flag spelled differently from the parameter,
or a repeatable option. `gp plugin new` writes that explicit list itself for
every stub with an `int`, `float`, or `bool` parameter. It writes a `bool`
parameter as a flag with a negative:
`click_kwargs={"is_flag": True, "flag": "--archived/--no-archived"}`, where the
`flag` key replaces the option's declared name. `--archived` passes `True`,
`--no-archived` passes `False`, and with neither the handler receives `None`.
`ctx.request_json` sends those as `archived=true`, `archived=false`, and no
`archived` at all. The digest types a parameter as `bool` only when the site
sent that lowercase spelling, so the request matches the recording. Only
`ctx.request_json` and `ctx.request_text` convert it: a call on `ctx.session`,
from a request helper of your own too, sends `archived=True` in `params` or
`data` and nothing warns you, so convert the value there. In a JSON
body the stub sends a JSON boolean, and leaves the field out when neither flag
is given. When `--no-archived` is already another option of the same command
(the site also takes a `no_archived`), the negative is `--archived-false`
instead, so each option keeps its own value. When that is taken too, the flag is
`--archived` alone, which sends `true` or nothing, and a `GP-FILL` comment in
the stub says why `false` cannot be sent.

A `list[...]` parameter is a repeatable option, `click_kwargs={"multiple": True}`
(`--id 1 --id 2`), typed by its element when that is `int` or `float`; the
handler receives a list, or `None` when the option is not given. With an
explicit `params=` list, a default in the handler's signature (`ids=()`) is
never used, because every declared option is passed: pass `default=[]` to
`PluginParamSpec.option` to get an empty list. `requests`
sends a list in `params` or `data` as repeated keys (`id=1&id=2`), the way the
site sent it, and a JSON body gets a JSON array. A JSON body field no option can
send as recorded (an `object`, a `mixed` value, or an array of objects,
booleans, arrays, mixed elements, or only empty arrays) is not declared: the stub
says so in a `GP-FILL` comment, so you add it to the body by hand if the command
needs it, rather than getting an option that sends the wrong type. A body field
recorded with a different type from a query parameter of the same name gets its
own option, `--body-<name>` (with a numeric suffix when the site also has a
parameter of that name), so each is sent as recorded.

A site parameter named `format`, `output`, `session`, `view`, or `help` would
collide with an option every command already has, so its option gets a suffix
(`--format-2`); the request still sends it under the site's own name.

```python
from graftpunk.plugins import CommandContext, PluginParamSpec, command


@command(
    help="List orders",
    params=[
        PluginParamSpec.option("page", type=int, default=1, help="Page number"),
        PluginParamSpec.option("archived", type=bool, default=False, help="Include archived"),
    ],
)
def orders(self, ctx: CommandContext, page: int = 1, archived: bool = False) -> dict:
    return ctx.request_json("GET", "/api/orders", params={"page": page, "archived": archived})
```

`PluginParamSpec.option` makes a `--flag`; `PluginParamSpec.argument` makes a
positional argument. A `bool` option with `default=False` becomes a real flag.

### Secret options

An option that carries a secret, such as an API key, a one-time code or a PIN,
is marked `secret=True`:

```python
from graftpunk.plugins import CommandContext, PluginParamSpec, command


@command(
    help="Look up an item",
    params=[
        PluginParamSpec.option(
            "api_key",
            required=True,
            secret=True,
            help="API key",
            click_kwargs={"envvar": "MYSHOP_API_KEY"},
        ),
    ],
)
def lookup(self, ctx: CommandContext, api_key: str) -> dict:
    return ctx.request_json("GET", "/api/lookup", headers={"X-Api-Key": api_key})
```

In a YAML plugin the param takes `secret: true`, and can read its value from
the environment in either of two ways:

```yaml
params:
  - name: api_key
    secret: true
    envvar: MYSHOP_API_KEY        # the process environment, as in Python
    help: "API key"
```

```yaml
params:
  - name: api_key
    secret: true
    default: "${MYSHOP_API_KEY}"  # resolved when the command runs
    help: "API key"
```

A `${NAME}` default is resolved when the command runs, not when the plugin
loads, the way a header's `${NAME}` is: from the process environment, then the
[workstation env file](#the-workstation-env-file) (`~/.config/graftpunk/env`),
whose entry can be a `$(...)` command that reads a password manager. `NAME` must
be upper-case letters, digits and `_`, starting with a letter or `_`; a
lower-case `${name}` is not a placeholder and is passed as written. An empty
value counts as unset. `${NAME:fallback}` gives `fallback` when `NAME` is unset,
and `${NAME:}` gives an empty value. A `${NAME}` with no fallback that is unset
stops the command with an error naming the variable; it never becomes an empty
value or the placeholder text. A literal `${NAME}` default cannot be written. Neither `gp --help` nor shell completion resolves
it, so pressing Tab never runs a `$(...)` command. A `${NAME}` default makes
`required` unnecessary, and a required param with a default is refused. A
positional argument's default is never expanded.

The marker does four things, wherever the value came from (the command line,
the environment, the prompt or a default):

- A `gp --observe=full` run of the command is scrubbed of the value the way
  it is scrubbed of the plugin's login credentials: raw, URL-encoded,
  JSON-escaped, base64-encoded and in the form `requests` gives a value put
  into a URL path, in every part of the HAR and in the request bodies written
  to `bodies/`. Response bodies in `bodies/` are not scrubbed. A command whose
  responses should not be stored at all can refuse to run while
  `ctx.observe.recording` is `True` (see
  [HOW_IT_WORKS.md](HOW_IT_WORKS.md#observabilitycontext)).
- `--help` never shows the option's default.
- graftpunk's error messages leave the value out, and so does every line
  logged through `graftpunk.logging.get_logger` while the command runs, from
  any thread, tracebacks included. Every value of the line is scrubbed, so a
  plugin can log `LOG.warning("lookup_failed", error=exc)` with an exception
  whose message holds the key: the line carries the message, scrubbed. The
  scrub never makes a log call raise: a container that holds itself, or one
  nested very deep, is logged as its scrubbed text, and a value with no text at
  all as `<unprintable TYPE>`. A line the level filter drops costs nothing
  extra. A plugin that prints, or logs some other way, gets no scrub.
- A required secret option that is missing is prompted for with hidden input,
  on stderr, when stdin is a terminal, so `gp myshop lookup > out.json` still
  writes only the result. Without a terminal (a pipe, a script, CI) it is a
  missing-option error, so supply the value from the environment there. In a
  YAML plugin, a `${MYSHOP_API_KEY}` default reads the process environment and
  then the workstation env file, `$(...)` entries included. An `envvar`, in
  Python or YAML, reads the process environment only, which gp fills at
  startup with the env file's static entries but not its `$(...)` entries.

A value shorter than three characters is not scrubbed anywhere, and a
three-character one is replaced wherever it occurs in a log line, inside words
and numbers too. A secret option must be a `str` option: Click quotes a value it cannot convert in its
error message, so a `type=int` PIN would print the PIN. It cannot be a flag,
`multiple`, `show_default` or a positional argument; graftpunk refuses each
when the plugin is loaded. Parameters introspected from the handler's
signature are never secret: declare `params=` to mark one.

`gp --network-debug` prints raw HTTP traffic, a secret included, so do not
share its output. Passing a secret on the command line leaves it in the
shell's history and in the process list while the command runs; prefer the
environment or the prompt.

### One filter, several spellings

Sites rename the same concept from endpoint to endpoint: the order list takes
`archived`, the export takes `include_archived`, the search takes `arch`. Do not
push that onto the user. Keep one name in your command signature and map it at
the call:

```python
_ARCHIVED_PARAM = {
    "/api/orders": "archived",
    "/api/orders/export": "include_archived",
    "/api/search": "arch",
}


def _archived_params(path: str, archived: bool) -> dict[str, object]:
    return {_ARCHIVED_PARAM[path]: archived}
```

A map like this is site knowledge, so it belongs in the plugin and it belongs in
a comment saying which recording it came from.

### When the JSON endpoint is bot-protected

Some sites serve their JSON endpoints behind protection that a replayed session
cannot get past, while the server-rendered page that shows the same data comes
back fine. Fetch the page and parse it:

```python
from graftpunk.plugins import CommandContext, command


@command(help="Orders, from the rendered page")
def orders(self, ctx: CommandContext) -> dict:
    html = ctx.request_text("GET", "/orders")
    return {"orders": parse_orders(html)}
```

`request_text` decides rejection by status alone, so a real HTML 2xx body is
never mistaken for an expired session. Parsing is then your problem; see the
rule about empty lists in [Harden](#harden), which exists mostly for parsers
like this one.

### Producing files

When a command's job is to produce a file the user will feed to something else,
match the layout the site's own export produces: the same columns, in the same
order, with the same headers. Somebody downstream has a spreadsheet or a script
built on that layout, and a plugin that invents a tidier one is a plugin that
has to be un-invented later. The digest's record of the export endpoint tells
you what the real export looked like.

### Choosing an output format

A command can suggest how its result is shown with
`CommandResult(data=..., format_hint="table")`. Set the hint unconditionally;
gp decides where it applies, in this order:

1. An explicit `-f`/`--format` always wins.
2. A hint naming a formatter the plugin registered, in
   `SitePlugin.format_overrides` or `CommandResult.format_overrides` (under
   any name, a built-in one included), or a formatter a package installed
   through the `graftpunk.formatters` entry-point group under a name that is
   not built in, runs for the terminal, a pipe and an `-o` file alike. That
   formatter owns the `-o` decision: gp does not apply rule 4 for it.
3. A hint naming one of the six built-in formatters (`json`, `table`, `raw`,
   `csv`, `xlsx` or `pdf`) that the plugin did not override applies only when
   the output is the console and the console is a terminal. A pipe, or an
   `-o` file, does not get it.
4. `-o` with a `.json`, `.csv`, `.xlsx` or `.pdf` suffix (any case) gets that
   format. An empty result written with `-o rows.csv` leaves an empty file,
   or the header row when the default view lists its columns.
5. Anything else gets the CLI default, `json`.

So for a command that returns `format_hint="table"`, `gp myshop orders`
typed in a terminal shows a table, while `gp myshop orders | jq` and
`gp myshop orders -o orders.json` get JSON, and `gp myshop orders -o
orders.csv` gets CSV. There is no need to call `sys.stdout.isatty()` in the
command, and a plugin should not: it raises on a closed stream and fails when
`sys.stdout` is `None` under an embedded interpreter.

CSV and xlsx output treat every string as data, never as a formula. The `csv`
formatter and `json_to_csv` put a leading `'` on a cell that is not a number
and starts with `=`, `+`, `-`, `@`, a tab, a carriage return, a line feed, or a
full-width `＝`, `＋`, `－` or `＠`, header cells included, so a spreadsheet
shows `=HYPERLINK(...)` from a site as text. A number keeps its form: `-5` from
an `int` is written `-5`, while the string `"-5"` is written `'-5`. Return
amounts as numbers if a spreadsheet should add them up. The `xlsx` formatter
writes every non-empty string as a text cell, never a formula or a hyperlink,
and every number as a number; an empty or missing value is a blank cell. A
plugin that renders site text through these formatters does not need to
neutralise cells itself; one that writes its own CSV or xlsx file does.

`format_hint` is typed `str | None`, so a name the plugin registered type-checks. A
plugin that wants its own rule for files and pipes registers a formatter and
names it in the hint. The formatter is handed the console and `output_path`
(empty when the output is the console). Because rule 2 takes the `-o`
decision away from gp, the formatter must handle every suffix it should
honour itself; the example below does so by handing a file to the built-in
formatter its suffix names.

```python
import json
from pathlib import Path

from graftpunk.console import stream_is_tty, write_raw
from graftpunk.plugins import CommandResult, SitePlugin, command
from graftpunk.plugins.formatters import BUILTIN_FORMATTERS

SUFFIX_FORMATS = {".json": "json", ".csv": "csv", ".xlsx": "xlsx", ".pdf": "pdf"}


class DefaultFormatter:
    name = "default"
    binary = False

    def format(self, data, console, output_config=None, output_path=""):
        if output_path:
            # Path(".csv").suffix is empty, so split the name to read a bare ".csv" too.
            _, dot, ext = Path(output_path).name.lower().rpartition(".")
            fmt = SUFFIX_FORMATS.get(f".{ext}" if dot else "", "json")
            BUILTIN_FORMATTERS[fmt].format(data, console, output_config, output_path)
        elif stream_is_tty(console):
            BUILTIN_FORMATTERS["table"].format(data, console, output_config)
        else:
            write_raw(json.dumps(data, default=str) + "\n", console)


class MyShopPlugin(SitePlugin):
    site_name = "myshop"
    base_url = "https://myshop.example"
    format_overrides = {"default": DefaultFormatter()}

    @command(help="List recent invoices")
    def invoices(self, ctx):
        return CommandResult(data=..., format_hint="default")
```

- `stream_is_tty(console)`, from `graftpunk.console`, answers whether the
  console's stream is an interactive terminal. A closed stream, a `None`
  `sys.stdout` or a stream with no `isatty` answers `False` instead of
  raising.
- `write_rendered_to_file(output_path, render_fn)`, from `graftpunk.plugins`
  (also `graftpunk.plugins.formatters`), calls `render_fn` with a colour-less,
  200-column Rich console and writes what it printed to `output_path` as
  UTF-8, creating parent directories. Use it to put a rendered table in a
  file; use `write_raw` for data (JSON, CSV) so Rich never wraps or
  reinterprets it.

The private names `graftpunk.console._stream_is_tty`,
`graftpunk.plugins.formatters._stream_is_tty` and
`graftpunk.plugins.formatters._write_to_file` remain as aliases of these, so
existing imports keep working; new code should use the public names. Patching
a private alias in a test no longer changes what gp does; give the console a
stream whose `isatty()` answers instead.

### Keep a lab notebook

`gp plugin new` puts a line at the top of the module for the date:

```python
"""myshop plugin.

Verified against a real account on: (none yet)
"""
```

Keep it current, and write underneath it what you actually confirmed against a
live account and what turned out to be wrong:

```python
"""myshop plugin.

Verified against a real account on: 2026-09-15.

- /api/orders paginates with page and per_page; per_page above 100 is clamped
  to 100 with no error.
- archived=true returns archived orders ONLY, not archived plus current, which
  is the opposite of what the digest's parameter name suggested.
- /api/orders/export ignores the date filters entirely and always returns the
  last 90 days.
"""
```

Six months later this is the difference between a five minute fix and another
recording session. Use absolute dates.

## Login

A declarative login is a `LoginConfig` holding one or more `LoginStep` entries,
executed in order by the login engine. `gp myshop login` is generated from it.

```python
from graftpunk.plugins import LoginConfig, LoginStep

login_config = LoginConfig(
    steps=[
        LoginStep(
            fields={"username": "#email", "password": "#password"},
            submit="#sign-in",
        ),
    ],
    url="/login",
    failure="Your email or password was incorrect.",
    success="#account-menu",
    success_url="*/dashboard*",
    timeout=30.0,
    settle=1.0,
    headless=False,
)
```

`LoginStep` fields:

- `fields` maps a credential name to the CSS selector of its input. The
  credential names are what [Secrets and configuration](#secrets-and-configuration)
  turns into environment variable names.
- `submit` is the CSS selector of the button to click after filling the fields.
- `wait_for` is a CSS selector to wait for before the step runs. Use it on a
  second step whose page appears only after the first step submits, and on any
  step whose element works only once the page's script has loaded (see
  [When a step acts](#when-a-step-acts)). A step with `wait_for` skips the
  engine's own readiness wait. nodriver only: a Selenium plugin that sets it
  fails at login.
- `delay` is a pause in seconds after the submit click.

A step needs at least one of `fields` or `submit`, so a click-only step (a
"Continue" button with nothing to type) is just `LoginStep(submit="#continue")`.
A login form that a click opens, such as a modal behind a header "Sign in" link,
is a click-only step for that link before the form's step. `gp plugin new`
suggests it and never writes it as a step: when a `gp observe interactive`
recording caught a click that may have opened the login (the digest's
`opener_candidate`, given only for a formless login group or a real `<form>`
inside a dialog-marked element), the form's step carries a `GP-FILL` naming that
click and a click-only `LoginStep` for it commented out above it, with a
commented `wait_for` for the form's first field on nodriver and a 2-second
`delay` in the commented step under Selenium. Uncomment those lines once you
have checked that the click opens the login; a single recording does not tell
reliably which click did. If it does not, delete them, find the control that
opens the login, and add a click-only `LoginStep` with its selector. A form read
from a snapshot also carries a `GP-FILL` saying a click may open it, with a
suggestion or without; otherwise nothing marks it, and you add the step by
hand.

`LoginConfig` fields:

- `steps`: the steps, in order. Required and non-empty.
- `url`: the login page, relative to `base_url`, or absolute when the login form
  lives on another host. Empty means use `base_url` itself.
- `failure`: text the site shows on a failed login.
- `success`: a CSS selector for an element that proves the login worked.
- `success_url`: a glob matched against the whole browser URL after the last
  step.
- `wait_for`: a CSS selector to wait for before any step runs. The first step
  then skips the engine's own readiness wait. nodriver only.
- `headless`: run the login browser with no window. Defaults to `False`.
- `timeout`: seconds to wait after the last step for a success or failure
  signal. Defaults to `30.0`. It also caps each step's readiness wait when it
  is under 5 seconds (see [When a step acts](#when-a-step-acts)). When no
  success signal is configured, the wait after the last step uses it only to
  bound a page read still in flight when the three second window ends, while
  no read has answered (nodriver).
- `settle`: seconds to wait after the success signal and after the document
  finishes loading, before cookies are captured. Defaults to `1.0`. Unused when
  no success signal is configured.
- `bot_check`: text the site shows when it checks for bots, such as in place of
  its sign-in form. See [When the site checks for bots](#when-the-site-checks-for-bots).

### When the site checks for bots

A site can show a check for bots where its sign-in form should be. The login then
fails because a field never appears, which reads like a broken selector. Copy a
sentence that the site shows only then into `bot_check`:

```python
from graftpunk.plugins import LoginConfig, LoginStep

login_config = LoginConfig(
    steps=[LoginStep(fields={"username": "#user", "password": "#pass"}, submit="#go")],
    failure="Invalid email or password.",
    success="a.sign-out",
    bot_check="One more check is required",
)
```

When the login raises, graftpunk reads the page and its same-origin frames once for
that text. Case and line breaks do not matter. If the text is there, the login's error
says that the site showed a check for bots, `login_account` raises
`LoginInterruptedError` with the reason `"bot_check"`, and the log gets the warning
`login_blocked_by_bot_check` with the plugin's name and the page's URL without its
query. Text in a frame of another origin, in a frame with `display: none`, or in a
shadow root is not found.

**Only a login that raises is looked at.** A check that the site shows after the submit
mostly ends in a login that returns `False`, which `login_account` reports as
`LoginRefusedError`. Set `success` or `success_url` as well: with neither, such a login
can pass for a good one.

graftpunk does not answer such a check and does not try again. Do not repeat the login
in a loop: log in later. A generated nodriver login waits 30 seconds for its first
field, so a person at a visible window can answer the check in that time. A generated
Selenium login does not wait for a field, and its window closes at once.

A hand-written `login()` gets the same when it uses `browser_session()` or
`browser_session_sync()`. Set `login_config` on its plugin: `gp` calls the plugin's own
`login()`, not the steps, but `LoginConfig` needs at least one, and `gp` asks for the
fields that the steps name.

**What the block raised becomes the `__cause__`** of the `PluginError` that names the
check. Code around `browser_session()` that catches a type of its own no longer catches
it when the page shows the text.

### Getting the signals right

**`failure` must be the exact text the site shows.** The engine matches it
case-insensitively as a substring of the page, and nothing else. A paraphrase
never matches, so a failed login looks like a successful one, and graftpunk
caches a session that is not logged in. Every command then fails with a
rejection until somebody works out why. Log in once with a deliberately wrong
password and copy the sentence off the screen.

**Text the recording suggests is a suggestion.** A run recorded with
`--wrong-password-first` (see [Capture](#capture)) can give `gp plugin new` up
to three texts from the page after the wrong password, each one the engine
would find there and not on the login page, holding no value either login sent
and no value of three or more characters a POST sent up to the real login (an
identifier-first login's username step, under any field name), and none on the
page the real login landed on as the recording read it (with no read of that
page, there are none). A login that answers the wrong password with a JSON
`errors[].message` (a GraphQL login does) gives that message too, after the
page's texts; check that the page shows it, since the engine matches page text.
They are written just below the
live `failure="GP-FILL: ..."` line, which stays, each commented out under one
`GP-FILL`:

```python
        # GP-FILL: the recording suggests failure text: shown after the wrong password it marked.
        #   Confirm it appears after a wrong password and not after a right one, then replace the
        #   failure line above with one suggestion (all of its lines):
        # failure="Invalid email or password.",
```

One wrong password cannot show that the text is absent after a right one, or
that the site says the same thing for every wrong password, so check both: run
`gp myshop login` with a wrong password and then with the right one after you
replace the `failure` line with a suggestion. A long text is written as
`# failure=(`, one commented line per piece, and `# ),`; uncomment all of them.
`gp observe digest --endpoints-json` prints the same list as
`login.failure_candidates`. The list is empty when the run was recorded without
the flag, when no text survived those checks, when you stopped the recording
within 1.5 seconds of pressing Enter, when the recording kept no snapshot of the
login page at the wrong password, or when a credential post's values cannot be
read, and the scaffold then writes `failure` as before.

**`success` and `success_url` must not match the login page.** A success signal
that is also true before the login proves nothing, and the post-submit poll
will report success on its first pass and cache a pre-login session. Pick a
selector for something that exists only once you are in: the account menu, a
sign-out link, a greeting. For `success_url`, pick a glob narrow enough to
exclude the login URL. `*/dashboard*` is a good signal; `*myshop.example*`
is not.

A URL signal counts only once the URL differs from the one the last submit was
clicked from, which is a second guard against the same mistake. Set both
`success` and `success_url` and both have to hold.

**A `success` element already on the page before the submit is logged.** Just
before each submit, until it has warned, the engine looks for the `success`
element once. When it is already there, the login logs
`login_success_present_before_submit` with the selector, once a login. Without
`success_url`, the login may report success before it happens, even with wrong
credentials. With `success_url` set too, the login still waits for the URL to
change, so the element alone cannot pass it early, but a found element can still
hide a failure page shown at a new URL (a rate-limit page, say). It is a warning
only, and the login goes on as it would without it. Treat it as a wrong selector
and pick one that appears only after login.

**A selector the recording suggests is a suggestion.** When a recording holds a
logged-in page (`page-source.html` at stop, or a page loaded after the
credential post), `gp plugin new` may write up to three `success` selectors
(only those also on the page `gp observe` read a few seconds after the last
credential post's response, when it has that read and the read shows no login
step) under a `GP-FILL`, each commented out:

```python
        # GP-FILL: the recording suggests a success selector: an element on the logged-in page and
        #   on no recorded login page. Check that it appears only after login on a fresh visit to
        #   the login URL, and on no code or verification page after the password, then uncomment
        #   one suggestion (all of its lines):
        # success="#account-menu",
        # success="a.signout-link",
```

Each is an element on the logged-in page and on no logged-out page the run
recorded, but the engine opens the login URL fresh, and that page can differ
from the one recorded (a login modal on the home page in the recording,
`/login` at replay). Before you uncomment one, open the login URL in a private
window, logged out, and check in the browser's developer tools that
`document.querySelector("<selector>")` is `null` there and finds the element
once you have logged in, and that no page asking for a code or a confirmation
after the password shows it. Then uncomment that one suggestion, all of its lines
(a long selector is written as `# success=(`, one commented line per piece, and
`# ),`), delete the others and the `GP-FILL` lines, and run `gp myshop login`
with a wrong password to see it fail. `gp observe digest --endpoints-json`
prints the same list as `login.success_candidates`.

No suggestion holds the password, the username, or an email address the
credential post sent. The username is the value of the field the login form or
graftpunk's identifier rules name, also inside a field whose value is itself
JSON, or every value when no top-level field qualifies. A username the digest
reads only as part of a larger value (a GraphQL query's inline arguments, JSON
two levels inside a field, a base64 body) is not seen, so read each suggestion
for your account name before uncommenting it; docs/HOW_IT_WORKS.md lists these
limits.
The list is empty, and the scaffold writes the success `GP-FILL` with no
suggestions, when the run recorded no credential post, never got past the
login's steps (an MFA page, say), or holds a credential post whose username the
digest cannot read: a body the recording does not hold as text, or one it does
not read by field names (XML, a JSON value under no name, a body nested too
deep to parse). It is also empty when no suggestion is on the page read after
the last credential post.

A recording cannot see three kinds of login step that have no one-time-code
input: an MFA step whose code a script sends; one whose form posts only field
names and a path with no step word (`pin=`, `passcode=`, or `pinCode=` to
`/session/second-factor`, where a step word is one such as `otp`, `mfa`, or
`verify`, a field named `code`, `sms_code`, `security_code`, or `one_time_code`,
or `remember_me`); and a step the run stopped on without submitting it, such as
a "stay signed in" page with only a button. Each counts as a logged-in page, so
an element it shares with the landing page can be suggested. The fresh-visit
check does not catch that, because the element is absent from the login page,
and a login that reports success on such a step fails on its first real call. If
your site asks for a code or shows a step after the password, also check that
the suggestion is absent from that page.

The opposite case costs only suggestions: a page after the landing that holds a
login form, such as a "confirm your password" page, counts as logged out, so an
element it shares with the landing page is not suggested.

**After the last step, `timeout` is the whole post-submit budget.** After the last step, the engine
checks the page every half second until the timeout: the failure text ends the
wait as a failure, the configured success signal ends it as a success. A page
reading `Too Many Requests` ends the wait as a failure on any pass that read the
page text, and the last pass before a timeout always reads it, so a login that
gives up against a rate limiter names the limiter rather than your selector,
unless that pass also found the `success` element, which is the one thing that
outranks the marker. The
budget also covers the wait for the document to finish loading, so a signal that
arrives right at the deadline is followed by no readiness wait at all. Raise
`timeout` for a login that goes through a slow identity-provider redirect chain.
Lower it to `3.0` if you want a login to give up quickly.

**A plugin with neither `success` nor `success_url` gets a three second window
rather than a poll.** There is no signal to wait for, so the engine watches for
the `failure` text for three seconds and then takes the login at its word. That
catches an error the site renders a moment after the submit, and it is much
weaker than a real success signal. Configure one. On that path `settle` is
not used at all, and `timeout` caps each step's readiness wait and, on nodriver,
how long a page read still in flight when the window ends may take to answer,
counted from the submit, when no read has answered yet. A browser that is slow
to answer is judged on the page it shows. One whose reads neither answer nor
fail holds the login until `timeout` (never less than 3.5 seconds) before it
fails as unreadable; one whose reads fail at once still ends at the three
seconds. Setting either changes nothing else after the last step until a
success signal exists.

### When a step acts

**A step waits for the page to be ready before it fills or clicks.** Many sites
render the login link in the page's HTML before the script that handles it has
loaded. A click that lands first does nothing: no sign-in form opens, and the
next step times out waiting for a field that never appears. So before each step
the engine waits until the document has loaded and the page has gone quiet for
half a second, counted from the start of that step's wait: no change to the
page and no script finishing loading, and on nodriver also no script or data
request starting, finishing or still downloading. On a static page this costs
about half a second per step. The wait never runs past 5 seconds, or past
`timeout` when that is smaller; a page that is never quiet (a ticking clock, a
request that stays open) is acted on at that point.

**When the wait is not enough, name the moment yourself (nodriver).** Some
pages attach their handlers with nothing the engine can see, and the click
still lands too early. Give the step a `wait_for` naming something only the
page's script renders: compare the page's HTML as the server sent it (in the
HAR from `gp observe`) with the live page after it loads, and pick an element
or class that is only in the second. On a click-only first step, the page-level
`LoginConfig(wait_for=...)` works the same way.

```python
from graftpunk.plugins import LoginConfig, LoginStep

login_config = LoginConfig(
    steps=[
        LoginStep(submit="a.sign-in"),
        LoginStep(fields={"username": "#user", "password": "#pass"}, submit="#go"),
    ],
    wait_for="body.app-ready",  # a class only the site's script adds
    success="#account-menu",
)
```

On nodriver, a step with its own `wait_for` skips the readiness wait, so
`wait_for` is also how a step opts out of it on a page that is never quiet.
Selenium does not accept `wait_for`, so a Selenium login always runs the wait
and cannot turn it off; on a page that never goes quiet, each step costs up to
5 seconds or `timeout`.

**A selector should match one element.** When a field or submit selector matches
several elements, the step acts on the first visible one and logs
`login_selector_ambiguous` with the count. A responsive page often carries a
hidden mobile-menu copy of a link, or of the whole form, ahead of the visible
one. An element counts as hidden when it is not laid out, is `visibility:
hidden` or `opacity: 0`, or sits off the side of the page in an off-canvas
drawer. When several match and none of them is visible, the step fails and says how many
it found; when the element it would act on is disabled, the step fails and says
so. Either way, narrow the selector until it matches the one element a user
would click or type into.

**A failed login says why on its last lines.** For a login generated from
`LoginConfig`, `gp myshop login` ends with the verdict: the signal that did not appear (or the failure text, or the rate-limit
page) and the URL the page ended on, or the failed step and that URL. Read the
bottom of the output first. `gp --observe=full myshop login` adds a screenshot
and the page source.

### Filling a field from your own login()

A site whose sign-in `LoginConfig` cannot describe needs a hand-written
`login()` ([How graftpunk Works](HOW_IT_WORKS.md#2-custom-login-method-python)).
On nodriver, fill its fields with `fill_field` and not with `send_keys`:

```python
from graftpunk.plugins import SitePlugin, fill_field, wait_for_element


class MyShop(SitePlugin):
    site_name = "myshop"
    base_url = "https://myshop.example"
    backend = "nodriver"

    async def login(self, credentials: dict[str, str]) -> bool:
        async with self.browser_session() as (_session, tab):
            await tab.get(f"{self.base_url}/login")
            await fill_field(tab, "#user", credentials["username"], name="username")
            await fill_field(tab, "#pass", credentials["password"], name="password")
            await (await wait_for_element(tab, "#go")).click()
            await wait_for_element(tab, "#account-menu")  # raises when it never appears
        return True
```

When the sign-in did not work, raise inside the `async with`, or return `False`.
Either way `gp myshop login` leaves the session saved before as it was. Raising is
better, because the message says why. It is also the only one of the two that works
when your own code calls `login()` without `gp`: `browser_session()` then saves the
session of any block that ends without an exception.

`send_keys` raises nothing when the page has just replaced its form or Chrome
drops the keys; the login goes on with an empty field. `fill_field` reads the
field back, retypes when the value is not there, and raises `PluginError` when
the field is still empty after three attempts. A field that holds something else
is accepted with a warning, since a site may reformat what is typed. It reads the
field about 0.4 seconds after it has typed, so a page that redraws its form later than
that still loses the text: first wait for something the page shows once the form is
ready. It logs neither the value nor its length. A field whose page
moves on by itself once the field is full, as some one-time-code boxes do, still
needs `send_keys`: the read-back would find the field gone.

`wait_for_element` returns the first match, and raises `PluginError` when nothing
matches within `timeout` seconds (30 unless you say otherwise). nodriver's own
`tab.select` can raise while the page navigates, as it does right after a sign-in.

### Headless, MFA, and CAPTCHA

`headless` defaults to `False`, a visible window, because a login that needs a
human cannot be completed without one. Set `headless=True` only for a site that
needs neither an MFA prompt nor a CAPTCHA. Either way, `gp myshop login
--headless` and `gp myshop login --headful` override the setting for one
invocation. A login that normally runs headless is much easier to debug with
`--headful`.

### Identity-provider redirects

When submitting the form sends the browser to another host and back, declarative
login still works: the steps run on the form you configured, and the redirect
chain is just part of the post-submit wait. Two things matter. Set `url` to an
absolute URL when the form itself is on the provider's host rather than yours.
Set `success_url` to a glob that matches where the chain lands, not where it
passes through, and raise `timeout` above the default if the chain is slow.

### The session cache knows only what you typed

Sessions are cached per machine (with the default local storage backend, under
the graftpunk config directory) and shared by every project on that machine. The
account label on a slot is the identifier in the credentials you submitted,
slugified: `alice@example.com` gives `myshop@alice-example-com`. graftpunk never
asks the site which account is actually signed in.

From graftpunk 1.25.0, only a login field with an identifier name gives a
label, and it takes two tests. First, the name lower-cased with `_`, `-`, `.`
and spaces removed must be exactly `username`, `email`, `emailaddress`,
`useremail`, `loginemail`, `login`, `loginid`, `loginname`, `identifier`,
`user` or `userid`. Second, the name lower-cased with its separators kept must
contain `username`, `email`, `login`, `identifier` or `user`. When several
fields pass, the label comes from the first that contains `username`, then
`email`, `login`, `identifier` and `user`, and among those from the first
declared. So `{user_name, email}` labels from `email`: `user_name` contains
`user` but not `username` as written. A field that passes only the first test
(`e_mail`, `E-Mail`, `account`, `account_id`) gives no label. All four still
count as identifiers for observe redaction, which keeps their values in a
run's URLs; none of them names a session. A field named
anything else, such as `memberNumber` or `userPin`, never names a session, and
a login with no qualifying field caches the bare plugin name. Name the
identifier field `username` or `email`, or log in with `--as <label>` (which also
chooses the account when the site has [named ones](#several-accounts-of-one-site)). Before
1.25.0, a field whose name merely contains one of those five words (such as
`userPin`) could name the session after its value; pass `--as` there.

Trusting the credentials is fine until it is not. If the site can land you on a different account
than the credentials suggest (a shared login, an account switcher, an SSO tenant
that resolves elsewhere), the slot name is a claim nobody checked. When it
matters, write a command that asserts the identity against a live page and run
it after logging in:

```python
from graftpunk.plugins import CommandContext, command


@command(help="Who the cached session is logged in as")
def whoami(self, ctx: CommandContext) -> dict:
    profile = ctx.request_json("GET", "/api/profile")
    return {"email": profile["email"]}
```

## Secrets and configuration

Credentials come from environment variables. For several accounts of one site, they
come from [a file of named accounts](#several-accounts-of-one-site). Nothing secret
goes in the repository, ever.

For each field name in a `LoginStep`, the login command looks for
`<SITE_NAME>_<FIELD_NAME>`. The site name is uppercased with hyphens and spaces
turned into underscores; the field name is only uppercased, so keep field names
to letters, digits, and underscores or the derived variable name will be one no
shell and no env file can set. A plugin named `myshop` with fields `username`
and `password` reads `MYSHOP_USERNAME` and `MYSHOP_PASSWORD`. A plugin named `my-shop` reads
`MY_SHOP_USERNAME`. Setting `username_envvar` or `password_envvar` on the plugin
overrides the name for that field. If nothing supplies a value, the command
names the variable it looked for and prompts for it, masked for anything that
looks like a secret.

Two plugins that share one login (the same `session_name`) still read two sets of
variables, because the names come from `site_name`. Set `username_envvar` and
`password_envvar` on the second to the first one's variables, so that one saved
credential serves both. The two cover fields named `username` and `password`; any
other field, such as `email`, is always read from the variable named for its own
plugin's `site_name`, so name the identifier field `username` in both.

```python
from graftpunk.plugins import SitePlugin


class MyShopFresh(SitePlugin):
    site_name = "myshop-fresh"
    session_name = "myshop"
    username_envvar = "MYSHOP_USERNAME"
    password_envvar = "MYSHOP_PASSWORD"
```

### The workstation env file

Exporting credentials in a shell profile puts them in a plaintext file that
every process on the machine inherits. graftpunk's alternative is a per-machine
env file at `~/.config/graftpunk/env`, created 0600, managed with `gp config`:

```bash
gp config path                       # print the file's path
gp config list                       # every entry, raw (commands not evaluated)
gp config set MYSHOP_USERNAME alice@example.com
gp config get MYSHOP_USERNAME
gp config unset MYSHOP_USERNAME
gp config edit                       # open it in $VISUAL, else $EDITOR, else vi
```

Entries take two forms. `NAME=value` is a static: it is injected into the
environment at startup. `NAME=$(command)` is a command entry: the command runs
through `/bin/sh` at the moment something looks the value up, and its output is
the value. Nothing is stored but the command text.

That second form is how a secret manager's CLI supplies a credential without the
credential ever sitting in a file:

```bash
gp config set MYSHOP_PASSWORD '$(your-secret-tool read myshop/password)'
```

Single-quote it, or your shell evaluates the command at `set` time and stores
the output, which is exactly what you were avoiding. `gp config list` shows a
command entry as `[command]` and never runs it, and `gp config get NAME
--resolve` runs it and prints the result. A static entry has no such protection:
`gp config list` and a plain `gp config get NAME` both print its value verbatim,
which is the other reason to prefer the command form for anything secret.

A command entry runs only when a value is needed: a login, the first
access of an allowlisted setting, or a YAML plugin's `${VAR}` header or option
default when its command runs (see [Secret options](#secret-options)).
`gp --help` never triggers it, so having several sites configured this way does
not mean an approval prompt every time you use the CLI.

Precedence for a credential, highest first: the real environment, then the
workstation env file, then an interactive prompt. graftpunk's own `GRAFTPUNK_*`
settings have one more tier: real environment, workstation env file, a `.env` in
the working directory, then the field's default. `GRAFTPUNK_CONFIG_DIR` is the
exception: it comes from the real environment only, because the workstation env
file lives inside that directory, and a value set only in a `.env` is ignored
with a `config_dir_in_dotenv_ignored` warning. An environment variable set to
the empty string counts as unset, so a stray `export MYSHOP_PASSWORD=` does not
shadow the file.

The full design is in
[docs/rfcs/2026-07-28-workstation-env.md](rfcs/2026-07-28-workstation-env.md).

### Several accounts of one site

The variables above hold one set of sign-in details for each site. To sign in to
several accounts of one site, give each one a name in the accounts file.
`gp config accounts edit` creates the file, readable only by you, and opens it:

```toml
[mysite.store1]
username = "alice@example.com"
password = "$(your-secret-tool read mysite/store1)"

[mysite.store2]
username = "bob@example.com"
password = "$(your-secret-tool read mysite/store2)"
```

Then sign in by name, and run commands as either account:

```bash
gp mysite login --as store1
gp mysite login --as store2
gp mysite orders --session mysite@store2
```

The first login saves the session `mysite@store1`, and the second saves
`mysite@store2` beside it. Three commands help with the file:

```bash
gp config accounts list   # each site, its accounts, and which fields they have
gp config accounts path   # the file in use
gp config accounts edit   # open it in $VISUAL, else $EDITOR, else vi
```

`list` prints `[set]` or `[command]` for a field and never its value, and runs no
command. It also marks what a login could not use: a block whose name belongs to no
installed plugin, an account name that is not a usable one, a login field that is
`[missing]`, and a key that is not a login field.

The file is `~/.config/graftpunk/accounts.toml` (in `GRAFTPUNK_CONFIG_DIR` when that
is set). `GRAFTPUNK_ACCOUNTS_FILE` names another path, in the environment or as a plain
`gp config` value: a `$(...)` command there is not run, and stops the login. A file that
others can read logs `accounts_file_permissive_mode`. These are its rules:

- The first part of a block's name is the plugin's `site_name`, and not one of its
  aliases. The second is the account's name: lowercase letters, digits, `-`, and `_`,
  with a letter or a digit first.
- The keys are the login's fields: those in the `LoginStep` entries, or `username`
  and `password` for a hand-written `login()`. Every field has to be there. A key that
  is no login field logs `account_unknown_field`.
- Every value is text in quotes, a number too (`pin = "1234"`).
- A value that starts with `$(` and ends with `)` is a command. It runs through
  `/bin/sh` when a login needs it, and at no other time. Its output is the value, less
  one newline at the end.
- Any other value is used exactly as written, so `"$(whoami) and more"` is text. So is
  a command with a space or a newline after it, which the site would get as the
  password: a text that holds `$(` logs `account_partial_substitution_unsupported`.
  TOML reads a backslash in double quotes as an escape: write a password that holds
  one in single quotes (`'back\slash'`).
- A password that itself starts with `$(` and ends with `)` needs single quotes
  inside the double ones: `password = "'$(not a command)'"` gives `$(not a command)`.
  The single quotes are taken off in this case only.
- Two plugins with the same `session_name` can share accounts: a plugin with no block
  under its `site_name` uses the one named for its `session_name`.
- The file is read once for each login. A program that runs for days gets a changed
  password at its next login.

#### What `--as` does

The accounts file matters to a login only when it is given `--as`:

| Command | The file has no accounts for the site | The file has accounts for the site |
|---|---|---|
| `gp mysite login` | Uses the variables, then asks | The same |
| `gp mysite login --as store2` | The same, and the session is named `mysite@store2` | Uses `store2`, or stops when there is no `store2` |
| `gp mysite login --as ""` | As without `--as` | Stops |

The last row is for scripts: `--as "$STORE"` with `STORE` unset does not sign in to
whichever account the variables hold. When the file has accounts for other sites only,
`--as store2` first says so and lists those sites, so that a misspelled site shows.

Once the site has accounts, a login with `--as` takes every detail from the account.
It takes nothing from the variables and asks for nothing. It stops with exit status 2,
before a browser starts, and leaves the saved session as it was, when:

- the account is not in the file (the message lists the ones that are);
- a field is missing, empty, or not text;
- a field's command fails or prints nothing;
- the details are under `[mysite]` with no account name, or under an alias of the
  plugin;
- the file cannot be read or is not valid TOML, whatever the site. That includes a
  `GRAFTPUNK_ACCOUNTS_FILE` that does not exist or is a `$(...)` command in `gp config`.

All fields are checked before the first command runs, so a login that cannot start
raises no approval prompt of a secret manager. A sign-in that the site refuses exits
with status 1.

When the site later rejects the session of an account in the file, the advice gp prints
names the account: `Run: gp mysite login --as store2`.

#### In a container or a CI job

The file does not have to hold a secret. A command can print a variable or read a
mounted secret, so the file can be part of the image. Give it mode 0600 and the user
that runs the program as its owner, or each login logs `accounts_file_permissive_mode`:

```toml
[mysite.store2]
username = "$(printenv STORE2_USERNAME)"
password = "$(cat /run/secrets/store2_password)"
```

A program that keeps the details itself can write a file for one login and point
`GRAFTPUNK_ACCOUNTS_FILE` at it. A `/dev/fd/N` path works too, for one login: a
descriptor that was read before stops the next one. When it is a pipe, close the write
end first: the file is read to its end, so the login waits while the pipe is open.

#### Sign in from a program

`login_account` does what `gp mysite login --as store2` does and returns the name of
the session it saved:

```python
from graftpunk import GraftpunkClient, login_account


def orders(account: str):
    name = login_account("mysite", account, headless=True)
    with GraftpunkClient("mysite", session=name) as client:
        return client.orders().data
```

It takes the details from the accounts file only, prints nothing itself, and asks for
nothing. Its warnings, and the traceback of a login that raised, go to graftpunk's log,
which is stderr unless the program has configured structlog.
`headless` overrides `LoginConfig.headless`. Leave it out to keep the plugin's choice. A
hand-written `login()` that does not take the argument logs `login_headless_ignored`.

A login that does not end with a saved session raises one of four errors. All are
`LoginError`s, with the `site` and the `account`:

| Error | What happened | What to do |
|---|---|---|
| `AccountError` | The account is missing or incomplete, or the file cannot be read. No sign-in was attempted. `field` names the field, when it is one field's problem | Correct the file. Trying again does not help, unless a command failed for a passing reason |
| `LoginRefusedError` | The login ran and reported failure. `reason` and `url` say why and on which page, when that is known | Read `reason`. Do not repeat it in a loop: a wrong password can lock the account |
| `LoginInterruptedError` | The login raised or called `sys.exit`, or its session could not be stored. `reason` is `"timeout"`, `"missing_browser"`, `"bot_check"`, or `"other"`, and `original_type` names the type of the error the login raised. A field or a submit button that did not appear in time is a timeout, but not with the Selenium backend, which does not wait for one | Try again later after a timeout, and check the selector in the message if it comes back. Install the browser packages for `"missing_browser"`. For `"bot_check"`, a person has to log in ([When the site checks for bots](#when-the-site-checks-for-bots)). Otherwise read graftpunk's log (stderr, unless the program has configured structlog), which has the traceback |
| `LoginNotSavedError` | The login reported success, but nothing was saved under the account's session, or graftpunk could not confirm that it was | See below |

```python
import logging

from graftpunk import LoginError, LoginInterruptedError, login_account


def try_login(account: str) -> str | None:
    try:
        return login_account("mysite", account, headless=True)
    except LoginInterruptedError as exc:
        if exc.reason == "timeout":
            return None  # try again later
        raise
    except LoginError as exc:
        logging.error("no session for %s: %s", exc.account, exc)
        raise
```

`LoginNotSavedError` has two messages. "Saved nothing to" means that a hand-written
`login()` saved its session under another name, or only wrote cookies back to the one
there was: use `browser_session()` or `cache_login_session(self, session)`. "Could not
confirm" means that the session store could not be read, before the login or after it.
The session may well be there, so check the store, and then try again. The command `gp mysite login` exits with status 0
in these cases, with a warning unless the store could be read again by the end.

A mistake in the call raises something else: `PluginError` for a site that is unknown
or has no login, `ValueError` for a name that no account can have, and `RuntimeError`
for a call from a running event loop.

The call blocks until the login has ended, and calls from several threads run one at a
time. From a coroutine, call it in a thread:

```python
import asyncio

from graftpunk import login_account


async def sign_in(account: str) -> str:
    return await asyncio.to_thread(login_account, "mysite", account)
```

A plugin's `login()` may itself sign in to another site this way, directly or, from an
`async def login()`, through `asyncio.to_thread`. It must not wait for a call made in a
`threading.Thread` or with `loop.run_in_executor`, nor for one made in a thread or a task
that an earlier login left running. graftpunk cannot tell such a call from an unrelated
one, so the two would wait for each other for ever. A call that is
still running when the login that started it ends can overlap an unrelated login.

#### What a hand-written `login()` changes

A plugin with its own `login()` is handed the account's details like any other. Two
protections depend on how it signs in:

- **The session saved before is kept until the login reports success** when it signs in
  through `browser_session()` or `browser_session_sync()`. A `login()` that calls
  `cache_session` or `cache_login_session` itself replaces it at once, even when it then
  fails.
- **A recording of the login (`gp --observe=full mysite login`) is scrubbed by the shape of what was posted**, as
  that of `gp observe interactive` is, and not by the account's values:
  `browser_session()` is not given them.

#### What stays out of logs and recordings

graftpunk scrubs a login's secrets from what it prints, logs, and raises, with `--as` or
without. Every login field is a secret unless its name is an identifier's, such as
`username` or `email`, and identifiers are shown. A `LoginError` is safe to log with its
traceback. Four limits hold everywhere:

- A secret shorter than three characters is not scrubbed.
- The name of the session a login writes is shown whole in its messages, also when a
  secret is part of it, as when an account is named after its customer number.
- A secret that the `login()` itself puts into `credentials`, such as a one-time code,
  is known only once the login has ended. It is not in the error or in the log line about
  a failure, but it can be in log lines from before.
- The error output of a failed `$(...)` command goes to the log as it comes, less the
  account's other secrets, because graftpunk does not know what is secret in it. The
  error itself gives only the exit status.

What a plugin's own code prints, or logs with the standard library, is not scrubbed
either. Neither is what a thread writes after the login has ended.

A `gp --observe=full` run of a command is scrubbed of the text values the file holds for
the site, in all of its accounts. A run you mean to share can still show who the account
is, and more:

- The session's cookies and tokens stay, and whoever has them is signed in as the
  account: treat the run like a saved session.
- An identifier, such as a username or an email address, stays in the URLs. Elsewhere it
  is replaced only where it stands as a whole value.
- Response bodies written to `bodies/` are not scrubbed.
- Only text is scrubbed. A number, or a key of an object, that the plugin logs with
  `ctx.observe.log()` stays as it is.
- A `$(...)` value is not scrubbed, since no command is run to learn it.
- None of the file's values is scrubbed when the file cannot be read, or is not a regular
  file, such as a `/dev/fd/N` path: reading that would use up what a login needs. The log
  then has `observe_accounts_unavailable`.

Keep only sign-in details in the file: a URL or a word such as `yes` under a key that is
no identifier's is replaced wherever it occurs, which spoils the recording. Recordings of `gp http` are not scrubbed of any account's values:
use `--no-observe` when a request sends one.

### Resolve a secret by what it is, not by what it is labelled

When a secret manager holds the credential, select the field by its purpose or
its type, not by the label somebody typed when they saved the item. A site's own
registration form can put the answer to a security question in the field
labelled "PIN", and a vendor's importer will happily preserve that. Reading by
label gives you a value that looks right and fails on every login. Read by the
item's password field, its username field, or an explicitly typed field, and
verify once by logging in.

### Keep the developer's own environment out of the tests

A generated `tests/conftest.py` is two imports and three assignments:

```python
from pathlib import Path

from graftpunk.testing.plugin import fixtures_are_sanitised, site_env_scrubber

scrub_site_env = site_env_scrubber("MYSHOP_")
FIXTURES_TREE = Path(__file__).parent / "fixtures"
sanitised_fixtures = fixtures_are_sanitised(FIXTURES_TREE)
```

`site_env_scrubber(prefix)` returns an autouse pytest fixture that removes every
environment variable starting with `prefix` for the duration of each test and
restores them afterwards. Assigning it to a module-level name is what registers
it. Without it, a developer who has `MYSHOP_PASSWORD` in their environment gets
a green suite on code that fails for everybody else. The last two lines wire
in the fixtures check described in
[Deriving a fixture from a capture](#deriving-a-fixture-from-a-capture).
`FIXTURES_TREE` is the whole fixtures directory.

When a suite's conftest has gp's check, it covers the first plugin's fixtures
alone. Adding a plugin to such a suite lists its fixtures directory in
`SUITE_MEMBER_FIXTURES`, a tuple gp owns and edits, and the check skips every
directory listed there (`skip=`, new in graftpunk 1.41.0):

```python
from pathlib import Path

from graftpunk.testing.plugin import fixtures_are_sanitised, site_env_scrubber

scrub_site_env = site_env_scrubber("MYSHOP_")
FIXTURES_TREE = Path(__file__).parent / "fixtures"
SUITE_MEMBER_FIXTURES = ("otherstore",)
sanitised_fixtures = fixtures_are_sanitised(FIXTURES_TREE, skip=SUITE_MEMBER_FIXTURES)
```

`gp plugin new` makes that edit when it adds the plugin: it adds the name to the
tuple, or turns the check above into this one, and raises the project's graftpunk
requirement to 1.41.0 when it does, printing `reinstall the project`. Until you
reinstall the project with graftpunk 1.41.0 or later (`uv pip install -e ".[dev]"`
or `pip install -e ".[dev]"` in its environment), every plugin's tests fail at
`tests/conftest.py` with `TypeError: fixtures_are_sanitised() got an unexpected
keyword argument 'skip'`. Both edits only narrow what is checked. When the
conftest has no check at all, adding a plugin leaves it so, since a new check over
the first plugin's fixtures could fail that plugin's tests; it prints a line
naming `gp plugin upgrade --plugin <first plugin>`, which writes all three lines.
`SUITE_MEMBER_FIXTURES` has to be a tuple of directory names: `skip` refuses a
string or a path. A check you wrote some other way is yours and is left as it
is, and it may still walk every member's directory. The new plugin's own
`tests/test_<name>.py` binds the scrubber and the check for its own prefix and
its own `tests/fixtures/<name>/`:

```python
from pathlib import Path

from graftpunk.testing.plugin import fixtures_are_sanitised, site_env_scrubber

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "otherstore"
scrub_site_env = site_env_scrubber("OTHERSTORE_")
FIXTURES_TREE = FIXTURES_DIR
sanitised_fixtures = fixtures_are_sanitised(FIXTURES_TREE)
```

A fixture bound in a test module serves that module's tests only and, there,
replaces the conftest's fixture of the same name. A suite member's test modules
are `tests/test_<module>.py` and every `tests/test_<module>_<anything>.py`,
where `<module>` is the plugin's module name (`my_shop` for `my-shop`); a file
two members' names both fit belongs to the longer one (`test_my_shop_x.py` is
`my_shop`'s, not `my`'s). Each of them binds the three names, so every test of
the member is scrubbed and runs only after its own fixtures pass the check. A
test of the member in a file with another name gets neither.

A file the first plugin's module name wins is the first plugin's, never a
member's (`test_shop_eu_orders.py` is `shop_eu`'s when `shop_eu` is first and
`shop` a member). So a bad fixture fails the tests of the plugin it belongs to,
and no other plugin's.

`gp plugin check` holds each member's test modules to the three names, reports
a member whose `tests/fixtures/<module>/` is missing, reports a conftest check
that still walks every member's directory, a `SUITE_MEMBER_FIXTURES` that is not
a literal tuple (write it as a literal tuple of directory names), or one that
does not list a member, and holds the conftest to the three suite lines above
for the first plugin. The fix it names is `gp plugin upgrade --plugin <name>`.
For a member, that adds the names to its test modules and creates its fixtures
directory; in the shared conftest it adds the member to the tuple and scopes
gp's whole-tree check, which only narrow what is checked, and it never adds a
check the conftest lacks. When the member has no test module, the one it creates
holds a test that requests the check, since pytest runs a module's fixtures only
for a test it collects there. For the first plugin, it writes the conftest's
check over its own fixtures, which then fails its tests on any of them that
lacks a sidecar. A bare `gp plugin upgrade` does all of it for every plugin.

## Harden

### Test against fixtures, not against the site

`graftpunk.testing` answers a command's requests from files on disk:

```python
from pathlib import Path

from graftpunk.testing import fixture_context

from graftpunk_myshop.plugin import MyshopPlugin

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "myshop"


def test_orders_lists_every_order() -> None:
    ctx = fixture_context(
        FIXTURES_DIR,
        plugin_name="myshop",
        base_url="https://myshop.example",
    )
    result = MyshopPlugin().api_orders(ctx)
    assert [order["id"] for order in result["orders"]] == ["1001", "1002"]
```

`fixture_context(dir, **kwargs)` is `make_context(session=FixtureSession(dir),
**kwargs)`. `FixtureSession` is a session that never opens a socket: it answers
each request from the file in the fixtures directory named for that method and
templated path, the same name `gp observe fixtures` writes. `GET /api/orders`
reads `get_api_orders.json`; `GET /api/orders/1001` reads
`get_api_orders_{order_id}.json`. No matching file answers 404.

To test a command that refuses to be recorded, pass `recording=True`:
`ctx.observe.recording` is then `True`, and nothing is recorded.

```python
import pytest

from graftpunk.plugins import CommandError


def test_customers_refuses_to_be_recorded() -> None:
    ctx = fixture_context(FIXTURES_DIR, plugin_name="myshop", recording=True)
    with pytest.raises(CommandError):
        MyshopPlugin().customers(ctx)
```

A `<filename>.meta.json` sidecar beside a fixture supplies its status and
content type. `gp observe fixtures` writes one for every capture to commit
beside the fixture. It holds no URL, no header, cookie, or query value, and no
time but the run id's: only the status, the content type, the hash of the
captured body, the
request's body parameter names, every cookie name the recording set or sent
except a cookie that only ever held form state, the reasons each of those names
is flagged, the token names the digest found, which of those names the
fixtures check looks for in this fixture (`checked_names`, below), and the
plugin part of the session name and the run id of the `gp observe` run the
capture came from, never an account label (`observe_run`, below). A run id is
`%Y%m%d-%H%M%S-<pid>`, the date and time the recording started and the id of
the process that recorded it, so a committed sidecar says when its capture was
recorded.

A cookie whose every non-empty value in the recording (in any request or
response) is form state holds no credential, so its name is left out of
`flagged_names`: an invented fixture keeps such a name as a key or in prose.
Form state is words, one word in capitals, a camelCase name, a name of a
few words, or punctuation alone.
Words are a search term such as `running shoes`, `iPhone 15`, `café`,
`salt & pepper` or `512gb ssd`, a number of at most 5 digits such as `lot=12`,
or a date. Words are read percent-decoded (`caf%C3%A9` is `café`), and a value
that decodes to bytes that are not UTF-8 (U+FFFD), to a control character other
than a tab, a newline or a carriage return (U+0000 to U+001F, U+007F, U+0080 to
U+009F), or to a lone surrogate is not words, so percent-encoded random bytes
stay flagged. A word in capitals is a party or a code a form keeps in capitals
(`LANDOWNER`, `GRANTEE`, `BRAL`); a camelCase name is a tab or field name
(`currentTab`, `tabLISTresults`); a name is how a records search keeps a person
(`SMITH, JOHN`, `ST. JOHN`, `O'Brien Mary`). A value in one pair of double quotes, as a
server may send it, is judged without them. A value of ASCII punctuation and
spaces alone, such as a field cleared to a quoted empty string (`""`), holds
nothing; a control character (`%00`) or a percent-encoded value that decodes
to something other than ASCII is not punctuation. An empty value beside another value is a cleared field and is
ignored. A cookie stays flagged, whatever its values, when its name reads as a
token name (`csrftoken`) or has a session part (`sessionid`, `PHPSESSID`,
`JSESSIONID`, `connect.sid`, `myshop_session`, `auth`, `jwt`, `login`), or when
a response in the recording set it with `HttpOnly`, either by its `Set-Cookie`
header carrying the attribute or by the HAR's `response.cookies` entry saying
`httpOnly` is true (a HAR often leaves `httpOnly` out of that array when the
header has it). It also stays flagged when any value it held is not form state
(a session id), or when the recording shows no non-empty value for it. A
cookie no response sets that requests only ever sent empty holds nothing, since
that is what the browser sent. A cookie a response only ever set literally empty
stays flagged, since a recorder can lose a value the `Set-Cookie` header held,
and a cookie with any HAR entry that has no value field stays flagged whatever
its other values; a cookie only ever set to `""` does not.

Check that your session cookie is in `flagged_names` before you commit a
sidecar. A cookie the recording only sends, which no response in it sets, is
judged by the same rule as one a response sets. That is the state of every
cookie in a recording made with a cached session, which reaches the browser
before the recording starts, so analytics cookies and plain names such as `id`
can be flagged too. That does not fail an honest fixture: the fixtures check
looks for a flagged cookie name only in a fixture whose capture held that
cookie's value (`checked_names`, below), so an `"id": 7` key passes when the
recording sent a cookie named `id` whose value the captured body does not hold. The sent
cookies are read from the HAR's `request.cookies`, or from its
`Cookie` headers when that array is missing or empty; a recording that kept
neither (nodriver 0.48.1 delivered no request `Cookie` header on a measured
login) never flags a cached session, so record with a current nodriver or
record a fresh login. A session cookie can still be left out when its name has
no session part, no response set it with `HttpOnly`, and every value it held is
form state. A numeric id of 5 digits or fewer is always form state. So is a value made of space- or `+`-separated pieces of 3 or fewer letters
and digits with a letter among them (`aB3+xY7+qW2`), and so are groups of
digits separated by spaces or `+` (`4111 1111 1111 1111`, `555 123 4567`): a
cookie holding only such values is not flagged. A short random id sometimes is.
Measured on 100,000 random values per shape on 2026-10-24
(`scripts/cookie_value_rates.py` prints the table), these are left out in total, counting the ids `reads_as_words` already left out before 1.25.0:
14.6% of 8 lowercase letters, 0.88% of 8 standard-base64 characters, 2.7% of 6
mixed-case letters, 0.78% of 8 and 0.21% of 12. Ids of capitals alone are told
from a word in capitals only by their letter pairs, as lowercase ids have been
since 1.23.0, so 42% of 4 random capitals, 19% of 7 and 5.2% of 12 are left
out, and so are 16% of 8 random characters of capitals and spaces, which can
read as a name. An id of capitals and
digits is left out only when a draw holds no digit: 1.1% at 8 characters, 0.09%
at 12 and none at 16. The graft skill's `fixture-leaks.py`, which compares a
fixture with the capture it was derived from, still reports any value from the
captured response body left in the fixture, each run of 3 or more digits
included. It skips a key shaped like a schema name without a digit (`orderId`,
`created_at`), a GraphQL type, field or operation name held as a value (an
identifier under `__typename`, in `errors[*].path`, or as `operationName`; one
under `errors` or `extensions`, such as a tracing resolver's `fieldName`, that
names a key or a type of the same body; a camelCase one, such as
`"sortBy": "createdAt"`, that names a key of the same body),
`true`, `false` or `null`, and a value shorter than four characters unless it
has three and holds a digit (and those match only with no letter or digit beside
them), and in a fixture that parses as JSON it does not look inside such a key;
a value used as a whole key, as written or in capitals, is still reported. A
fixture that does not parse as JSON (a Python module, HTML) is searched as plain
text, keys included. With `--har` and the run's HAR it also reports each flagged
name whose recorded value (a cookie sent or set, a header, a meta or
hidden-input token) is in the fixture, by line number, without printing the
value. It runs when the skill derives a fixture, not in the suite.

A form-state cookie can stay flagged the other way, when one of its values is
not form state. A value is form state when it is ASCII punctuation and spaces
alone, or when either of these rules reads it as words. The rule
`graftpunk.har.paths.reads_as_cased_words` applies accepts three shapes, all
ASCII:

- Capitals alone, at most 15 letters spelled with letter pairs English words
  use (`LANDOWNER`, `NASA`, `LEGO`).
- camelCase of at most 3 parts of at most 15 letters. A part is a lower
  case or capitalised word of at least 3 letters, spelled so and holding a
  vowel (y counts), a capitalised joining word (`By`, `Of`, `To` and a few
  more), or a run of at least 2 capitals, which must be spelled unless it ends
  the value and has at most 3 letters (`viewPDF`). A run of capitals before lower case is read both as its own part (`tab`,
  `LIST`, `results`) and as giving its last capital to the next part (`parse`,
  `HTML`, `String`). So `currentTab`, `tabLISTresults`, `searchByNAME` and
  `viewPDF` read so. A value that starts with a capital reads so only at 12
  letters or more, with no joining word and every run of capitals spelled
  (`LISTviewResults`, `HTMLParserView`).
- A name of 2 to 4 words with a space among the joins, joined by a space, a
  comma, an apostrophe, a full stop or a hyphen, each word a capital initial or
  a word of at most 15 letters capitalised or in capitals and spelled so
  (`SMITH, JOHN Q.`, `O'Brien Mary`).

`iPad` (a first part of 1 letter), `CurrentTab` and `HTMLParser` (a capital
first, under 12 letters), `currentTab2` (a digit), `XL` (the pair `xl`) and a surname with a
letter pair English words do not use (`cz`, `sf`) do not read so. The rule
`graftpunk.har.paths.reads_as_words` applies is:

- A value of one word reads as words when no run of 6 or more digits or other
  id shape is in it and each of its runs of letters and digits, split at `-`,
  `/`, `.`, `_` and other punctuation, is a number, a version (`v2`), or a word
  of at most 15 letters, all lowercase, all capitals or capitalised, spelled with
  letter pairs English words use, optionally followed by 1 or 2 digits. So
  `shoes`, `USD`, `Monday`, `shoes2`, `en-US`, `t-shirt`, `USB-C` and a date
  such as `2026-10-19` read as words, and `iPad`, `iPhone`, `eBay`, `NASA`,
  `XL`, `LEGO`, `512gb`, `24ct` and `50lbs` typed alone do not (`XL` fails on
  its `xl` pair, `NASA` on its run of 4 capitals, `512gb` because a quantity
  counts only beside other words). `NASA` and `LEGO` are still form state, by
  the cased-words rule above.
- A value of several words reads as words when no word holds an id and every
  word is one of: such a word, a number, at most 3 letters and digits (`4K`,
  `TV`), a quantity of a number and a lowercase unit from a fixed list (`512gb`,
  `12pk`, `10x10`), a word of 4 or more letters in one brand casing (`iPhone`,
  `eBay`), a word holding an accented letter, or punctuation (`&`), with a letter
  somewhere when a punctuation word is present. So `iPhone 15`, `iPad Pro`,
  `XL shirt`, `512gb ssd`, `salt & pepper` and `10 19 2026` read as words, and
  `YouTube Premium`, `MacBook Air`, `PlayStation 5`, `LEGO set`, `HDMI cable`,
  `512GB ssd`, `16GB ram`, `1.5l bottle`, `2.4ghz router`, `1080p tv`,
  `xbox one` and `mcdonalds menu` do not (`xbox` holds the pair `xb`, and
  `mcdonalds` the pairs `mc` and `cd`).

A cookie the server set with `HttpOnly` stays flagged whatever its values. When
a form-state cookie you expected to be left out is in `checked_names` and an
honest fixture fails on its name, record again searching only plain words and
regenerate the sidecar, or rename the name in the fixture where its structure
allows.

`checked_names` lists the flagged names the fixtures check looks for in this
fixture. It changes nothing for a token name: every flagged token name (a meta
tag, a hidden input, or a header the digest found as a token) is always in it,
and is checked as before, since a token's value can come from a place the
recording does not hold in full, such as a field a script filled. A flagged
cookie name is in it when one of the cookie's recorded values is in the captured
body (the value as recorded, percent-decoded, or without the double quotes a
cookie value may carry, found in the body as written or with its backslash
escapes, HTML character references, or percent-encoding decoded, alone or two
together), or when the recording did not keep or show the cookie's value, or no
recorded request sent the cookie a value, which `gp observe fixtures` cannot compare. A
cookie's recorded values are the HAR's cookie arrays and every `Cookie` and
`Set-Cookie` header: what the recorded headers carried, not every value the
cookie held, since a token rotated or set by a script after the last request
that sent the cookie is in none of them. So a cookie name is left out only when
every occurrence of it in the captured body is read by one of two strict
readers: a key of a JSON object that parses where it starts in the body (or in
the text of a JSON string there), read with its parsed value; or a void `input`, `meta`,
`param` or `link` element, with or without `/>`, with a `value` or `content`
attribute, whose `name`, `id`, `property`, `itemprop` or `http-equiv` is the
name, in any attribute order. Every value read so must hold nothing (for an
element, every attribute value but the naming one, and every attribute name
that is not an HTML attribute of that element): a boolean, null, empty, form state by the rule above, a number
whose text is form state, or an object or array whose keys and values all hold
nothing. Any other mention of the name (`?csrftoken=2` or any `name=v` in a
URL or query string, which no reader reads as a pair, so it keeps the name in
unless the URL is itself a value a reader judges whole, where it is judged like
any value; `csrftoken: <code>...</code>` in a page,
`Cookies.set('csrftoken', ...)`, a `{"name": "csrftoken", "value": ...}` pair, an
attribute named `csrftoken`, a `textarea` or other element that holds text, a
table cell) keeps it in, so a cookie named `id` stays in for nearly every HTML
capture, where `id="..."` names an attribute. An honest `"id": 7` or `"user": "alice"` leaves the name out, while
`"csrftoken": "<an opaque token>"` and `"user": {"email": "ann@myshop.example"}`
keep it in. The values are compared in
memory and never written; the list is names only. Where the name stays checked
(an endpoint that returns a `csrftoken` token), the check fails on the name in
the fixture, since it cannot tell an invented value from the recorded one;
rename the key where the plugin does not read it. A sidecar written before
1.33.0 has no `checked_names` (schema 2 or 1), and the check looks for every
flagged name in its fixture, as before; regenerate it with `gp observe
fixtures` to have a cookie name left out where the capture held none of its
values and held the name only in name-value pairs holding nothing. That also means the name check
no longer catches a recorded cookie value pasted into a fixture from anywhere
other than its capture, even under its cookie's name: `{"id": 7,
"myshop_session": "<the recorded session value>"}` passes the name check of a
sidecar whose capture never held that value. On your machine the value check
below catches it.

`observe_run` (from schema 4, graftpunk 1.35.0) names the run the capture came
from by the plugin part of its session name and its run id: a run of
`myshop@alice` is `{"plugin": "myshop", "run": "<run id>"}`. It never holds the
account label or a path. When the suite runs where that run is on disk, which is the machine you ran
`gp observe fixtures` on, `fixtures_are_sanitised` also compares the fixture
with every value the run recorded for each flagged name (a cookie sent or set,
a request or response header, a field a request body sent, a meta or
hidden-input token, in the HAR, the bodies kept beside it, gp's DOM snapshots
and `page-source.html`), as the graft skill's `fixture-leaks.py --har` does,
and fails on a match with the flagged name and the fixture's line numbers,
never the value:

```text
get_orders.json: the recorded value of flagged 'myshop_session' is still in the fixture (line 3), as its observe run 20261006-101500-4242 of myshop on this machine recorded it; invent a value in its place.
```

It looks for the run id in each of the plugin's session directories (`myshop`,
`myshop-alice`, and so on) and reads only that run's files. A recorded value
is not looked for only when it is empty, `true`, `false` or `null` in any case,
or shorter than four characters without being three that hold a digit, since a
fixture cannot invent `true` away; every other value is, a username, a name or a
three-digit PIN included, which matches only with no letter or digit beside it
(`482` is not found in `14829`). In a fixture that parses as JSON, a quoted key
in key position shaped like a schema name without a digit (`"orderId":`) is
blanked before the search, so a recorded value inside such a key is not
reported; one equal to the whole key, as written or in capitals, is. Any other
fixture is searched as plain text. In CI and on a teammate's checkout the run is
not there, and the check is the name check alone, with no warning; the line the
check prints on every run ends with
`, N compared with the values their observe run recorded on this machine`, so
you can see which check ran. When the run is there but cannot be read (a
damaged `network.har`, a permission error, a file of the run the check needs
and cannot read, such as a symlink loop, a body file the HAR names that is
missing, or the same run id under two of the plugin's sessions), the suite
fails with one line naming the plugin, the run id, and any such file by its
path inside the run, and never the observe directory's path or an account
label, since a value check that quietly did not run reads as a pass; make the
run readable and the only one of its id, or move its directory out of
`~/.local/share/graftpunk/observe/` to have the fixture checked by its names
alone. When the check cannot tell whether the run is there (the observe
directory cannot be listed, or a session directory of the plugin cannot be
searched), the suite fails with a line saying the lookup could not be
completed; make those directories listable and searchable. A sidecar written before 1.35.0 names no run, so its
fixture gets the name check only; regenerate it with `gp observe fixtures` while
the run is on disk to turn the value check on. A graftpunk older than 1.35.0
refuses a schema 4 sidecar, so a suite pinned below 1.35.0 needs its pin raised
before it reads one.

`graphql_operation` (from schema 5, graftpunk 1.39.0) names the GraphQL
operation the captured request carried (`OrdersByCustomer`, or `(anonymous)`
for one without a name), the same one the fixture's file name holds. Only a
fixture of a GraphQL operation gets a schema 5 sidecar; every other sidecar is
written as schema 4, as before. A graftpunk older than 1.39.0 refuses a schema 5
sidecar (`sidecar: schema 5 is not one this graftpunk reads`), so a suite pinned
below 1.39.0 needs its pin raised before it reads a GraphQL fixture's sidecar.

`endpoint_family` (from schema 6, graftpunk 1.42.8) is the template of the
collapsed endpoint family the fixture was written for, as `gp observe digest`
prints it (`/products/{product_id}`), when the digest collapsed recorded paths
that do not template so on their own (`/products/alpha-widget-2`).
`FixtureSession` answers a request for any member of the family from that
fixture when no file is named for the request's own path. Only such a fixture
gets a schema 6 sidecar; every other sidecar is written as schema 5 or 4, as
before. A graftpunk older than 1.42.8 refuses a schema 6 sidecar, so a suite
pinned below 1.42.8 needs its pin raised before it reads one.

`flagged_reasons` says why each flagged name is flagged, and the suite's
problem line repeats it, so you can tell a form-state cookie from a session
value without the recording: `token_candidate` (the digest found the name as a
token), `token_name` or `session_name` (the name alone), `http_only` (a
response set it with `HttpOnly`), `value_not_form_state` (a recorded value is
not form state), `value_not_kept` (an entry in the recording holds the cookie without a value),
`no_value_seen` (the recording shows no non-empty value), and two context
reasons, which are never a name's only reasons: `sent_only` says no response in
the recording set the cookie, and `out_of_scope_only` (from schema 4) says every
request that sent or set it went to a host outside the run's scope, such as an
ad host's `NID`. Hosts are compared without their ports, since a cookie is not
scoped by port, and an IP address is in scope only when it is the primary
host's. A cookie any in-scope request carried does not get it, so
`_ga` and `_gid`, set by script on the site's own domain, do not; telling an
analytics cookie from a session by name is not what it does. A name flagged only by `value_not_form_state` (with or without `sent_only`) with values you know to
be form state is the false positive the paragraph above describes; a name with
`http_only`, `session_name` or `token_name` is a credential until you have
checked otherwise.

A body key that does not read as a field name, or that holds an id by the
digest's rule, is dropped from `body_params`, and a cookie or token name that
holds an id is left out of `flagged_names`, in any form; `redacted_names`
counts those cookie and token names (a dropped body key is not in the count).
The rule is lexical, so an account value in a shape it does not read as an id
is kept: read both lists before you commit a sidecar.

```json
{
  "body_params": [],
  "capture_sha256": "4f6c1e0a9d2b7c3e8f5a1d6b0c9e2f7a3b8d4c1e6f0a5b9c2d7e3f8a1b6c0d4e",
  "checked_names": [
    "X-Csrf-Token"
  ],
  "content_type": "application/json",
  "flagged_names": [
    "X-Csrf-Token",
    "myshop_session"
  ],
  "flagged_reasons": {
    "X-Csrf-Token": [
      "token_candidate"
    ],
    "myshop_session": [
      "http_only",
      "session_name"
    ]
  },
  "observe_run": {
    "plugin": "myshop",
    "run": "20261006-101500-4242"
  },
  "redacted_names": 0,
  "schema": 4,
  "status": 200
}
```

Here `X-Csrf-Token`, a token name, is looked for in the fixture, and
`myshop_session` is not, since the captured body did not hold the session
cookie's value; on the machine holding run `20261006-101500-4242` of `myshop`,
the fixture is also compared with every value that run recorded for both names.

Without a sidecar, `FixtureSession` answers with status 200 and guesses the
content type from the extension, but the generated suite's fixtures check fails
on any fixture that has none (see
[Deriving a fixture from a capture](#deriving-a-fixture-from-a-capture)). A
fixture you make by hand gets a sidecar of its own with all ten keys shown
above (the key set is closed, so a sidecar missing one is refused), its own
`status` and `content_type`, and `"body_params": []`, `"capture_sha256": null`,
`"checked_names": []`, `"flagged_names": []`, `"flagged_reasons": {}`,
`"observe_run": null`, and `"redacted_names": 0`. A sidecar is how you test an
error path: copy a fixture together with its sidecar, set the copied sidecar's
`status` to 403, and assert that the command raises `SessionRejectedError`.

### Deriving a fixture from a capture

```bash
gp observe fixtures myshop --match "GET /api/orders" --match "GET /api/orders/{order_id}"
```

The first argument is the recording's name. `--match` takes a
`"METHOD template"` pair, is required, is repeatable, and accepts a glob in the
template. The template is the one `gp observe digest` prints, a collapsed family
included: a dozen product pages the digest shows as `GET /products/{product_id}`
are matched by that template and written as `get_products_{product_id}.json`,
and the sidecar records the family (`endpoint_family`, below). `FixtureSession`
answers a request from the file named for its own path first, so the generated
tests' id-shaped value (`"1001"`) reaches that fixture by name, and a real slug
(`/products/alpha-widget-2`), which has no file of its own, is answered from the
fixture whose sidecar names a family holding it. Before 1.42.8 the sidecar did
not record the family, and a real slug answered 404. A family row works
differently: no file is ever named for its template. Its command's generated
test passes the value one recorded member sent (`search_slug="north-region"`),
so it reads that member's own fixture, `get_search_north-region_items.json`, and
`--match "GET /search/{search_slug}/items/"` writes every member's recordings,
each under the member's own name, as naming each member would. A glob such as
`GET /search/*` matches the members' templates, never the family's. `--out PATH`
chooses where
to write (`./tests/captures` by default), `--limit N` caps how many files are
written per matched template (5 by default), and `--allow-tracked` overrides the
refusal to write onto a git-tracked path. A template's fixture recording, the
one `gp plugin new`'s digest chose (see above: the most-recorded type with a
body, ties going to JSON and then to the earliest, or, with no type having a
body, the same rule over every type; the first recording of that type with a
body, or its first recording when the type is empty-only), is written first and
takes the unsuffixed name a generated test reads; the others, an empty
one included, get `#1`, `#2` suffixes (a `#` cannot occur in a path, so a repeat
never takes the name of a numeric segment), and two templates that would share a
fixture stem (`/a_b` and `/a/b`, or `/Users` and `/users`, whatever their
extensions, since `FixtureSession` looks a fixture up by stem and a
case-insensitive filesystem holds one of them) are refused before anything is
written, as `gp plugin new` writes one test and a `GP-FILL` for such a pair;
`FixtureSession` serves only a file that is the stem plus one extension
(`get_api_users.json`, never `get_api_users.csv.txt`), so those extras are there
for you to read, not for a test to load. A 3xx or 204 response recorded with no
text (graftpunk's own recorder keeps none for a redirect hop) has no body by
definition and gets an empty fixture and its sidecar, whose `capture_sha256` is
null, since an empty body holds nothing to sanitise (the fixtures check below
counts it among the fixtures accepted on declaration); any other response
recorded with no text (a binary one) is skipped and named.

Then do the work by hand. Copy the capture and its `.meta.json` sidecar into the
plugin's fixtures directory together, under the same names, and edit only the
copy of the capture. **A fixture copies the real structure and invents the
content. No captured page is committed.** Keep the shape of the response and
replace every real value: order ids, names, addresses, amounts, tokens, ids in
URLs. `tests/captures/` is gitignored and stays that way; `tests/fixtures/` is
committed and contains nothing that came off a real account.

The generated suite holds you to part of that. Its `tests/conftest.py` wires in
`fixtures_are_sanitised`, which walks every non-dotfile under `tests/fixtures/`
on every run (a `.DS_Store` or an editor swap file is skipped, like `.gitkeep`)
and fails when a fixture has no sidecar, when a fixture is still byte for byte
its capture, when a name in the sidecar's `checked_names` turns up in the
fixture (every token name, and a cookie name whose recorded value the capture
held, or held other than in a name-value pair holding nothing; any flagged name,
for a sidecar written before 1.33.0), when a value
the sidecar's observe run recorded for a flagged name is in the fixture (only
where that run is on disk; see `observe_run` above), when a
sidecar is outside its declared format, when a fixture, or a directory under
`tests/fixtures/`, cannot be read, when an entry there is not a regular file
(a FIFO, a socket or a device), or when a sidecar's fixture is gone. A checked name is matched case-insensitively
and only as a whole name. Letters, digits, `_` and `-` continue a name. The rest
of the punctuation an RFC 6265 cookie name can hold (`` . $ ! * ^ ` ~ ``)
continues it only between two of those, as in `connect.sid`; anywhere else it
ends the name, and so does every other character, `#` and `|` included. The
fixture is read as written and in decoded forms: its `\uXXXX`, `\xXX`, `\n`,
`\r`, `\t`, `\b` and `\f` escapes decoded, its HTML
character references decoded, and percent-decoded up to three times while it
keeps changing. A checked `myshop_session` therefore fails
`{"myshop_session": "x"}`, `?a=1&myshop_session=x`, the same pair behind an
escaped `&` (`\u0026`, `\x26`, `%2526`), the same pair after an escaped newline
(`\nmyshop_session=`) or a URL's `#`, `` `myshop_session` ``, and a sentence
ending in `myshop_session.`, and a checked `text` does not fail `context`,
`text-align` or `text.v2`. A name joined to another by a full stop
(`req.cookies.myshop_session`) is read as one longer name and does not fail. The
sidecar's own fields are not scanned: gp writes `status` and `content_type` from
the response, and a media type such as `text/html` is not a cookie value. When a
checked name turns up, rename it in the fixture. It cannot tell
whether invented content was invented well; that part stays yours. A fixture
you wrote from nothing needs a sidecar too, with all ten keys: its own
`status` and `content_type`, `"schema": 4`, `"body_params": []`,
`"capture_sha256": null`, `"checked_names": []`, `"flagged_names": []`,
`"flagged_reasons": {}`, `"observe_run": null`, and `"redacted_names": 0`. The
null hash declares the file came off no account. The check trusts that
declaration rather than verifying it, and prints on every run how many
fixtures it accepted that way, so the number shows up in review.

### Parsers do not return a confident empty list

The worst bug in a scraper is the one that reports success. A site changes a
container class, the parser finds nothing, the command prints an empty list, and
the user believes they have no orders.

Split the two cases. A missing container is a broken parser and must raise,
naming what it looked for. A container that is present and holds nothing is a
real empty result and returns an empty list:

```python
from graftpunk.exceptions import CommandError


def orders_from(payload: dict) -> list[dict]:
    if "orders" not in payload:
        raise CommandError(
            "No 'orders' key in the response from /api/orders. The site's shape "
            "changed; re-record and check the command."
        )
    return payload["orders"]
```

`{"orders": []}` returns `[]`. `{"error": "..."}` raises and says which key was
missing and where to look.

An HTML parser follows the same rule with the container it searches for: no
`table#orders` on the page raises and names the selector it could not find,
while a `table#orders` with no rows in it returns an empty list.

### The gate

Run all of it before every commit:

```bash
pytest
ruff check .
ruff format --check .
gp plugin check
```

`gp plugin check` lists a missing `tests/fixtures/` (`gp plugin upgrade`
creates it), or one that something blocks (it, or `tests/`, is not a directory
or cannot be read), a `tests/conftest.py` that does not parse, is not valid
UTF-8, cannot be read, or is not a regular file, every `GP-FILL` marker left
in a plugin module or a test module, a first plugin's missing or blocked
`tests/fixtures/<module>/` (`gp plugin upgrade` creates a missing one), a
`FIXTURES_DIR` it cannot read the fixtures directory from (spell FIXTURES_DIR as
gp plugin new writes it: `Path(__file__).parent / "fixtures"` while the
fixtures are the files of `tests/fixtures/` itself, the layout of a project
generated before graftpunk 1.44.0, or `Path(__file__).parent / "fixtures" /
"<module>"` once they are moved into `tests/fixtures/<module>/`), any
plugin module that does not hold exactly one plugin class, and any project wiring the project lacks (`gp
plugin upgrade` adds it; in a suite, `gp plugin upgrade --plugin <name>` adds
that plugin's, creates a member's missing `tests/fixtures/<module>/`, and, when
the shared conftest has gp's check, lists the members in its
`SUITE_MEMBER_FIXTURES`; only the first plugin's, or a bare upgrade, adds a
conftest check that is missing). In a suite
it also reports a `SUITE_MEMBER_FIXTURES` that is not a literal tuple, or holds
an entry `skip` refuses (write it
as a literal tuple of directory names), and a conftest check that
still walks every member's directory (`gp plugin upgrade` scopes it to the
first plugin's fixtures). It reports each alias that is not a literal tuple of
strings, is not a valid plugin name, or collides with a core command, another
of the project's plugins or aliases, or the plugin's own name (rename or remove
the alias). When the project cannot be read at all (for
example, not a plugin project, or a `pyproject.toml` or plugin module that
cannot be read or does not parse), that refusal is the one finding. A fresh
scaffold fails it until its markers are filled in. It passes `ruff check` and
`ruff format --check` as written, so a red ruff run on a fresh scaffold is
something you introduced. Add a type checker.

`gp plugin upgrade` and `gp plugin add-command` write code that needs the
graftpunk you run them with (the conftest's `graftpunk.testing` import, a
stub's `@command(..., endpoint=...)`). When the project's `[project]
dependencies` holds a plain `graftpunk>=` lower bound below that release (as
`major.minor.0`, the bound `gp plugin new` writes), they raise it in the same
write, keeping any extras and environment marker, and print
`pyproject.toml: graftpunk>=<floor> (was >=<old>); reinstall the project`. A
`graftpunk-lite>=` bound counts as the graftpunk requirement: it is raised in
place under its own name, and the line names `graftpunk-lite`. A
requirement that already allows nothing below the floor gets nothing extra.
Any other form that allows a release below the floor (a pin, an upper bound, a
URL, or no graftpunk requirement) is left as it is, and they print a `Next:`
line naming the floor and the requirement as found, and to reinstall. With no
graftpunk requirement, that line says to add `graftpunk[browser]>=<floor>`, the
requirement `gp plugin new` writes, whichever distribution `gp` came from. A
project that requires both `graftpunk` and `graftpunk-lite`, unless every one of
those requirements carries an environment marker, gets none raised, whatever
their bounds, and a `Next:` line that names the requirements and says to keep
`graftpunk`, replacing them with `graftpunk[browser]>=<floor>`. When every one
carries a marker (one for Pyodide and one elsewhere, say), they may never
install together, so they are treated as graftpunk requirements: a `Next:` line
names them when any allows a release below the floor. A project whose
`[project] dependencies` is itself listed in `[project] dynamic` has no array
here to raise or name; they print `Next: this project's dependencies are
dynamic; make sure whatever supplies them requires graftpunk[browser]>=<floor>,
then reinstall.` On graftpunk-lite without its browser stack, each of these
three lines adds that developing a plugin (recording, logging in) needs that
stack, from `uv tool install --force 'graftpunk-lite[browser]'`
(or `pip install 'graftpunk-lite[browser]'`) or by switching to `graftpunk`.

A minimal CI workflow to start from, running the same gate:

```yaml
name: checks

on: [push, pull_request]

jobs:
  checks:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install -e ".[dev]"
      - run: |
          pytest
          ruff check .
          ruff format --check .
          gp plugin check
```

Nothing in CI logs into the site: the tests run against committed fixtures, and
the environment scrubber keeps any stray credential out of them.

### Check the CLI surface you shipped

Command names are the kebab-cased Python names, and whatever that produces is
what gets registered. A generated `api_orders_by_order_id` becomes `gp myshop
api-orders-by-order-id`, which is not a name anybody wants to type. Rename the
method, or pin a name:

```python
from graftpunk.plugins import CommandContext, command


@command(help="One order by id", name="order")
def api_orders_by_order_id(self, ctx: CommandContext, order_id: str) -> dict:
    return ctx.request_json("GET", f"/api/orders/{order_id}")
```

Then look at what you built:

```bash
gp myshop --help
gp myshop orders --help
```

Runs of capitals are not split (`getHTTPStatus` becomes `get-httpstatus`), so
`name=` is the fix there too.

### Before you publish

- [ ] The gate is green: every command in [The gate](#the-gate) passes.
- [ ] `gp myshop --help` lists the commands under the names you meant.
- [ ] `failure` is the site's exact wording, confirmed with a wrong password.
- [ ] `success` or `success_url` is set, and neither matches the login page.
- [ ] No credential, cookie, token, account number, or personal data is in any
      committed file. Grep for the account identifier you logged in with.
- [ ] `tests/captures/` is gitignored and no capture is tracked.
- [ ] Every fixture is invented content in a real structure.
- [ ] Every parser raises on a missing container rather than returning `[]`.
- [ ] The module docstring records the date you verified the plugin against a
      real account, and what turned out to be wrong.

## Reference

The reference descriptions of each subsystem live in
[How graftpunk Works](HOW_IT_WORKS.md):

- [Plugin System](HOW_IT_WORKS.md#plugin-system): plugin types, discovery, configuration, and the `CommandContext` request helpers.
- [Login System](HOW_IT_WORKS.md#login-system): the declarative engine, multi-step and click-only steps, custom login methods, and diagnosing a failed login.
- [Token and CSRF Support](HOW_IT_WORKS.md#token-and-csrf-support): `Token`, `TokenConfig`, extraction sources, injection, and failure modes.
- [Session Management](HOW_IT_WORKS.md#session-management): caching, multi-account sessions, loading, browser header replay, and storage backends.
- [Observability](HOW_IT_WORKS.md#observability): capture modes, the observability context, and where runs are stored.
- [Error Handling for Plugin Authors](HOW_IT_WORKS.md#error-handling-for-plugin-authors): which exception to raise when.
- [Command Groups](HOW_IT_WORKS.md#command-groups): nesting subcommands with `@command` on a class.
- [Core Types Reference](HOW_IT_WORKS.md#core-types-reference): every public type and function in one list.

Also:

- [examples/](../examples/README.md): working YAML and Python plugins you can run.
- [docs/rfcs/2026-07-28-workstation-env.md](rfcs/2026-07-28-workstation-env.md): the workstation env file's design.
- [README](../README.md): what graftpunk is, installation, and the CLI reference.

### For tools that drive gp

A program that runs `gp` and reads what it prints can ask the installed
graftpunk what it is before it does anything else:

```bash
gp version --json
gp version --at-least 1.17.0
gp version --contract info=1 --contract endpoints=1
```

`gp version --json` prints one line:

```json
{"contracts": {"endpoints": 1, "info": 1}, "graftpunk": "1.42.2"}
```

`graftpunk` is the installed version, and `contracts` maps each machine-read
surface a `gp` command prints to the schema version this graftpunk writes:
`endpoints` is `gp observe digest --endpoints-json`, and `info` is
`gp plugin info --json`. Both fields are permanent; fields are added to this
payload and never renamed or removed. `endpoints` is the schema every run is
written at: a run with GraphQL operation rows is written at schema 2, which adds
`operation`, so a reader that accepts it checks the projection's own `schema`.

`--at-least VERSION` exits 0 when the installed graftpunk is at least VERSION
and 1 when it is older, printing nothing either way unless `--json` is also
given. A VERSION it cannot order is refused with exit status 1 and a message.

`--contract SURFACE=N` is repeatable and asks whether this graftpunk writes
SURFACE at exactly schema N. When every one matches it exits 0 and prints
nothing. Otherwise it prints one line per mismatch, naming the side that is
older so the caller knows which one to update, and exits 3:

```text
info: the caller reads schema 2 and this graftpunk writes 1; graftpunk is older than the caller.
info: this graftpunk writes schema 1 and the caller reads 0; the caller is older than graftpunk.
nosuch: this graftpunk serves no surface by that name to a caller; graftpunk is older than the caller, or the caller misspelled the surface.
```

The fixture sidecar is versioned too, but no `gp` command prints it, so
`--contract sidecar=1` exits 3 saying there is no contract to check. A value
that is not `SURFACE=N` is refused with exit status 1.
