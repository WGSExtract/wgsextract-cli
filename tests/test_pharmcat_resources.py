import hashlib
import io
import os
import random
import shutil
import tarfile
import threading
import time
from argparse import Namespace
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.request import Request, urlopen

import pytest

from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.http_server import RangeServer
from wgsextract_cli.api import CancelToken
from wgsextract_cli.api._runtime import Cancelled
from wgsextract_cli.commands.health.pharmcat import pharmcat_directory
from wgsextract_cli.core import execution_context, file_lock
from wgsextract_cli.core import pharmcat_resources as resources
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.network_policy import DownloadRequired
from wgsextract_cli.core.ref_library import downloads
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = needs_htslib

_BASE_TABLE = bytes(ord("ACGT"[i & 3]) for i in range(256))
# 1.2M random bases compresses to ~374 KiB (> 256 KiB download chunk / pause offset).
_REFERENCE_BASES = 1_200_000
_REFERENCE_NAMES = (
    resources.REFERENCE_FASTA,
    resources.REFERENCE_FASTA + ".fai",
    resources.REFERENCE_FASTA + ".gzi",
)


def test_a_missing_pharmcat_install_says_where_to_get_it(tmp_path: Path) -> None:
    lib = ReferenceLibrary(str(tmp_path))
    with pytest.raises(WGSExtractError) as error:
        pharmcat_directory(Namespace(pharmcat_dir=None), lib)
    message = str(error.value)
    assert str(tmp_path / "pharmcat") in message
    assert "github.com/PharmGKB/PharmCAT/releases" in message
    assert "pharmcat_directory" in message and "--pharmcat-dir" in message


@pytest.mark.parametrize("linked_launcher", [False, True])
def test_1931_pharmcat_release_checks_resources_beside_real_launcher(
    tmp_path: Path, linked_launcher: bool
) -> None:
    release = tmp_path / "pharmcat"
    release.mkdir()
    for name in (
        "pharmcat_pipeline", "pharmcat.jar", "pharmcat_regions.bed",
        "pharmcat_positions.vcf.bgz",
    ):  # fmt: skip
        (release / name).write_text("x", encoding="utf-8")
    lib = ReferenceLibrary(str(tmp_path))
    args = Namespace(pharmcat_dir=None)
    if not linked_launcher:
        assert pharmcat_directory(args, lib) == str(release)
        return
    launcher = release / "pharmcat_pipeline"
    target = tmp_path / launcher.name
    launcher.rename(target)
    try:
        launcher.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Cannot create a symlink: {exc}")
    with pytest.raises(WGSExtractError, match="complete extracted release"):
        pharmcat_directory(args, lib)


def update_positions(directory: Path, text: str) -> None:
    definitions = directory / "pharmcat_positions.vcf"
    with definitions.open("a", encoding="utf-8") as stream:
        stream.write(text)
    with (directory / "pharmcat_positions.vcf.bgz").open("wb") as stream:
        run_command(["bgzip", "-c", str(definitions)], stdout=stream)


def _ensure_reference_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "pharmcat-reference")
    entry = cache_dir / "ref-v1"
    complete = entry / "complete"
    if complete.is_file():
        return entry
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if complete.is_file():
            return entry
        staging = cache_dir / f"ref-v1.{os.getpid()}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            sequence = (
                random.Random(1146)
                .randbytes(_REFERENCE_BASES)
                .translate(_BASE_TABLE)
                .decode("ascii")
            )
            plain = write_fasta(staging / "reference.fa", {"chr1": sequence})
            reference = staging / resources.REFERENCE_FASTA
            with reference.open("wb") as stream:
                run_command(
                    ["bgzip", "-@", "1", "-l", "1", "-c", str(plain)], stdout=stream
                )
            run_command(["samtools", "faidx", str(reference)])
            plain.unlink(missing_ok=True)
            files = {name: (staging / name).read_bytes() for name in _REFERENCE_NAMES}
            (staging / "archive.tar.gz").write_bytes(reference_archive(files))
            (staging / "complete").touch()
            if entry.exists():
                shutil.rmtree(entry)
            staging.rename(entry)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return entry


