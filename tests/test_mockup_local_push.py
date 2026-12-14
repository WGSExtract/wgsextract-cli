"""Real Git pushes to the isolated local review namespace refresh within seconds."""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError

import pytest
from test_mockup_review_server import SCRIPT, git, read, request
from test_mockup_review_server import bare_repo as bare_repo

# Narrow only ReviewRepo.run_local()'s idle 1s trigger poll in the child server
# process so real git post-receive -> refresh.trigger detection stays exercised
# without waiting two full 1-second sleeps per test run.
_SERVE_FAST_LOCAL_POLL = """\
import runpy, sys, threading
from pathlib import Path

script = sys.argv[1]
sys.argv = [script, *sys.argv[2:]]
sys.path[0] = str(Path(script).resolve().parent)
_orig_wait = threading.Event.wait


def _fast_local_wait(self, timeout=None):
    if timeout == 1 and threading.current_thread().name == "local-preview-refresh":
        timeout = 0.02
    return _orig_wait(self, timeout)


threading.Event.wait = _fast_local_wait
runpy.run_path(script, run_name="__main__")
"""


@contextmanager
def _running(tmp_path: Path, *args: str, wait_for_pages: bool = True) -> Iterator[str]:
    log = tmp_path / "server.log"
    with log.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _SERVE_FAST_LOCAL_POLL,
                str(SCRIPT),
                "--port",
                "0",
                *args,
            ],
            stdout=output,
            stderr=output,
        )
        try:
            for _ in range(1000):
                match = re.search(
                    r"on (http://127\.0\.0\.1:\d+/)", log.read_text(encoding="utf-8")
                )
                if match:
                    base = match.group(1).rstrip("/")
                    assert request(base, "/api/health")["ok"]
                    if wait_for_pages and "--repo" in args:
                        try:
                            read(base, "/")
                        except HTTPError:
                            time.sleep(0.01)
                            continue
                    yield base
                    return
                if process.poll() is not None:
                    pytest.fail(log.read_text(encoding="utf-8"))
                time.sleep(0.01)
            pytest.fail("server never became ready: " + log.read_text(encoding="utf-8"))
        finally:
            process.terminate()
            process.wait(timeout=10)


def test_776_local_push_refreshes_without_github_and_retains_deleted_idea_notes(
    tmp_path: Path, bare_repo: Path
) -> None:
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT.parent / "hosting/local_repo.py"),
            "--root",
            str(tmp_path),
        ],
        check=True,
        capture_output=True,
    )
    remote, local_repo = bare_repo.parent / "source", tmp_path / "local.git"
    source = tmp_path / "dev"
    git(
        tmp_path,
        "clone",
        "--depth=1",
        "--branch",
        "mockups/x",
        remote.as_uri(),
        str(source),
    )
    git(source, "config", "user.email", "test@example.org")
    git(source, "config", "user.name", "Reviewer")
    with _running(
        tmp_path,
        "--db",
        str(tmp_path / "notes.db"),
        "--repo",
        str(bare_repo),
        "--local-repo",
        str(local_repo),
    ) as base:
        git(
            tmp_path,
            "--git-dir",
            str(bare_repo),
            "remote",
            "set-url",
            "origin",
            "http://127.0.0.1:1/unreachable.git",
        )
        git(source, "checkout", "-b", "work/draft")
        (source / "gui/mockups/index.html").write_text(
            "Local-only unpushed change", encoding="utf-8"
        )
        git(source, "add", ".")
        git(source, "commit", "-m", "unpublished idea")
        subprocess.run(
            ["git", "-C", str(source), "push", str(local_repo), "HEAD:x"],
            check=True,
            capture_output=True,
        )
        for _ in range(500):
            try:
                if "Local-only unpushed change" in read(base, "/local/x/"):
                    break
            except HTTPError:
                pass
            time.sleep(0.01)
        assert "Local-only unpushed change" in read(base, "/local/x/")
        assert "Idea X" in read(base, "/preview/x/")
        assert '"local_push": true' in read(base, "/local/x/shared/version.js")
        assert '"hosted": true' in read(base, "/local/x/shared/version.js")
        request(
            base,
            "/api/feedback/index?idea=local/x",
            {
                "op": "add",
                "note": {"id": "nlocalpush", "author": "Randy", "text": "Local review"},
            },
        )
        assert (
            request(base, "/api/notes?idea=local/x")["notes"][0]["url"]
            == "/local/x/index.html"
        )
        git(remote, "checkout", "main")
        (remote / "gui/mockups/index.html").write_text(
            "Refreshed GitHub main", encoding="utf-8"
        )
        git(remote, "add", ".")
        git(remote, "commit", "-m", "GitHub refresh")
        git(
            tmp_path,
            "--git-dir",
            str(bare_repo),
            "remote",
            "set-url",
            "origin",
            str(remote),
        )
        assert request(base, "/api/refresh", {})["queued"]
        for _ in range(500):
            if "Refreshed GitHub main" in read(base, "/"):
                break
            time.sleep(0.01)
        assert "Refreshed GitHub main" in read(base, "/")
        assert "Local-only unpushed change" in read(base, "/local/x/")
        assert "Idea X" in read(base, "/preview/x/")
        subprocess.run(
            ["git", "-C", str(source), "push", str(local_repo), ":x"],
            check=True,
            capture_output=True,
        )
        for _ in range(500):
            try:
                read(base, "/local/x/")
            except HTTPError as error:
                if error.code == 404:
                    break
            time.sleep(0.01)
        with pytest.raises(HTTPError) as missing:
            read(base, "/local/x/")
        assert missing.value.code == 404
        note = request(base, "/api/notes?idea=local/x")["notes"][0]
        assert note["text"] == "Local review"
        assert "url" not in note
        exported = next(
            p for p in request(base, "/api/export")["pages"] if p["idea"] == "local/x"
        )
        assert "url" not in exported
