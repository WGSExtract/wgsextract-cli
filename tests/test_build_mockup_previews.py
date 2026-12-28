"""scripts/build_mockup_previews.py publishes only the static mockups of
mockups/* branches, one folder per branch, for the GitHub Pages previews."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import scripts.build_mockup_previews as build_mockup_previews
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_mockup_previews.py"


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _fast_import_branches(
    repo: Path, branches: list[tuple[str, dict[str, str], str | None]]
) -> None:
    stream = bytearray()
    for index, (name, files, symlink) in enumerate(branches, start=1):
        msg = name.encode("utf-8")
        stream.extend(f"commit refs/heads/{name}\n".encode())
        stream.extend(
            f"committer t <t@example.com> {1700000000 + index} +0000\n".encode()
        )
        stream.extend(f"data {len(msg)}\n".encode() + msg + b"\n")
        stream.extend(b"deleteall\n")
        for path, text in files.items():
            raw = text.encode("utf-8")
            stream.extend(
                f"M 100644 inline {path}\ndata {len(raw)}\n".encode() + raw + b"\n"
            )
        if symlink:
            target = b"/etc/passwd"
            stream.extend(
                f"M 120000 inline {symlink}\ndata {len(target)}\n".encode()
                + target
                + b"\n"
            )
    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo,
        input=bytes(stream),
        check=True,
        capture_output=True,
    )


def branch(
    repo: Path, name: str, files: dict[str, str], symlink: str | None = None
) -> None:
    _fast_import_branches(repo, [(name, files, symlink)])


def main_only(tmp_path: Path) -> Path:
    repo = tmp_path / "remote"
    repo.mkdir()
    git(repo, "init", "--quiet", "-b", "main")
    _fast_import_branches(repo, [("main", {"README.md": "main"}, None)])
    return repo


_REMOTE_BRANCHES: list[tuple[str, dict[str, str], str | None]] = [
    ("main", {"README.md": "main"}, None),
    (
        "mockups/Randy's_Idea",
        {
            "gui/mockups/index.html": "<h1>idea</h1>",
            "gui/mockups/serve.py": "print('x')",
            "gui/mockups/shared/version.js": "evil()",
            "gui/mockups/feedback/c-home.json": "{}",
            "gui/mockups/__pycache__/x.js": "x",
            "gui/mockups/shared/data/igv/demo.cram": "CRAM",
            "gui/mockups/shared/data/igv/demo.cram.crai": "index",
            "gui/mockups/shared/data/igv/genes.bed": "genes",
            "gui/mockups/run.sh": "rm -rf /",
            "src/other.txt": "not published",
        },
        "gui/mockups/leak.txt",
    ),
    ("mockups/randy-s-idea", {"gui/mockups/index.html": "<h1>twin</h1>"}, None),
    ("mockups/no-mockups", {"README.md": "nothing here"}, None),
    ("feature/other", {"gui/mockups/index.html": "not a preview"}, None),
]


def _ensure_remote_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "build-mockup-previews")
    template = cache_dir / "remote-bundle-v1"
    complete = template / "complete"
    if complete.is_file():
        return template
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(template) + ".lock"):
        if complete.is_file():
            return template
        staging = cache_dir / f"remote-bundle-v1.{os.getpid()}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            repo = staging / "remote"
            repo.mkdir()
            git(repo, "init", "--quiet", "-b", "main")
            _fast_import_branches(repo, _REMOTE_BRANCHES)
            build(staging, repo)
            (staging / "complete").touch()
            if template.exists():
                shutil.rmtree(template)
            staging.rename(template)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return template


@pytest.fixture
def remote(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    template = _ensure_remote_bundle(tmp_path_factory)
    dest = tmp_path / "remote"
    shutil.copytree(
        template / "remote", dest, symlinks=True, copy_function=shutil.copy2
    )
    return dest


@pytest.fixture
def built_remote(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    template = _ensure_remote_bundle(tmp_path_factory)
    dest = tmp_path / "site" / "preview"
    shutil.copytree(
        template / "site" / "preview", dest, symlinks=True, copy_function=shutil.copy2
    )
    return dest


def build(tmp_path: Path, remote: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "--quiet")
    out = tmp_path / "site" / "preview"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--out",
            str(out),
            "--remote",
            f"file://{remote}",
        ],
        cwd=work,
        check=True,
        capture_output=True,
    )
    return out


def test_publishes_only_static_mockups_of_mockups_branches(built_remote):
    out = built_remote
    folders = sorted(p.name for p in out.iterdir() if p.is_dir())
    # Names are sanitized and made unique; other branches are ignored.
    assert folders == ["randy-s-idea", "randy-s-idea-2"]
    idea = next(
        out / f
        for f in folders
        if (out / f / "index.html").read_text(encoding="utf-8") == "<h1>idea</h1>"
    )
    published = sorted(
        p.relative_to(idea).as_posix() for p in idea.rglob("*") if p.is_file()
    )
    assert published == [
        "feedback/_pages.json",
        "feedback/c-home.json",
        "index.html",
        "shared/data/igv/demo.cram",
        "shared/data/igv/demo.cram.crai",
        "shared/data/igv/genes.bed",
        "shared/version.js",
    ]
    version = (idea / "shared" / "version.js").read_text(encoding="utf-8")
    assert "evil" not in version
    stamp = json.loads(version.removeprefix("window.WGSM_VERSION = ").rstrip(";\n"))
    assert stamp["source"] == "preview"
    assert stamp["branch"] == "mockups/Randy's_Idea"
    assert json.loads(
        (idea / "feedback" / "_pages.json").read_text(encoding="utf-8")
    ) == ["c-home"]


def test_index_lists_previews_and_escapes_branch_names(built_remote):
    index = (built_remote / "index.html").read_text(encoding="utf-8")
    assert "mockups/Randy&#x27;s_Idea" in index
    assert 'href="randy-s-idea/index.html"' in index
    assert "no-mockups" not in index


def test_no_preview_branches_still_builds_an_empty_index(tmp_path, monkeypatch):
    # The Pages deploy failed once the last mockups/* branch was deleted:
    # a shallow fetch that matches no branch exits non-zero.
    repo = main_only(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "--quiet")
    out = tmp_path / "site" / "preview"
    monkeypatch.chdir(work)
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--out", str(out), "--remote", f"file://{repo}"],
    )
    assert build_mockup_previews.main() == 0
    assert [p.name for p in out.iterdir()] == ["index.html"]
    assert "No <code>mockups/*</code> branches right now." in (
        out / "index.html"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize("filename", ["serve.py", "other.html"])
def test_copy_tree_requires_a_publishable_root_index(
    tmp_path: Path, filename: str
) -> None:
    repo = main_only(tmp_path)
    branch(repo, "mockups/no-index", {f"gui/mockups/{filename}": "data"})
    preview = build_mockup_previews.Preview(
        "mockups/no-index", "no-index", "mockups/no-index", "today"
    )
    with pytest.raises(ValueError, match="index.html"):
        build_mockup_previews.copy_tree(preview, tmp_path / "preview", repo / ".git")


def test_copy_tree_streams_large_unpublished_members(tmp_path: Path) -> None:
    import tracemalloc

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    source = repo / "gui" / "mockups"
    source.mkdir(parents=True)
    (source / "index.html").write_text("<h1>Preview</h1>")
    with (source / "skipped.dat").open("wb") as handle:
        handle.truncate(16 * 1024 * 1024)
    git(repo, "add", ".")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "preview",
    )
    preview = build_mockup_previews.Preview("mockups/large", "large", "HEAD", "today")
    tracemalloc.start()
    try:
        build_mockup_previews.copy_tree(preview, tmp_path / "out", repo / ".git")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(f"copy_tree Python peak bytes: {peak}")
    assert (tmp_path / "out" / "index.html").read_text() == "<h1>Preview</h1>"
    assert not (tmp_path / "out" / "skipped.dat").exists()
    assert peak < 8 * 1024 * 1024


def test_copy_tree_uses_the_python39_tarfile_interface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    repo = main_only(tmp_path)
    branch(repo, "mockups/compatible", {"gui/mockups/index.html": "preview"})
    preview = build_mockup_previews.Preview(
        "mockups/compatible", "compatible", "mockups/compatible", "today"
    )
    open_tar = tarfile.open

    def open_python39(*, fileobj, mode):
        return open_tar(fileobj=fileobj, mode=mode)

    monkeypatch.setattr(tarfile, "open", open_python39)
    build_mockup_previews.copy_tree(preview, tmp_path / "out", repo / ".git")
    assert (tmp_path / "out" / "index.html").read_text() == "preview"


def test_archive_timeout_is_not_a_skippable_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ImmediateTimer:
        def __init__(self, seconds, callback):
            assert seconds == 120
            self.callback = callback

        def start(self):
            self.callback()

        def cancel(self):
            pass

        def join(self):
            pass

    monkeypatch.setattr(build_mockup_previews.threading, "Timer", ImmediateTimer)
    preview = build_mockup_previews.Preview(
        "mockups/timed-out", "timed-out", "HEAD", "today"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        build_mockup_previews.copy_tree(preview, tmp_path / "out")