@pytest.fixture(scope="module")
def _reference_bundle(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[tuple[tuple[str, bytes], ...], bytes, str]:
    entry = _ensure_reference_cache(tmp_path_factory)
    files = tuple((name, (entry / name).read_bytes()) for name in _REFERENCE_NAMES)
    archive = (entry / "archive.tar.gz").read_bytes()
    return files, archive, hashlib.sha256(archive).hexdigest()


@pytest.fixture
def reference_files(
    _reference_bundle: tuple[tuple[tuple[str, bytes], ...], bytes, str],
) -> dict[str, bytes]:
    return dict(_reference_bundle[0])


def reference_archive(files: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz", compresslevel=1) as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


def test_1591_pharmcat_reuses_verified_archive_in_off_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _reference_bundle: tuple[tuple[tuple[str, bytes], ...], bytes, str],
) -> None:
    files_entries, archive, archive_sha256 = _reference_bundle
    reference_files = dict(files_entries)
    (tmp_path / ".pharmcat-reference.tar").write_bytes(archive)
    with closing(RangeServer(archive)) as http:
        monkeypatch.setattr(resources, "REFERENCE_URL", http.url_for("archive.tar"))
        monkeypatch.setattr(resources, "REFERENCE_SHA256", archive_sha256)
        with execution_context.bound(network_mode="off", allow_downloads=True):
            path = Path(resources.ensure_reference(str(tmp_path)))
        assert path.read_bytes() == reference_files[resources.REFERENCE_FASTA]
        assert not http.requests


@pytest.mark.parametrize("truncated", [True, False], ids=["truncated", "wrong-bytes"])
def test_pharmcat_bad_reference_download_is_not_installed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    truncated: bool,
    _reference_bundle: tuple[tuple[tuple[str, bytes], ...], bytes, str],
) -> None:
    files_entries, complete, complete_sha256 = _reference_bundle
    reference_files = dict(files_entries)
    bad = complete[: len(complete) // 2] if truncated else b"x" * len(complete)
    with closing(RangeServer(bad)) as server:
        monkeypatch.setattr(resources, "REFERENCE_URL", server.url)
        monkeypatch.setattr(resources, "REFERENCE_SHA256", complete_sha256)
        with pytest.raises(WGSExtractError, match="verify PharmCAT"):
            resources.ensure_reference(str(tmp_path))
        assert not any((tmp_path / name).exists() for name in reference_files)
        server.data = complete
        reference = resources.ensure_reference(str(tmp_path))
    assert Path(reference).read_bytes() == reference_files[resources.REFERENCE_FASTA]
    assert {
        name: (tmp_path / name).read_bytes() for name in reference_files
    } == reference_files


def test_pharmcat_partial_upstream_extraction_is_repaired_and_stays_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _reference_bundle: tuple[tuple[tuple[str, bytes], ...], bytes, str],
) -> None:
    (tmp_path / resources.REFERENCE_FASTA).write_bytes(b"truncated upstream extraction")
    files_entries, complete, complete_sha256 = _reference_bundle
    files = dict(files_entries)
    with closing(RangeServer(complete)) as server:
        monkeypatch.setattr(resources, "REFERENCE_URL", server.url)
        monkeypatch.setattr(resources, "REFERENCE_SHA256", complete_sha256)
        resources.ensure_reference(str(tmp_path))
    monkeypatch.setattr(resources, "REFERENCE_URL", "https://invalid.invalid/offline")
    resources.ensure_reference(str(tmp_path))
    assert {name: (tmp_path / name).read_bytes() for name in files} == files


@pytest.mark.parametrize("index", [".gzi", ".fai"])
def test_1146_nonempty_damaged_reference_index_requires_consent_and_is_repaired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _reference_bundle: tuple[tuple[tuple[str, bytes], ...], bytes, str],
    index: str,
) -> None:
    files_entries, complete, complete_sha256 = _reference_bundle
    reference_files = dict(files_entries)
    for name, data in reference_files.items():
        (tmp_path / name).write_bytes(data)
    broken = tmp_path / (resources.REFERENCE_FASTA + index)
    if index == ".gzi":
        damaged = reference_files[broken.name][:-1]
    else:
        contig, length, offset, _bases, _width = (
            reference_files[broken.name].decode("ascii").splitlines()[0].split("\t")
        )
        damaged = f"{contig}\t{length}\t{offset}\t0\t1\n".encode("ascii")
    broken.write_bytes(damaged)
    with closing(RangeServer(complete)) as server:
        monkeypatch.setattr(resources, "REFERENCE_URL", server.url)
        monkeypatch.setattr(resources, "REFERENCE_SHA256", complete_sha256)
        with execution_context.bound(allow_downloads=False):
            with pytest.raises(DownloadRequired, match="--download"):
                resources.ensure_reference(str(tmp_path))
        assert not server.gets()
        with execution_context.bound(allow_downloads=True):
            resources.ensure_reference(str(tmp_path))
    assert broken.read_bytes() == reference_files[broken.name]


