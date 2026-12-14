"""Hosted markers and browser API outages must never redirect notes to localStorage."""

import importlib.util
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest
from test_mockup_review_server import SCRIPT, git, read
from test_mockup_review_server import bare_repo as bare_repo


@cache
def _load_serve_module() -> Any:
    saved_sys_path = list(sys.path)
    try:
        sys.path.insert(0, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location(
            "_wgse_mockup_serve_hosted_test", SCRIPT
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = saved_sys_path


@contextmanager
def _running_in_process(tmp_path: Path, bare_repo: Path) -> Iterator[str]:
    serve = _load_serve_module()
    prev_db = serve.DB
    prev_repo = serve.REPO
    prev_feedback = serve.FEEDBACK
    prev_handler_repo = serve.Handler.repository
    prev_allow_hosts = serve.Handler.allow_hosts
    repo: Any = None
    server: Any = None
    thread: threading.Thread | None = None
    try:
        db = serve.ReviewDB(tmp_path / "notes.db")
        feedback = tmp_path / "feedback"
        feedback.mkdir(exist_ok=True)
        repo = serve.ReviewRepo(bare_repo, tmp_path / "cache", 300.0)
        server = serve.listen("127.0.0.1", 0)
        serve.DB = db
        serve.REPO = repo
        serve.FEEDBACK = feedback
        serve.Handler.repository = repo
        serve.Handler.allow_hosts = set()
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        deadline = time.monotonic() + 10.0
        while True:
            try:
                read(base, "/")
                break
            except HTTPError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)
        yield base
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        if repo is not None:
            repo.stop.set()
            repo.wake.set()
            repo.thread.join(timeout=5)
        serve.DB = prev_db
        serve.REPO = prev_repo
        serve.FEEDBACK = prev_feedback
        serve.Handler.repository = prev_handler_repo
        serve.Handler.allow_hosts = prev_allow_hosts


def test_776_hosted_pages_and_versions_mark_shared_storage(
    tmp_path: Path, bare_repo: Path
) -> None:
    source = bare_repo.parent / "source"
    git(source, "checkout", "main")
    (source / "gui/mockups/index.html").write_text(
        "<!DOCTYPE html><HTML><HEAD><TITLE>Main</TITLE></HEAD><BODY>Main</BODY></HTML>",
        encoding="utf-8",
    )
    git(source, "add", ".")
    git(source, "commit", "-m", "uppercase head must retain standards mode")
    with _running_in_process(tmp_path, bare_repo) as base:
        for prefix in ("", "/preview/x"):
            assert 'name="wgsm-review-server" content="hosted"' in read(
                base, prefix + "/"
            )
            assert '"hosted": true' in read(base, prefix + "/shared/version.js")
        assert read(base, "/").startswith("<!DOCTYPE html>")


def test_776_api_outage_does_not_write_browser_notes() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the mockup browser storage regressions")
    subprocess.run(
        [node, str(SCRIPT.parents[2] / "tests/mockup_store_checks.cjs")],
        check=True,
        capture_output=True,
        timeout=90,
    )
