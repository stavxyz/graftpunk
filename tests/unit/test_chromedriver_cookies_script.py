"""scripts/chromedriver_cookies.py's comparison, with no browser."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "chromedriver_cookies.py"


@pytest.fixture(scope="module")
def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("chromedriver_cookies", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _reported(domain_of_dom: str) -> list[dict[str, object]]:
    """The three cookies as ChromeDriver 158 reported them from Chrome 159 on
    2026-12-26, with *domain_of_dom* for the one set with a ``Domain``."""
    domains = {"host": "app.site.localhost", "dom": domain_of_dom, "six": "[::1]"}
    return [
        {"name": name, "value": "1", "domain": domain, "path": "/", "secure": False}
        for name, domain in domains.items()
    ]


# What Chrome 159 sent in the same run.
_CHROME_SENT = {
    "app.site.localhost": ("dom", "host"),
    "other.site.localhost": ("dom",),
    "sub.app.site.localhost": ("dom",),
    "site.localhost": ("dom",),
    "[::1]": ("six",),
}


def test_the_measured_reports_give_a_session_that_sends_what_chrome_sent(script) -> None:
    assert script.differences(_CHROME_SENT, _reported(".site.localhost"), 8000) == []


def test_a_domain_cookie_reported_without_its_dot_is_a_difference(script) -> None:
    found = script.differences(_CHROME_SENT, _reported("site.localhost"), 8000)
    assert [line.partition(":")[0] for line in found] == [
        "app.site.localhost",
        "other.site.localhost",
        "sub.app.site.localhost",
    ]
    assert found[1].endswith("Chrome sent ['dom'], the session sends []")


@pytest.mark.parametrize("absent", ["host", "dom", "six"])
def test_a_cookie_chrome_did_not_store_is_missing(script, absent: str) -> None:
    reported = _reported(".site.localhost")
    assert script.missing(reported) == []
    assert script.missing([r for r in reported if r["name"] != absent]) == [absent]


def test_a_run_that_fails_is_no_difference(script, monkeypatch, capsys) -> None:
    def refuse(_path: str) -> int:
        raise OSError("no ::1 on this machine\nmore")

    monkeypatch.setattr(script, "measure", refuse)
    assert script.main(["--chromedriver", "x"]) == 2
    assert capsys.readouterr().err == "not measured: OSError: no ::1 on this machine\n"


@pytest.mark.parametrize(("header", "names"), [("b=1; a=x=y", ("a", "b")), ("", ()), (None, ())])
def test_the_names_of_a_cookie_header(script, header, names) -> None:
    assert script.names(header) == names
