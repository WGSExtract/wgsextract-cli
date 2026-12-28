"""Issue #776: notes across ideas survive restarts and round-trip together."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "gui/mockups/serve.py"


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _ensure_bare_repo_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "mockup-bare-repo")
    template = cache_dir / "template-v1"
    complete = template / "complete"
    if complete.is_file():
        return template
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(template) + ".lock"):
        if complete.is_file():
            return template
        staging = cache_dir / f"template-v1.{os.getpid()}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            source = staging / "source"
            source.mkdir()
            git(source, "init", "-b", "main")
            git(source, "config", "user.email", "test@example.org")
            git(source, "config", "user.name", "Reviewer")
            mockups = source / "gui/mockups"
            mockups.mkdir(parents=True)
            (mockups / "index.html").write_text(
                '<body data-page-id="index">Main idea</body>', encoding="utf-8"
            )
            (mockups / "serve.py").write_text("never execute this", encoding="utf-8")
            (mockups / "leak.txt").symlink_to("/etc/passwd")
            git(source, "add", ".")
            git(source, "commit", "-m", "main")
            git(source, "checkout", "-b", "mockups/x")
            (mockups / "index.html").write_text(
                '<body data-page-id="index">Idea X</body>', encoding="utf-8"
            )
            (mockups / "review.html").write_text(
                '<body data-page-id="custom-page">Custom</body>', encoding="utf-8"
            )
            (mockups / "shared/data/igv").mkdir(parents=True)
            (mockups / "shared/data/igv/demo.cram").write_text(
                "CRAM demo", encoding="utf-8"
            )
            (mockups / "shared/data/igv/genes.bed").write_text(
                "chr1\t0\t10\tGENE", encoding="utf-8"
            )
            git(source, "add", ".")
            git(source, "commit", "-m", "idea")
            bare = staging / "repo.git"
            git(staging, "clone", "--bare", str(source), str(bare))
            (staging / "complete").touch()
            if template.exists():
                shutil.rmtree(template)
            staging.rename(template)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return template


@pytest.fixture
def bare_repo(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    template = _ensure_bare_repo_template(tmp_path_factory)
    source = tmp_path / "source"
    bare = tmp_path / "repo.git"
    shutil.copytree(template / "source", source, symlinks=True)
    shutil.copytree(template / "repo.git", bare, symlinks=True)
    git(tmp_path, "--git-dir", str(bare), "remote", "set-url", "origin", str(source))
    return bare


@pytest.fixture
def offline_remote() -> Iterator[tuple[str, threading.Event]]:
    failed = threading.Event()

    class Unavailable(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)
            failed.set()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Unavailable)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/unreachable.git", failed
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@contextmanager
def running(tmp_path: Path, *args: str, wait_for_pages: bool = True) -> Iterator[str]:
    log = tmp_path / "server.log"
    with log.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--port", "0", *args],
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


def request(
    base: str, path: str, body: Any = None, headers: dict[str, str] | None = None
) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = Request(
        base + path,
        data=data,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    with urlopen(req, timeout=10) as response:
        return json.load(response)


def read(base: str, path: str) -> str:
    with urlopen(base + path, timeout=10) as response:
        text: str = response.read().decode()
        return text


def test_776_shared_notes_roundtrip_and_restart(
    tmp_path: Path, bare_repo: Path
) -> None:
    db = tmp_path / "notes.db"
    args = ("--db", str(db), "--repo", str(bare_repo))
    with running(tmp_path, *args) as base:
        assert "Main idea" in read(base, "/")
        assert "Idea X" in read(base, "/preview/x/")
        assert "mockups/x" in read(base, "/preview/")
        assert "All notes" in read(base, "/notes.html")
        # The genome viewer's demo files are served like they're published
        assert read(base, "/preview/x/shared/data/igv/demo.cram") == "CRAM demo"
        assert "GENE" in read(base, "/preview/x/shared/data/igv/genes.bed")
        for path in ("/serve.py", "/preview/x/serve.py", "/preview/x/leak.txt"):
            with pytest.raises(HTTPError) as error:
                read(base, path)
            assert error.value.code == 404
        for idea in ("main", "mockups/x"):
            path = "/api/feedback/index?idea=" + idea
            doc = request(
                base,
                path,
                {
                    "op": "add",
                    "note": {"id": "nshared", "author": "Randy", "text": idea},
                },
            )
            assert doc["notes"]["nshared"]["text"] == idea
            request(
                base,
                path,
                {
                    "op": "reply",
                    "id": "nshared",
                    "reply": {"id": "rshared", "author": "Mac", "text": "Agreed"},
                },
            )
            request(base, path, {"op": "status", "id": "nshared", "status": "resolved"})
        custom = "/api/feedback/custom-page?idea=mockups/x"
        request(
            base,
            custom,
            {
                "op": "add",
                "note": {"id": "ncustom", "author": "Mac", "text": "Custom page"},
            },
        )
        assert (
            request(base, "/api/notes?page=custom-page")["notes"][0]["url"]
            == "/preview/x/review.html"
        )
        request(base, custom, {"op": "delete", "id": "ncustom"})
        notes = request(base, "/api/notes")["notes"]
        assert {(n["idea"], n["text"], n["status"]) for n in notes} == {
            ("main", "main", "resolved"),
            ("mockups/x", "mockups/x", "resolved"),
        }
        assert all(n["replies"][0]["text"] == "Agreed" for n in notes)
        assert (
            len(
                request(
                    base,
                    "/api/notes?idea=mockups/x&author=Randy&status=resolved&page=index",
                )["notes"]
            )
            == 1
        )
        assert request(base, "/api/notes?status=open")["notes"] == []
        exported = request(base, "/api/export")
        assert exported["about"]
        request(base, "/api/import", exported)
        request(base, "/api/import", exported)
        assert request(base, "/api/export") == exported
        with pytest.raises(HTTPError) as error:
            request(
                base,
                "/api/import",
                {"pages": [{"idea": "main", "page": "../escape", "notes": {}}]},
            )
        assert error.value.code == 400
        with pytest.raises(HTTPError) as error:
            request(
                base, "/api/import", exported, {"Origin": "http://attacker.example"}
            )
        assert error.value.code == 403
        with pytest.raises(HTTPError) as error:
            request(base, "/api/health", headers={"Host": "attacker.example"})
        assert error.value.code == 403
    with running(tmp_path, *args) as base:
        assert request(base, "/api/export") == exported
    dest = tmp_path / "export"
    subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--export-feedback", str(dest)],
        check=True,
        capture_output=True,
    )
    assert (
        json.loads((dest / "index.json").read_text(encoding="utf-8"))["notes"][
            "nshared"
        ]["text"]
        == "main"
    )
    assert (
        json.loads(
            next((dest / "preview").glob("x-*/index.json")).read_text(encoding="utf-8")
        )["notes"]["nshared"]["text"]
        == "mockups/x"
    )
    imported_db = tmp_path / "imported.db"
    for _ in range(2):
        subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--db",
                str(imported_db),
                "--import-feedback",
                str(dest),
            ],
            check=True,
            capture_output=True,
        )
    with running(tmp_path, "--db", str(imported_db)) as base:
        notes = request(base, "/api/notes")["notes"]
        assert len(notes) == 1
        assert len(notes[0]["replies"]) == 1


def test_776_refreshes_main_and_removes_deleted_ideas(
    tmp_path: Path, bare_repo: Path
) -> None:
    source = bare_repo.parent / "source"
    with running(
        tmp_path,
        "--db",
        str(tmp_path / "notes.db"),
        "--repo",
        str(bare_repo),
        "--refresh-minutes",
        "0.001",
    ) as base:
        request(
            base,
            "/api/feedback/index?idea=mockups/x",
            {
                "op": "add",
                "note": {
                    "id": "nremoved",
                    "author": "Randy",
                    "text": "Keep this review",
                },
            },
        )
        git(source, "checkout", "main")
        (source / "gui/mockups/index.html").write_text("Updated main", encoding="utf-8")
        git(source, "add", ".")
        git(source, "commit", "-m", "update")
        git(source, "branch", "-D", "mockups/x")
        for _ in range(500):
            if "Updated main" in read(base, "/") and "mockups/x" not in read(
                base, "/preview/"
            ):
                break
            time.sleep(0.01)
        assert "Updated main" in read(base, "/")
        with pytest.raises(HTTPError) as error:
            read(base, "/preview/x/")
        assert error.value.code == 404
        note = request(base, "/api/notes?idea=mockups/x")["notes"][0]
        assert note["text"] == "Keep this review"
        assert "url" not in note
        exported = next(
            p for p in request(base, "/api/export")["pages"] if p["idea"] == "mockups/x"
        )
        assert "url" not in exported


def test_776_colliding_slugs_and_preview_main_never_exchange_notes(
    tmp_path: Path, bare_repo: Path
) -> None:
    source = bare_repo.parent / "source"
    for branch in ("mockups/foo_", "mockups/foo"):
        git(source, "checkout", "-b", branch, "main")
        (source / "gui/mockups/index.html").write_text(branch, encoding="utf-8")
        shared = source / "gui/mockups/shared/data/jobs.js"
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_text(branch + " application asset", encoding="utf-8")
        git(source, "add", ".")
        git(source, "commit", "-m", branch)
    git(source, "branch", "mockups/main", "main")
    with running(
        tmp_path,
        "--db",
        str(tmp_path / "notes.db"),
        "--repo",
        str(bare_repo),
        "--refresh-minutes",
        "0.001",
    ) as base:
        assert "Main idea" in read(base, "/")
        assert "Main idea" in read(base, "/preview/main/")
        assert '"branch": "mockups/main"' in read(
            base, "/preview/main/shared/version.js"
        )
        for idea in ("main", "mockups/foo_", "mockups/foo", "mockups/main"):
            request(
                base,
                "/api/feedback/index?idea=" + idea,
                {
                    "op": "add",
                    "note": {"id": "ncollision", "author": "Randy", "text": idea},
                },
            )
        git(source, "checkout", "mockups/foo_")
        (source / "gui/mockups/index.html").write_text("Updated Foo", encoding="utf-8")
        git(source, "add", ".")
        with pytest.MonkeyPatch.context() as later:
            # Newer than every branch tip, without waiting out git's 1 s clock.
            later.setenv("GIT_COMMITTER_DATE", f"@{int(time.time()) + 60} +0000")
            git(source, "commit", "-m", "ordinary push reorders colliding previews")
        for _ in range(500):
            if "Updated Foo" in read(base, "/preview/foo/"):
                break
            time.sleep(0.01)
        assert "Updated Foo" in read(base, "/preview/foo/")
        assert (
            read(base, "/preview/foo/shared/data/jobs.js")
            == "mockups/foo_ application asset"
        )
        assert (
            read(base, "/preview/foo-2/shared/data/jobs.js")
            == "mockups/foo application asset"
        )
        notes = request(base, "/api/notes")["notes"]
        assert len(notes) == 4
        assert all(n["text"] == n["idea"] for n in notes)
        urls = {n["idea"]: n["url"] for n in notes}
        assert urls["main"] == "/index.html"
        assert urls["mockups/main"] == "/preview/main/index.html"
        assert urls["mockups/foo_"] == "/preview/foo/index.html"
        assert urls["mockups/foo"] == "/preview/foo-2/index.html"


def test_776_online_backup_can_restore_notes(tmp_path: Path) -> None:
    db = tmp_path / "notes.db"
    backups = tmp_path / "backups"
    backups.mkdir()
    for day in range(1, 16):
        (backups / f"notes-200001{day:02d}.db").write_text("old", encoding="utf-8")
    with running(tmp_path, "--db", str(db)) as base:
        request(
            base,
            "/api/feedback/index",
            {
                "op": "add",
                "note": {
                    "id": "nbackup",
                    "author": "Randy",
                    "text": "Survives restore",
                },
            },
        )
        subprocess.run(
            [
                sys.executable,
                str(SCRIPT.parent / "hosting/backup.py"),
                "--root",
                str(tmp_path),
            ],
            check=True,
            capture_output=True,
        )
    paths = sorted(backups.glob("notes-*.db"))
    assert len(paths) == 14
    assert not (backups / "notes-20000101.db").exists()
    with running(tmp_path, "--db", str(paths[-1])) as base:
        assert request(base, "/api/notes")["notes"][0]["text"] == "Survives restore"


@pytest.mark.parametrize("cache", ["manifest", "scan", "empty"])
def test_776_offline_start_keeps_notes_available_and_retries(
    tmp_path: Path,
    bare_repo: Path,
    cache: str,
    offline_remote: tuple[str, threading.Event],
) -> None:
    """Issue #1037: recovery must not depend on OS TCP-refusal timing."""
    remote_url, failed = offline_remote
    db_args = ("--db", str(tmp_path / "notes.db"))
    args = (*db_args, "--repo", str(bare_repo), "--refresh-minutes", "0.001")
    source = bare_repo.parent / "source"
    with running(tmp_path, *(db_args if cache == "empty" else args)) as base:
        request(
            base,
            "/api/feedback/index",
            {
                "op": "add",
                "note": {
                    "id": "noffline",
                    "author": "Randy",
                    "text": "Available offline",
                },
            },
        )
        if cache != "empty":
            git(source, "checkout", "main")
            (source / "gui/mockups/index.html").write_text(
                "Newest cached main", encoding="utf-8"
            )
            git(source, "add", ".")
            git(source, "commit", "-m", "newest main")
            for _ in range(500):
                if "Newest cached main" in read(base, "/"):
                    break
                time.sleep(0.01)
            assert "Newest cached main" in read(base, "/")
    if cache == "scan":
        (tmp_path / "cache/current.json").unlink()
    git(
        tmp_path,
        "--git-dir",
        str(bare_repo),
        "remote",
        "set-url",
        "origin",
        remote_url,
    )
    with running(tmp_path, *args, wait_for_pages=False) as base:
        # Only that the attempt happens at all, never how fast. A fresh server
        # subprocess plus its first git fetch has overrun ten seconds on a loaded
        # four-worker Windows shard; the server itself allows a git child 120s.
        assert failed.wait(timeout=90), "server never attempted the offline fetch"
        assert request(base, "/api/notes")["notes"][0]["text"] == "Available offline"
        assert "All notes" in read(base, "/notes.html")
        if cache != "empty":
            assert "Newest cached main" in read(base, "/")
            assert "Idea X" in read(base, "/preview/x/")
        else:
            assert read(base, "/shared/boot.js")
            with pytest.raises(HTTPError) as error:
                read(base, "/")
            assert error.value.code == 404
        git(source, "checkout", "main")
        (source / "gui/mockups/index.html").write_text(
            "Recovered online", encoding="utf-8"
        )
        git(source, "add", ".")
        git(source, "commit", "-m", "network restored")
        git(
            tmp_path,
            "--git-dir",
            str(bare_repo),
            "remote",
            "set-url",
            "origin",
            str(source),
        )
        for _ in range(500):
            try:
                if "Recovered online" in read(base, "/"):
                    break
            except HTTPError:
                pass
            time.sleep(0.01)
        assert "Recovered online" in read(base, "/")
        assert request(base, "/api/notes")["notes"][0]["text"] == "Available offline"


