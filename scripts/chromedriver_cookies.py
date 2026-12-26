#!/usr/bin/env python3
"""Does a session captured through ChromeDriver send the cookies Chrome sends?

Starts one headless Chrome through ChromeDriver against two local servers
(127.0.0.1 and [::1]), has ``app.site.localhost`` set a cookie with no ``Domain``
and one with ``Domain=site.localhost``, and has ``[::1]`` set one, and prints how
``driver.get_cookies()`` reports each. It stores those reports as a selenium login
does (``graftpunk.cookies.cookie_from_browser``) and compares, for each host, the
cookies the stored session would send with the ones Chrome sent. Requests go to
this machine only, and Chrome runs on a temporary profile.

Usage: python scripts/chromedriver_cookies.py [--chromedriver PATH]

Without ``--chromedriver``, webdriver-manager finds or downloads the ChromeDriver
of the installed Chrome, as the selenium backend does.
Exit 0 when every host gets the same cookies from both, 1 when one does not, and
2 on a usage error or when Chrome does not start.
"""

from __future__ import annotations

import argparse
import socket
import sys
import tempfile
import threading
from collections.abc import Iterable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import requests

from graftpunk.cookies import BrowserCookieSession, cookie_from_browser

APP = "app.site.localhost"
HOSTS = (APP, "other.site.localhost", "sub.app.site.localhost", "site.localhost", "[::1]")
_SETS = {
    APP: ("host=1; Path=/", "dom=1; Path=/; Domain=site.localhost"),
    "[::1]": ("six=1; Path=/",),
}


def names(cookie_header: str | None) -> tuple[str, ...]:
    """The cookie names of a ``Cookie`` header, sorted."""
    pairs = (cookie_header or "").split(";")
    return tuple(sorted(pair.partition("=")[0].strip() for pair in pairs if pair.strip()))


def session_sends(reported: Iterable[Mapping[str, Any]], url: str) -> tuple[str, ...]:
    """The names of the cookies a session holding the *reported* ones sends to *url*."""
    session = BrowserCookieSession()
    for record in reported:
        session.cookies.set_cookie(cookie_from_browser(record))
    return names(session.prepare_request(requests.Request("GET", url)).headers.get("Cookie"))


def differences(
    chrome: Mapping[str, tuple[str, ...]], reported: Iterable[Mapping[str, Any]], port: int
) -> list[str]:
    """One line for each host of *chrome*, which maps a host to the cookie names
    Chrome sent it, that the stored session sends other cookies to."""
    reported = list(reported)
    found = []
    for host, sent in chrome.items():
        ours = session_sends(reported, f"http://{host}:{port}/")
        if ours != sent:
            found.append(f"{host}: Chrome sent {list(sent)}, the session sends {list(ours)}")
    return found


class _SixServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def _serve(received: dict[str, tuple[str, ...]]) -> tuple[list[ThreadingHTTPServer], int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            host = (self.headers.get("Host") or "").rpartition(":")[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            if self.path == "/set":
                for cookie in _SETS[host]:
                    self.send_header("Set-Cookie", cookie)
            elif self.path == "/":
                received[host] = names(self.headers.get("Cookie"))
            self.end_headers()
            self.wfile.write(b"<p>ok</p>")

        def log_message(self, *_args: object) -> None:
            pass

    four = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = four.server_address[1]
    servers = [four, _SixServer(("::1", port), Handler)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    return servers, port


def _driver_path() -> str:
    import webdriver_manager.chrome

    from graftpunk.chrome import chromedriver_version

    manager = webdriver_manager.chrome.ChromeDriverManager(driver_version=chromedriver_version())
    return manager.install()


def measure(driver_path: str) -> int:
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service

    options = webdriver.ChromeOptions()
    # A fresh profile asks macOS for a Keychain item without the mock one.
    for argument in ("--headless=new", "--use-mock-keychain", "--password-store=basic"):
        options.add_argument(argument)
    received: dict[str, tuple[str, ...]] = {}
    servers, port = _serve(received)
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
            options.add_argument(f"--user-data-dir={profile}")
            driver = webdriver.Chrome(service=Service(driver_path), options=options)
            try:
                chrome = driver.capabilities["browserVersion"]
                chromedriver = driver.capabilities["chrome"]["chromedriverVersion"].split(" ")[0]
                print(f"Chrome {chrome}, ChromeDriver {chromedriver}")
                reported = []
                for host in _SETS:
                    driver.get(f"http://{host}:{port}/set")
                    reported += driver.get_cookies()
                for host in HOSTS:
                    driver.get(f"http://{host}:{port}/")
            finally:
                driver.quit()
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    for cookie in reported:
        print(f"reported: {cookie['name']} domain={cookie['domain']!r}")
    for host in HOSTS:
        print(f"Chrome sent {host}: {list(received[host])}")
    found = differences(received, reported, port)
    print("\n".join(found) or "the stored session sends the same cookies to every host")
    return 1 if found else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--chromedriver", metavar="PATH", help="the ChromeDriver to run")
    arguments = parser.parse_args(argv)
    from selenium.common.exceptions import WebDriverException

    try:
        return measure(arguments.chromedriver or _driver_path())
    except WebDriverException as exc:
        print(f"Chrome did not start: {exc.msg}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
