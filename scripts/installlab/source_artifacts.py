"""Build and serve the standalone source releases used by Install Lab."""

import contextlib
import functools
import hashlib
import http.server
import os
import shutil
import subprocess
import tarfile
import threading
import zipfile
from collections.abc import Iterator
from pathlib import Path

LAB_RELEASE_TAG = "v999.0.0"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_artifacts(
    work: Path, repo: Path, dataset: Path, plan_path: Path
) -> dict[str, Path]:
    """Stage the POSIX installer, tree archive, dataset, and guest scripts."""
    serve = work / "serve"
    serve.mkdir(parents=True)
    shutil.copy2(repo / "install.sh", serve / "install.sh")
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.split("\0")
    with tarfile.open(serve / "wgsextract-cli.tar.gz", "w:gz") as tar:
        for rel in filter(None, listed):
            source = repo / rel
            if source.exists() or source.is_symlink():
                tar.add(source, arcname=f"wgsextract-cli-lab/{rel}", recursive=False)
    shutil.copy2(dataset, serve / "dataset.tar.gz")
    guest = work / "guest"
    shutil.copytree(Path(__file__).with_name("guest"), guest)
    shutil.copy2(plan_path, guest / "gui-plan.json")
    return {"serve": serve, "guest": guest, "dataset": dataset}


def stage_cli_release(serve: Path, extension: str, *, interrupt: bool) -> None:
    """Expose the lab archive and digest using the published release layout."""
    archive = serve / f"wgsextract-cli.{extension}"
    release_dir = serve / "releases" / "download" / LAB_RELEASE_TAG
    release_dir.mkdir(parents=True, exist_ok=True)
    asset = release_dir / f"wgsextract-cli-source.{extension}"
    os.link(archive, asset)
    if interrupt:
        # Fill stdout after the marker, holding publication until the guest
        # can kill the real Windows installer.
        with zipfile.ZipFile(asset, "a") as source:
            source.writestr("wgsextract-cli-lab/00-installlab-publication.txt", "")
            for i in range(1500):
                source.writestr(f"wgsextract-cli-lab/zz-installlab-{i:04}.txt", "")
    asset.with_name(f"{asset.name}.sha256").write_text(
        f"{sha256(asset)}\n", encoding="utf-8"
    )


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@contextlib.contextmanager
def http_server(directory: Path, host: str) -> Iterator[int]:
    """Serve the artifacts over HTTP, so the guest downloads them like a user."""
    handler = functools.partial(_QuietHandler, directory=str(directory))
    with http.server.ThreadingHTTPServer((host, 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