def test_1146_concurrent_first_use_reuses_the_first_completed_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _reference_bundle: tuple[tuple[tuple[str, bytes], ...], bytes, str],
) -> None:
    files_entries, complete, complete_sha256 = _reference_bundle
    reference_files = dict(files_entries)
    receiving, release, waiting = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    sleep = time.sleep
    waiter_ident: int | None = None

    def blocked_urlopen(request: Request, timeout: float) -> Any:
        response = urlopen(request, timeout=timeout)
        read: Callable[[int], bytes] = response.read

        def blocked_read(size: int = -1) -> bytes:
            receiving.set()
            if not release.wait(timeout=15):
                raise TimeoutError("test transfer was not released")
            return read(size)

        response.read = blocked_read
        return response

    def run_second() -> str:
        nonlocal waiter_ident
        waiter_ident = threading.get_ident()
        return resources.ensure_reference(str(tmp_path))

    def waiting_sleep(seconds: float) -> None:
        if threading.get_ident() == waiter_ident:
            waiting.set()
            sleep(min(seconds, 0.01))
        else:
            sleep(seconds)

    lock_time = SimpleNamespace(
        monotonic=time.monotonic, time=time.time, sleep=waiting_sleep
    )

    with closing(RangeServer(complete)) as server:
        monkeypatch.setattr(resources, "REFERENCE_URL", server.url)
        monkeypatch.setattr(resources, "REFERENCE_SHA256", complete_sha256)
        monkeypatch.setattr(downloads, "urlopen", blocked_urlopen)
        with ContextThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(resources.ensure_reference, str(tmp_path))
            try:
                assert receiving.wait(timeout=5)
                monkeypatch.setattr(file_lock, "time", lock_time)
                second = pool.submit(run_second)
                assert waiting.wait(timeout=5)
                release.set()
                reference = first.result(timeout=15)
                assert second.result(timeout=15) == reference
            finally:
                release.set()
        assert len(server.gets()) == 1
    assert {
        name: (tmp_path / name).read_bytes() for name in reference_files
    } == reference_files


def test_1146_reference_download_resumes_after_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _reference_bundle: tuple[tuple[tuple[str, bytes], ...], bytes, str],
) -> None:
    files_entries, complete, complete_sha256 = _reference_bundle
    reference_files = dict(files_entries)

    def interrupted_urlopen(request: Request, timeout: float) -> Any:
        response = urlopen(request, timeout=timeout)
        read: Callable[[int], bytes] = response.read
        received = False

        def interrupted_read(size: int = -1) -> bytes:
            nonlocal received
            if received:
                raise KeyboardInterrupt
            received = True
            return read(size)

        response.read = interrupted_read
        return response

    with closing(RangeServer(complete)) as server:
        monkeypatch.setattr(resources, "REFERENCE_URL", server.url)
        monkeypatch.setattr(resources, "REFERENCE_SHA256", complete_sha256)
        with monkeypatch.context() as network:
            network.setattr(downloads, "urlopen", interrupted_urlopen)
            with pytest.raises(KeyboardInterrupt):
                resources.ensure_reference(str(tmp_path))
        partial = next(tmp_path.glob("*.partial"))
        received = partial.stat().st_size
        assert 0 < received < len(complete)
        assert not (tmp_path / resources.REFERENCE_FASTA).exists()
        reference = resources.ensure_reference(str(tmp_path))
        assert server.gets() == [None, f"bytes={received}-"]
    assert Path(reference).read_bytes() == reference_files[resources.REFERENCE_FASTA]
    assert not list(tmp_path.glob("*.partial*"))
    assert not list(tmp_path.glob("*.tar"))


