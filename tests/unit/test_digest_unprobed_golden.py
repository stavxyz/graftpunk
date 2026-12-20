"""A run without logged-out.json renders byte for byte as it did before the probe existed.

Regenerate the golden only when a change is meant to alter the unprobed rendering:
``uv run python -c "from tests.unit.test_digest_unprobed_golden import write_golden as w; w()"``
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

from graftpunk.har.digest import DigestSource, RunDigest, digest
from graftpunk.har.report import render_endpoints_json, render_json, render_markdown
from tests.unit.guide_harness import REPO_ROOT

_GOLDEN = REPO_ROOT / "tests" / "fixtures" / "digest_without_logged_out.json"
_SAMPLE = Path("tests/fixtures/sample.har")


def _renderings(d: RunDigest) -> dict[str, str]:
    return {
        "markdown": render_markdown(d),
        "json": render_json(d),
        "endpoints_json": render_endpoints_json(d),
    }


def outputs() -> dict[str, dict[str, str]]:
    """The three renderings of tests/fixtures/sample.har as a bare HAR and as a run
    directory, with relative paths so the file holds no machine path."""
    start = Path.cwd()
    try:
        os.chdir(REPO_ROOT)
        bare = _renderings(digest(DigestSource.from_har(_SAMPLE)))
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "myshop" / "run-1"
            run_dir.mkdir(parents=True)
            shutil.copy(REPO_ROOT / _SAMPLE, run_dir / "network.har")
            os.chdir(tmp)
            source = DigestSource.from_run_dir(
                Path("myshop/run-1"), session="myshop", run_id="run-1"
            )
            run = _renderings(digest(source))
    finally:
        os.chdir(start)
    return {"bare_har": bare, "run_dir": run}


def write_golden() -> None:
    _GOLDEN.write_text(json.dumps(outputs(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def test_a_run_without_logged_out_renders_as_before() -> None:
    assert outputs() == json.loads(_GOLDEN.read_text(encoding="utf-8"))
