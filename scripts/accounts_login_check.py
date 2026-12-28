#!/usr/bin/env python3
"""Do named accounts sign in to the right account, in the Chrome installed here?

Serves a sign-in page on 127.0.0.1 that knows two made-up accounts and answers which
one a session belongs to. With a temporary HOME and config directory it writes a
plugin and an accounts file (one password as text, one as a ``$(...)`` command), then
signs in to ``store1`` with ``gp mysite login --as store1`` and to ``store2`` with
``graftpunk.login_account("mysite", "store2")``. It checks that:

- each saved session is its own account's;
- a page that shows a check for bots in place of the form raises
  ``LoginInterruptedError`` with the reason ``bot_check``;
- a password the page refuses raises ``LoginRefusedError`` and leaves the session
  saved before as it was;
- an account without a password stops ``gp`` with exit status 2, before a browser;
- no password is in anything the logins printed or logged, at gp's ``-vv`` too;
- every Chrome it started has ended.

No site is contacted, and nothing outside the temporary directory is written; Chrome's
own temporary profiles are in it too. Chrome starts once for each of the four logins that
get that far, with ``--use-mock-keychain --password-store=basic``. Run it after a
change to how a login finds its credentials, runs, or saves its session.

Usage: uv run python scripts/accounts_login_check.py [--headful]
Exit 0 when every check is kept, 1 when one is not.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ACCOUNTS = {
    "store1": ("alice@example.com", "one & only pass"),
    "store2": ("bob@example.com", "second+pass%two"),
}
REFUSED_PASSWORD = "never+the pass"  # noqa: S105 (made up, like the two above)
FAILURE = "Your email or password was incorrect."
BOT_CHECK = "One more check is required"
# Each password also as a form body and a URL spell it.
SPELLINGS = {
    spelling
    for password in (*(password for _, password in ACCOUNTS.values()), REFUSED_PASSWORD)
    for spelling in (password, urllib.parse.quote(password), urllib.parse.quote_plus(password))
}
LOGINS = 4
CHILD_TIMEOUT = 120
SWITCHES = ("--use-mock-keychain", "--password-store=basic")

PLUGIN = """
from graftpunk.plugins import CommandContext, LoginConfig, LoginStep, SitePlugin, command


class MySite(SitePlugin):
    site_name = "mysite"
    session_name = "mysite"
    base_url = "{origin}"
    backend = "nodriver"
    login_config = LoginConfig(
        steps=[LoginStep(fields={{"username": "#user", "password": "#pass"}}, submit="#go")],
        url="/login",
        failure="{failure}",
        success="#account",
        bot_check="{bot_check}",
        timeout=20.0,
        settle=0.2,
    )

    @command(help="Which account the session belongs to")
    def whoami(self, ctx: CommandContext) -> dict:
        return ctx.request_json("GET", "/whoami")
"""

# What a program does with the call: log the error, its chain included, and go on.
PROGRAM_LOGIN = """
import json, sys, traceback
from graftpunk import LoginError, LoginInterruptedError, login_account
try:
    result = {"returned": login_account("mysite", sys.argv[1], headless=sys.argv[2] == "headless")}
except LoginError as exc:
    traceback.print_exc()
    result = {"raised": type(exc).__name__}
    if isinstance(exc, LoginInterruptedError):
        result["reason"] = exc.reason
print(json.dumps(result))
"""
PROGRAM_WHOAMI = """
import json, sys
from graftpunk import GraftpunkClient
with GraftpunkClient("mysite", session=sys.argv[1]) as client:
    print(json.dumps(client.whoami().data))