def test_1146_cancelled_reference_transfer_neither_retries_nor_extracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _reference_bundle: tuple[tuple[tuple[str, bytes], ...], bytes, str],
) -> None:
    files_entries, complete, complete_sha256 = _reference_bundle
    reference_files = dict(files_entries)
    token = CancelToken()

    with closing(RangeServer(complete)) as server:
        monkeypatch.setattr(resources, "REFERENCE_URL", server.url)
        monkeypatch.setattr(resources, "REFERENCE_SHA256", complete_sha256)
        started, release = threading.Event(), threading.Event()
        server.body_pauses["hs38.fa.gz"] = (256 * 1024, started, release)
        with ContextThreadPoolExecutor(max_workers=1) as pool:
            with execution_context.bound(cancel=token):
                transfer = pool.submit(resources.ensure_reference, str(tmp_path))
            try:
                assert started.wait(5)
                partial = tmp_path / ".pharmcat-reference.tar.partial"
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if partial.exists() and partial.stat().st_size > 0:
                        break
                    time.sleep(0.01)
                assert partial.exists() and partial.stat().st_size > 0
                token.cancel()
                release.set()
                with pytest.raises(Cancelled):
                    transfer.result(timeout=5)
            finally:
                release.set()
                server.body_pauses.clear()
        assert server.gets() == [None]
        assert not any((tmp_path / name).exists() for name in reference_files)
        assert 0 < partial.stat().st_size < len(complete)
        resources.ensure_reference(str(tmp_path))
        assert len(server.gets()) == 2
    assert {
        name: (tmp_path / name).read_bytes() for name in reference_files
    } == reference_files


def test_1146_cancelled_waiter_stops_while_first_installer_keeps_downloading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _reference_bundle: tuple[tuple[tuple[str, bytes], ...], bytes, str],
) -> None:
    _, complete, complete_sha256 = _reference_bundle
    receiving, release, waiting = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    token = CancelToken()
    sleep = time.sleep
    waiter_ident: int | None = None

    def blocked_urlopen(request: Request, timeout: float) -> Any:
        response = urlopen(request, timeout=timeout)
        read: Callable[[int], bytes] = response.read

        def blocked_read(size: int = -1) -> bytes:
            receiving.set()
            if not release.wait(timeout=15):
                raise TimeoutError("test transfer was not released")
            return read(size)

        response.read = blocked_read
        return response

    def run_second() -> str:
        nonlocal waiter_ident
        waiter_ident = threading.get_ident()
        return resources.ensure_reference(str(tmp_path))

    def waiting_sleep(seconds: float) -> None:
        if threading.get_ident() == waiter_ident:
            waiting.set()
            sleep(min(seconds, 0.01))
        else:
            sleep(seconds)

    lock_time = SimpleNamespace(
        monotonic=time.monotonic, time=time.time, sleep=waiting_sleep
    )

    with closing(RangeServer(complete)) as server:
        monkeypatch.setattr(resources, "REFERENCE_URL", server.url)
        monkeypatch.setattr(resources, "REFERENCE_SHA256", complete_sha256)
        monkeypatch.setattr(downloads, "urlopen", blocked_urlopen)
        with ContextThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(resources.ensure_reference, str(tmp_path))
            try:
                assert receiving.wait(timeout=5)
                monkeypatch.setattr(file_lock, "time", lock_time)
                with execution_context.bound(cancel=token):
                    second = pool.submit(run_second)
                assert waiting.wait(timeout=5)
                token.cancel()
                with pytest.raises(Cancelled):
                    second.result(timeout=2)
                assert not first.done()
            finally:
                release.set()
            assert Path(first.result(timeout=10)).is_file()
        assert server.gets() == [None]


def test_pharmcat_incomplete_archive_does_not_publish_a_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    complete = reference_archive({resources.REFERENCE_FASTA: b"reference"})
    with closing(RangeServer(complete)) as server:
        monkeypatch.setattr(resources, "REFERENCE_URL", server.url)
        monkeypatch.setattr(
            resources, "REFERENCE_SHA256", hashlib.sha256(complete).hexdigest()
        )
        with pytest.raises(WGSExtractError, match="Invalid PharmCAT reference archive"):
            resources.ensure_reference(str(tmp_path))
    assert not any((tmp_path / name).exists() for name in resources.REFERENCE_FILES)
