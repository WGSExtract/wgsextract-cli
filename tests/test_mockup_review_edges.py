"""Behaviour regressions from the hosted-review PR feedback."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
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
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest
from test_mockup_review_server import ROOT, SCRIPT, git, read, request

from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock


@cache
def _load_serve_module() -> Any:
    prev_sys_path = list(sys.path)
    mockups_dir = str(ROOT / "gui/mockups")
    if mockups_dir not in sys.path:
        sys.path.insert(0, mockups_dir)
    try:
        spec = importlib.util.spec_from_file_location(
            "_wgse_mockups_serve_edges", SCRIPT
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = prev_sys_path


def _build_bare_repo_template(root: Path) -> None:
    source = root / "source"
    source.mkdir(parents=True)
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
    (mockups / "shared/data/igv/demo.cram").write_text("CRAM demo", encoding="utf-8")
    (mockups / "shared/data/igv/genes.bed").write_text(
        "chr1\t0\t10\tGENE", encoding="utf-8"
    )
    git(source, "add", ".")
    git(source, "commit", "-m", "idea")
    bare = root / "repo.git"
    git(root, "clone", "--bare", str(source), str(bare))


@pytest.fixture
def bare_repo(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_root = shared_basetemp_cache(tmp_path_factory, "mockup-review-edges-repo")
    template = cache_root / "template"
    marker = cache_root / "template.complete"
    if not marker.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(marker) + ".lock"):
            if not marker.is_file():
                staging = cache_root / f"staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                _build_bare_repo_template(staging)
                if template.exists():
                    shutil.rmtree(template)
                staging.replace(template)
                marker.write_text("ok\n", encoding="utf-8")
    source = tmp_path / "source"
    bare = tmp_path / "repo.git"
    shutil.copytree(
        template / "source", source, symlinks=True, copy_function=shutil.copy2
    )
    shutil.copytree(
        template / "repo.git", bare, symlinks=True, copy_function=shutil.copy2
    )
    config_path = bare / "config"
    config_text = config_path.read_text(encoding="utf-8")
    old_url = str(template / "source")
    if old_url in config_text:
        config_path.write_text(
            config_text.replace(old_url, str(source)), encoding="utf-8"
        )
    else:
        git(bare, "remote", "set-url", "origin", str(source))
    return bare


@contextmanager
def _running(tmp_path: Path, *args: str, wait_for_pages: bool = True) -> Iterator[str]:
    """Run the real ``gui/mockups/serve.py:main()`` CLI entrypoint in-process."""
    del tmp_path
    serve = _load_serve_module()
    prev_db = serve.DB
    prev_repo = serve.REPO
    prev_feedback = serve.FEEDBACK
    prev_handler_repo = getattr(serve.Handler, "repository", None)
    prev_allow_hosts = getattr(serve.Handler, "allow_hosts", set())
    prev_listen = serve.listen
    prev_argv = sys.argv

    started = threading.Event()
    captured: dict[str, Any] = {}
    errors: list[BaseException] = []

    def hooked_listen(host: str, port: int | None) -> Any:
        server = prev_listen(host, port)
        orig_serve_forever = server.serve_forever

        def fast_serve_forever(poll_interval: float = 0.01) -> None:
            del poll_interval
            orig_serve_forever(poll_interval=0.01)

        server.serve_forever = fast_serve_forever
        captured["server"] = server
        started.set()
        return server

    def run_main() -> None:
        try:
            serve.main()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            started.set()

    thread: threading.Thread | None = None
    try:
        serve.DB = None
        serve.REPO = None
        serve.Handler.repository = None
        serve.Handler.allow_hosts = set()
        serve.page_paths.cache_clear()
        serve.listen = hooked_listen
        sys.argv = [str(SCRIPT), "--port", "0", *args]
        thread = threading.Thread(target=run_main, daemon=True)
        thread.start()
        assert started.wait(timeout=10.0), "mockup review server failed to start"
        sys.argv = prev_argv
        if errors:
            raise errors[0]
        server = captured["server"]
        base = f"http://127.0.0.1:{int(server.server_address[1])}"
        assert request(base, "/api/health")["ok"]
        if wait_for_pages and serve.REPO is not None:
            deadline = time.monotonic() + 10.0
            while "main" not in serve.REPO.roots:
                if time.monotonic() >= deadline:
                    pytest.fail("mockup review repo snapshot never became ready")
                time.sleep(0.002)
        yield base
    finally:
        test_failed = sys.exc_info()[0] is not None
        sys.argv = prev_argv
        server = captured.get("server")
        if server is not None:
            server.shutdown()
        if thread is not None:
            thread.join(timeout=5)
        repo = serve.REPO
        if repo is not None:
            repo.stop.set()
            repo.wake.set()
            repo.thread.join(timeout=5)
        serve.listen = prev_listen
        serve.DB = prev_db
        serve.REPO = prev_repo
        serve.FEEDBACK = prev_feedback
        serve.Handler.repository = prev_handler_repo
        serve.Handler.allow_hosts = prev_allow_hosts
        serve.page_paths.cache_clear()
        if not test_failed:
            assert thread is None or not thread.is_alive(), "mockup server did not stop"
            if errors:
                raise errors[0]


def _build_pages_in_process(
    tmp_path: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    from scripts import build_mockup_previews

    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "--quiet")
    out = tmp_path / "site" / "preview"
    monkeypatch.chdir(work)
    monkeypatch.setattr(
        sys,
        "argv",
        ["build_mockup_previews.py", "--out", str(out), "--remote", f"file://{remote}"],
    )
    assert build_mockup_previews.main() == 0
    return out


def test_776_cache_pruning_preserves_unrelated_outputs(
    tmp_path: Path, bare_repo: Path
) -> None:
    other = tmp_path / "other-job"
    (other / "shared").mkdir(parents=True)
    (other / "shared/version.js").write_text(
        'window.WGSM_VERSION = {"branch":"main"};\n', encoding="utf-8"
    )
    (other / "keep.txt").write_text("unrelated work", encoding="utf-8")
    source = bare_repo.parent / "source"
    with _running(
        tmp_path,
        "--db",
        str(tmp_path / "notes.db"),
        "--repo",
        str(bare_repo),
        "--cache",
        str(tmp_path),
    ) as base:
        git(source, "checkout", "main")
        for revision in range(2):
            text = f"Updated {revision}"
            (source / "gui/mockups/index.html").write_text(text, encoding="utf-8")
            git(source, "add", ".")
            git(source, "commit", "-m", text)
            request(base, "/api/refresh", {})
            for _ in range(1000):
                page = read(base, "/")
                if text in page:
                    break
                time.sleep(0.005)
            assert text in page
        assert (other / "keep.txt").read_text(encoding="utf-8") == "unrelated work"
        assert (other / "shared/version.js").is_file()
        assert (bare_repo / "HEAD").is_file()


def test_776_hosted_ideas_are_not_limited_to_pages_preview_count(
    tmp_path: Path, bare_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = bare_repo.parent / "source"
    main_sha = subprocess.run(
        ["git", "rev-parse", "main"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    updates = "".join(
        f"create refs/heads/mockups/zz-{i:02} {main_sha}\n" for i in range(21)
    )
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "update-ref", "--stdin"],
        cwd=source,
        input=updates.encode("utf-8"),
        check=True,
        capture_output=True,
    )
    with _running(
        tmp_path, "--db", str(tmp_path / "notes.db"), "--repo", str(bare_repo)
    ) as base:
        assert "Main idea" in read(base, "/preview/zz-20/")
        request(
            base,
            "/api/feedback/index?idea=mockups/zz-20",
            {
                "op": "add",
                "note": {"id": "nlast", "author": "Randy", "text": "Last idea"},
            },
        )
        assert (
            request(base, "/api/notes?idea=mockups/zz-20")["notes"][0]["url"]
            == "/preview/zz-20/index.html"
        )
    published = _build_pages_in_process(tmp_path, source, monkeypatch)
    assert len([p for p in published.iterdir() if p.is_dir()]) == 20


def test_776_non_utf8_page_does_not_break_shared_exports(
    tmp_path: Path, bare_repo: Path
) -> None:
    source = bare_repo.parent / "source"
    (source / "gui/mockups/legacy.html").write_bytes(
        b'<body data-page-id="legacy">caf\xe9</body>'
    )
    git(source, "add", ".")
    git(source, "commit", "-m", "non-UTF8 mockup")
    with _running(
        tmp_path, "--db", str(tmp_path / "notes.db"), "--repo", str(bare_repo)
    ) as base:
        request(
            base,
            "/api/feedback/legacy?idea=mockups/x",
            {
                "op": "add",
                "note": {"id": "nlatin", "author": "Randy", "text": "Retain me"},
            },
        )
        assert (
            request(base, "/api/notes")["notes"][0]["url"] == "/preview/x/legacy.html"
        )
        assert (
            request(base, "/api/export")["pages"][0]["notes"]["nlatin"]["text"]
            == "Retain me"
        )
        assert "legacy" in read(base, "/preview/x/legacy.html")


def test_776_static_hosts_are_validated_and_directory_urls_redirect(
    tmp_path: Path, bare_repo: Path
) -> None:
    with _running(
        tmp_path, "--db", str(tmp_path / "notes.db"), "--repo", str(bare_repo)
    ) as base:
        with pytest.raises(HTTPError) as denied:
            urlopen(
                Request(base + "/", headers={"Host": "unsupported.invalid"}), timeout=5
            )
        assert denied.value.code == 403
        for path in ("/preview", "/preview/x", "/local"):
            with urlopen(base + path + "?theme=dark", timeout=5) as response:
                assert response.geturl().endswith(path + "/?theme=dark")


def test_776_file_summary_identifies_conflicts_without_hiding_healthy_pages(
    tmp_path: Path,
) -> None:
    feedback = tmp_path / "feedback"
    with _running(tmp_path, "--feedback-dir", str(feedback)) as base:
        request(
            base,
            "/api/feedback/index",
            {
                "op": "add",
                "note": {"id": "nhealthy", "author": "Randy", "text": "Healthy"},
            },
        )
        (feedback / "broken.json").write_text("<<<<<<< HEAD\n", encoding="utf-8")
        pages = {p["page"]: p for p in request(base, "/api/feedback")["pages"]}
        assert pages["index"]["open"] == 1
        assert pages["broken"]["error"]
        with pytest.raises(HTTPError) as conflict:
            request(base, "/api/feedback/broken")
        assert conflict.value.code == 409


def test_776_large_import_roundtrips_and_slow_export_does_not_block_writes(
    tmp_path: Path,
) -> None:
    notes = {
        f"nbulk{i:04}": {"id": f"nbulk{i:04}", "author": "Randy", "text": "x" * 8000}
        for i in range(700)
    }
    doc = {"pages": [{"idea": "main", "page": "index", "notes": notes}]}
    assert len(json.dumps(doc).encode()) > 512 * 1024
    with _running(tmp_path, "--db", str(tmp_path / "notes.db")) as base:
        request(base, "/api/import", doc)
        exported = request(base, "/api/export")
        request(base, "/api/import", exported)
        assert len(request(base, "/api/notes")["notes"]) == 700
        with socket.create_connection(
            ("127.0.0.1", urlsplit(base).port or 0), timeout=5
        ) as slow:
            slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            slow.sendall(
                (
                    "GET /api/export HTTP/1.1\r\nHost: "
                    + base.removeprefix("http://")
                    + "\r\n\r\n"
                ).encode()
            )
            header = b""
            while not header.endswith(b"\r\n\r\n"):
                part = slow.recv(1)
                assert part
                header += part
            # Leave the body unread so the export eventually blocks its socket.
            change = Request(
                base + "/api/feedback/index",
                data=json.dumps(
                    {"op": "status", "id": "nbulk0000", "status": "resolved"}
                ).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(change, timeout=5) as response:
                assert json.load(response)["notes"]["nbulk0000"]["status"] == "resolved"


def test_running_reports_late_server_close_error(tmp_path, monkeypatch):
    serve = _load_serve_module()
    real_listen = serve.listen

    def listen(host, port):
        server = real_listen(host, port)
        original_close = server.server_close

        def close_invalid_socket():
            os.close(server.fileno())
            original_close()

        server.server_close = close_invalid_socket
        return server

    monkeypatch.setattr(serve, "listen", listen)
    with pytest.raises(OSError):
        with _running(
            tmp_path, "--db", str(tmp_path / "review.db"), wait_for_pages=False
        ):
            pass