"""


class Site(BaseHTTPRequestHandler):
    """``/login`` takes the two accounts, and ``/whoami`` answers whose a session is.

    A refused password goes into the URL of the page that says so, as some sites do, so
    that the error, which names the page, has something to hide.
    """

    signed_in: dict[str, str] = {}
    """The account of each ``sid`` cookie given out."""
    checks_for_bots = False
    """Whether the sign-in page shows such a check, in a frame, in place of its form."""

    def _account(self) -> tuple[str, str]:
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get("sid")
        sid = cookie.value if cookie else ""
        return self.signed_in.get(sid, ""), sid

    def _answer(self, status: int, body: str, kind: str = "text/html", **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body.encode())))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self) -> None:
        account, sid = self._account()
        if self.path == "/whoami":
            answer = json.dumps({"account": account, "sid": sid})
            self._answer(200 if account else 401, answer, "application/json")
        elif self.path == "/home" and account:
            self._answer(200, f"<!doctype html><p id=account>{account}</p>")
        elif self.path == "/check":
            self._answer(200, f"<!doctype html><p>{BOT_CHECK}.</p>")
        elif self.checks_for_bots:
            self._answer(200, "<!doctype html><iframe src=/check></iframe>")
        else:
            self._form(FAILURE if "?refused=" in self.path else "")

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        sent = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
        for account, details in ACCOUNTS.items():
            if (sent.get("user"), sent.get("pass")) == details:
                sid = uuid.uuid4().hex
                self.signed_in[sid] = account
                self._answer(303, "", Location="/home", Set_Cookie=f"sid={sid}; Path=/; HttpOnly")
                return
        refused = urllib.parse.quote(sent.get("pass", ""))
        self._answer(303, "", Location=f"/login?refused={refused}")

    def _form(self, said: str) -> None:
        self._answer(
            200,
            f"<!doctype html><p>{said}</p><form method=post action=/login>"
            "<input id=user name=user><input id=pass name=pass type=password>"
            "<button id=go>Sign in</button></form>",
        )

    def log_message(self, format: str, *args: object) -> None:
        """Quiet: the outcome lines are the output."""


class Check:
    """The scratch directory, the processes run in it, and what they printed."""

    def __init__(self, scratch: Path, origin: str, chrome: str, *, headful: bool) -> None:
        self.window = "headful" if headful else "headless"
        self.failed = 0
        self.printed = ""
        self.started = scratch / "chromes"
        self.started.touch()
        config = scratch / "config"
        (config / "plugins").mkdir(parents=True)
        (config / "plugins" / "mysite.py").write_text(
            PLUGIN.format(origin=origin, failure=FAILURE, bot_check=BOT_CHECK), encoding="utf-8"
        )
        self.accounts = config / "accounts.toml"
        self.accounts.touch(mode=0o600)
        self.secret = scratch / "store2_password"
        self.secret.write_text(ACCOUNTS["store2"][1] + "\n", encoding="utf-8")
        # graftpunk has no setting for Chrome's switches.
        launcher = scratch / "chrome"
        launcher.write_text(
            f"#!/bin/sh\necho started >> {shlex.quote(str(self.started))}\n"
            f'exec {shlex.quote(chrome)} {" ".join(SWITCHES)} "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o700)
        self.scratch = scratch
        (scratch / "t").mkdir()
        self.env = {
            **{k: os.environ[k] for k in ("PATH", "LANG", "DISPLAY") if k in os.environ},
            "HOME": str(scratch),
            "TMPDIR": str(scratch / "t"),
            "GRAFTPUNK_CONFIG_DIR": str(config),
            "GRAFTPUNK_BROWSER_EXECUTABLE_PATH": str(launcher),
            # The Chromes other programs left on this machine are not this check's to end.
            "GRAFTPUNK_KEEP_ORPHANED_CHROME": "1",
            "NO_COLOR": "1",
        }

    def write_accounts(self, **passwords: str | None) -> None:
        """Write the accounts file, with *passwords* as the values and None for no line."""
        lines = []
        for account, (username, _) in ACCOUNTS.items():
            lines += [f"[mysite.{account}]", f"username = {json.dumps(username)}"]
            password = passwords[account]
            if password is not None:
                lines.append(f"password = {json.dumps(password)}")
        self.accounts.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run(self, *arguments: str) -> tuple[int, str]:
        """Run this Python with *arguments*, and return its status and the last line
        of its stdout, or of its stderr when it printed nothing there."""
        try:
            done = subprocess.run(  # noqa: S603 (this interpreter, with fixed arguments)
                [sys.executable, *arguments],
                cwd=self.scratch,
                env=self.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=CHILD_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            for stream in (exc.stdout, exc.stderr):
                self.printed += stream.decode() if isinstance(stream, bytes) else stream or ""
            return -1, f"no answer in {CHILD_TIMEOUT} s"
        self.printed += done.stdout + done.stderr
        return done.returncode, (done.stdout.strip() or done.stderr.strip()).split("\n")[-1]

    def gp_login(self, account: str) -> int:
        window = f"--{self.window}"
        arguments = ("-vv", "mysite", "login", "--as", account, window)
        return self.run("-m", "graftpunk.cli.main", *arguments)[0]

    def program(self, code: str, *arguments: str) -> dict[str, str]:
        """The JSON that *code* printed, or how it ended when it printed none."""
        status, out = self.run("-c", code, *arguments)
        try:
            return json.loads(out)
        except ValueError:
            return {"ended": f"status {status}: {out}"}

    def login_account(self, account: str) -> dict[str, str]:
        return self.program(PROGRAM_LOGIN, account, self.window)

    def whoami(self, account: str) -> dict[str, str]:
        return self.program(PROGRAM_WHOAMI, f"mysite@{account}")

    def launched(self) -> int:
        """How many times Chrome was started."""
        return len(self.started.read_text().split())

    def report(self, what: str, kept: bool, found: object = "") -> None:
        self.failed += not kept
        found = str(found)
        for spelling in SPELLINGS:
            found = found.replace(spelling, "(a password)")
        print(f"{'ok  ' if kept else 'FAIL'} {what}" + ("" if kept else f": {found}"), flush=True)


def running_in(scratch: Path) -> list[int]:
    """The processes whose command line names *scratch*: Chrome's name its profile."""
    listed = subprocess.run(
        ["ps", "-ww", "-eo", "pid=,args="],  # noqa: S607
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    )
    return [int(line.split()[0]) for line in listed.stdout.splitlines() if str(scratch) in line]