def test_776_file_mode_still_writes_repo_feedback(tmp_path: Path) -> None:
    feedback = tmp_path / "feedback"
    with running(tmp_path, "--feedback-dir", str(feedback)) as base:
        request(
            base,
            "/api/feedback/index",
            {
                "op": "add",
                "note": {"id": "nfile", "author": "Randy", "text": "File mode"},
            },
        )
    saved = json.loads((feedback / "index.json").read_text(encoding="utf-8"))
    assert saved["notes"]["nfile"]["text"] == "File mode"
    assert saved["about"]
    with running(tmp_path, "--feedback-dir", str(feedback)) as base:
        assert request(base, "/api/feedback/index")["notes"] == saved["notes"]


def test_776_public_peer_gets_403_even_with_forwarded_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    from review_http import ReviewFiles

    class PublicPeerServer(ThreadingHTTPServer):
        def get_request(self) -> Any:
            sock, (_, port) = super().get_request()
            return sock, ("8.8.8.8", port)

    server = PublicPeerServer(("127.0.0.1", 0), ReviewFiles)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    try:
        with pytest.raises(HTTPError) as error:
            request(
                f"http://127.0.0.1:{server.server_port}",
                "/api/health",
                headers={"X-Forwarded-For": "127.0.0.1"},
            )
        assert error.value.code == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize(
    ("address", "allowed"),
    [
        ("10.0.0.1", True),
        ("172.16.0.1", True),
        ("192.168.1.1", True),
        ("100.102.38.43", True),
        ("127.0.0.1", True),
        ("::1", True),
        ("fd7a:115c:a1e0::1", True),
        ("::ffff:10.0.0.1", True),
        ("8.8.8.8", False),
        ("169.254.1.1", False),
        ("100.128.0.1", False),
        ("2001:4860:4860::8888", False),
        ("not-an-address", False),
    ],
)
def test_776_private_network_boundary(
    monkeypatch: pytest.MonkeyPatch,
    address: str,
    allowed: bool,
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    from review_access import allowed_client

    assert allowed_client(address) is allowed


def test_3161_failed_feedback_publish_removes_staging(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import serve

    monkeypatch.setattr(serve, "DB", None)
    monkeypatch.setattr(serve, "FEEDBACK", tmp_path)
    (tmp_path / "index.json").mkdir()
    with pytest.raises(OSError):
        serve.save("index", {"page": "index", "notes": {}})
    assert list(tmp_path.iterdir()) == [tmp_path / "index.json"]


def test_3161_preview_index_is_published_atomically(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    from review_repo import ReviewRepo

    repo = ReviewRepo.__new__(ReviewRepo)
    repo.cache = tmp_path
    repo.publish_lock = threading.Lock()
    repo.roots = {}
    repo.branches = {}
    repo.previous = set()
    index = tmp_path / "preview-index.html"
    index.write_text("old complete index")
    write = Path.write_text
    observed = []

    def observe(path, text, *args, **kwargs):
        if path.name.startswith("preview-index"):
            with path.open("w") as handle:
                observed.append(index.read_text())
                handle.write(text)
            return len(text)
        return write(path, text, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", observe)
    repo.publish({}, {}, local=False)
    assert observed == ["old complete index"]
    assert index.read_text() != "old complete index"