def end_left_running(scratch: Path) -> int:
    """End what still runs in *scratch* after a few seconds, and return how many that was."""
    deadline = time.monotonic() + 5
    while (left := running_in(scratch)) and time.monotonic() < deadline:
        time.sleep(0.5)
    for pid in left:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    # The directory cannot be removed while a process still writes to it.
    while running_in(scratch) and time.monotonic() < deadline + 10:
        time.sleep(0.2)
    return len(left)


def check(site: Check) -> None:
    store1, store2 = (password for _, password in ACCOUNTS.values())
    from_file = f"$(cat {shlex.quote(str(site.secret))})"

    site.write_accounts(store1=store1, store2=from_file)
    status = site.gp_login("store1")
    site.report("gp signs in to store1", status == 0, f"exit {status}")
    got = site.login_account("store2")
    site.report("login_account signs in to store2", got == {"returned": "mysite@store2"}, got)
    saved = {account: site.whoami(account) for account in ACCOUNTS}
    own = all(saved[account].get("account") == account for account in ACCOUNTS)
    site.report("each session is its own account's", own, saved)

    site.write_accounts(store1=store1, store2=REFUSED_PASSWORD)
    got = site.login_account("store2")
    refused = got == {"raised": "LoginRefusedError"}
    site.report("a wrong password raises LoginRefusedError", refused, got)

    Site.checks_for_bots = True
    got = site.login_account("store2")
    Site.checks_for_bots = False
    named = got == {"raised": "LoginInterruptedError", "reason": "bot_check"}
    site.report("a check for bots in place of the form is named", named, got)

    launched = site.launched()
    printed_before = len(site.printed)
    site.write_accounts(store1=store1, store2=None)
    status = site.gp_login("store2")
    # Without spaces, since gp wraps its message. A usage error exits 2 too.
    said = "".join(site.printed[printed_before:].split())
    named = "Thepasswordof[mysite.store2]" in said and "ismissing" in said
    found = f"exit {status}, and the field was {'' if named else 'not '}named"
    site.report("a missing password is named, and exits 2", status == 2 and named, found)
    more = site.launched() - launched
    site.report("and starts no browser", more == 0, f"{more} started")

    after = site.whoami("store2")
    kept = own and after == saved["store2"]
    site.report("store2's session is as it was saved", kept, f"{saved['store2']}, now {after}")
    shown = sum(spelling in site.printed for spelling in SPELLINGS)
    site.report("no password in any output", shown == 0, f"{shown} spellings found")
    # Without it, the line above would hold for an error that has nothing to hide.
    hidden = "refused=***REDACTED***" in site.printed
    site.report("the refused one was hidden in the error", hidden, "the error does not show it")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--headful", action="store_true", help="show the browser windows")
    headful = parser.parse_args().headful
    from nodriver.core.config import find_chrome_executable

    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # In /tmp and not in TMPDIR, whose path on macOS is so long that the path of Chrome's
    # socket below it would pass the system's limit.
    with tempfile.TemporaryDirectory(prefix="gp-", dir="/tmp") as directory:  # noqa: S108
        scratch = Path(directory).resolve()
        origin = f"http://127.0.0.1:{server.server_port}"
        chrome = str(find_chrome_executable())
        site = Check(scratch, origin, chrome, headful=headful)
        try:
            check(site)
        finally:
            left = end_left_running(scratch)
            server.shutdown()
        ended = left == 0 and site.launched() == LOGINS
        found = f"{site.launched()} started, {left} processes had to be ended"
        site.report(f"one Chrome for each of the {LOGINS} logins, and all have ended", ended, found)
    return 1 if site.failed else 0


if __name__ == "__main__":
    sys.exit(main())
