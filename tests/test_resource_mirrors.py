"""Issue 1046: observable mirror preference, verification and safe fallbacks."""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import pytest

from scripts import check_remote_resources as checks
from scripts import mirror_download_resources as publisher
from scripts import mirror_resource_transfer as transfer
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_tools
from tests.http_server import RangeServer
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core import (
    dev_download_cache,
    download_progress,
    gnomad_af,
    process_registry,
    resource_mirrors,
)
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.network_policy import NetworkRestricted, network_options
from wgsextract_cli.core.ref_library import downloads, segmented
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.ref_library.segmented import ranged_revision
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


class _ContextCompletedProcess(_CompletedProcess):
    """Popen-compatible shim supporting ``with popen(...) as proc:``."""

    def __enter__(self) -> _ContextCompletedProcess:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.stdout is not None and hasattr(self.stdout, "close"):
            self.stdout.close()
        if self.stderr is not None and hasattr(self.stderr, "close"):
            self.stderr.close()


def _resolve_pinned_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, str) or not cwd:
        return False
    candidate = Path(cwd)
    try:
        if not candidate.is_dir():
            return False
        return candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


def _pysam_errors(pysam: Any) -> tuple[type[BaseException], ...]:
    samtools_err = getattr(pysam, "SamtoolsError", None)
    if isinstance(samtools_err, type) and issubclass(samtools_err, BaseException):
        return (OSError, ValueError, samtools_err)
    return (OSError, ValueError)


def _run_mirror_tabix_op(
    cmd: Sequence[Any],
    *,
    tabix_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    pysam = _get_pysam()
    if pysam is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    if not _matches_tool(cmd[0], tabix_expected, path_env):
        return None
    str_args: list[str] = []
    for part in cmd[1:]:
        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
        if not isinstance(raw, str):
            return None
        str_args.append(raw)

    # `tabix <bgzf> <single_region>` (no comma)
    if (
        len(str_args) == 2
        and not str_args[0].startswith("-")
        and not str_args[1].startswith("-")
        and "," not in str_args[1]
    ):
        target, region = str_args
        if (
            not Path(target).is_file()
            or not is_bgzf(target)
            or not (Path(f"{target}.tbi").is_file() or Path(f"{target}.csi").is_file())
        ):
            return None
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.TabixFile(target) as tb:
                    lines = [line + "\n" for line in tb.fetch(region=region)]
                    return (0, "".join(lines), "")
            except _pysam_errors(pysam):
                return None
            finally:
                pysam.set_verbosity(prev)

    # `tabix [-f] -s <c> -b <b> -e <e> <bgzf>`
    if len(str_args) in (7, 8) and (
        (len(str_args) == 7 and str_args[0] == "-s")
        or (len(str_args) == 8 and str_args[0] == "-f" and str_args[1] == "-s")
    ):
        force = str_args[0] == "-f"
        off = 1 if force else 0
        if (
            str_args[off] == "-s"
            and str_args[off + 2] == "-b"
            and str_args[off + 4] == "-e"
            and all(
                tok.isascii()
                and tok.isdigit()
                and not tok.startswith("0")
                and int(tok) >= 1
                for tok in (
                    str_args[off + 1],
                    str_args[off + 3],
                    str_args[off + 5],
                )
            )
        ):
            target = str_args[off + 6]
            if (
                target
                and not target.startswith("-")
                and Path(target).is_file()
                and is_bgzf(target)
                and (force or not Path(f"{target}.tbi").exists())
            ):
                with _PYSAM_LOCK:
                    prev = pysam.set_verbosity(0)
                    try:
                        pysam.tabix_index(
                            target,
                            seq_col=int(str_args[off + 1]) - 1,
                            start_col=int(str_args[off + 3]) - 1,
                            end_col=int(str_args[off + 5]) - 1,
                            force=force,
                        )
                        return (0, "", "")
                    except _pysam_errors(pysam):
                        return None
                    finally:
                        pysam.set_verbosity(prev)

    return None


@pytest.fixture(autouse=True)
def _fast_resource_mirrors_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    tabix_expected = _resolve_pinned_tool("tabix")
    trusted: list[Any] = []
    if _get_pysam() is not None and tabix_expected is not None:
        prev_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            key: str,
            command: Sequence[Any],
            *,
            new_group: bool = True,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            if (
                factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and isinstance(command, Sequence)
                and not isinstance(command, (str, bytes))
                and len(command) >= 3
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                if isinstance(env, Mapping) and isinstance(env.get("PATH"), str):
                    result = _run_mirror_tabix_op(
                        command,
                        tabix_expected=tabix_expected,
                        path_env=env["PATH"],
                    )
                    if result is not None:
                        rc, out_text, err_text = result
                        is_text = bool(
                            kwargs.get("text")
                            or kwargs.get("universal_newlines")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        stdout_stream, stdout_data = _deliver_stream(
                            kwargs.get("stdout"),
                            out_text,
                            text=is_text,
                            fallback_stream=sys.stdout,
                        )
                        stderr_stream, stderr_data = _deliver_stream(
                            kwargs.get("stderr"),
                            err_text,
                            text=is_text,
                            fallback_stream=sys.stderr,
                        )
                        return _ContextCompletedProcess(
                            [str(part) for part in command],
                            rc,
                            stdout=stdout_stream,
                            stderr=stderr_stream,
                            stdout_data=stdout_data,
                            stderr_data=stderr_data,
                        )
            return prev_spawn(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
        trusted.append(_spawn)

    install_session_probe_cache(
        monkeypatch, tmp_path_factory, trusted_spawns=tuple(trusted)
    )


@pytest.fixture
def mirror_catalog(tmp_path, monkeypatch):
    manifest = tmp_path / "resource_mirrors.json"
    monkeypatch.setattr(resource_mirrors, "MANIFEST", manifest)
    resource_mirrors.resources.cache_clear()

    def install(server, payload, *, allowed=True, split=None, mutable=False):
        chunks = [payload] if split is None else [payload[:split], payload[split:]]
        entry = {
            "id": "test-resource",
            "upstream_url": server.url_for("upstream"),
            "redistributable": allowed,
            "upstream_mutable": mutable,
            "reason": "Non-commercial source terms" if not allowed else "Public data",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size": len(payload),
            "parts": [
                {
                    "url": server.url_for(f"mirror-{i}"),
                    "size": len(chunk),
                    "sha256": hashlib.sha256(chunk).hexdigest(),
                }
                for i, chunk in enumerate(chunks)
            ],
        }
        server.files.update({f"mirror-{i}": chunk for i, chunk in enumerate(chunks)})
        server.files["upstream"] = payload
        manifest.write_text(json.dumps({"resources": [entry]}), encoding="utf-8")
        resource_mirrors.resources.cache_clear()
        return entry

    yield install
    resource_mirrors.resources.cache_clear()


@pytest.fixture
def source():
    server = RangeServer(None)
    yield server
    server.close()


@pytest.mark.parametrize("split", [None, 4])
def test_1046_prefers_verified_mirror_and_reassembles_parts(
    source, mirror_catalog, tmp_path, split
):
    payload = b"original complete resource"
    entry = mirror_catalog(source, payload, split=split)
    target = tmp_path / "download"
    orphan = Path(str(target) + ".partial.source")
    orphan.write_text("stale source marker", encoding="utf-8")
    assert download_file(entry["upstream_url"], str(target), use_cache=False)
    assert target.read_bytes() == payload
    assert "upstream" not in source.paths
    assert not Path(str(target) + ".mirror").exists()
    assert not orphan.exists()


@pytest.mark.parametrize("failure", ["checksum", "404", "second-part"])
def test_1046_bad_mirror_warns_and_installs_verified_upstream(
    source, mirror_catalog, tmp_path, caplog, failure
):
    payload = b"original complete resource"
    entry = mirror_catalog(
        source, payload, split=4 if failure == "second-part" else None
    )
    if failure == "404":
        source.statuses["mirror-0"] = 404
    else:
        source.files["mirror-1" if failure == "second-part" else "mirror-0"] = (
            b"corrupt"
        )
    target = tmp_path / "download"
    if failure == "404":
        work = Path(str(target) + ".mirror")
        work.mkdir()
        (work / "part0000.partial").write_bytes(payload[:4])
        (work / "part0000.partial.source").write_text(
            hashlib.sha256(entry["parts"][0]["url"].encode()).hexdigest(),
            encoding="utf-8",
        )
    with caplog.at_level(logging.WARNING):
        assert download_file(entry["upstream_url"], str(target), use_cache=False)
    assert target.read_bytes() == payload
    assert "upstream" in source.paths
    assert "MIRROR_FALLBACK" in caplog.text
    assert not Path(str(target) + ".mirror").exists()


def test_1046_changed_upstream_cannot_replace_pinned_snapshot(
    source, mirror_catalog, tmp_path, caplog
):
    entry = mirror_catalog(source, b"pinned resource")
    source.statuses["mirror-0"] = 404
    source.files["upstream"] = b"new upstream snapshot"
    target = tmp_path / "download"
    target.write_bytes(b"previous installed data")
    assert not download_file(entry["upstream_url"], str(target), use_cache=False)
    assert target.read_bytes() == b"previous installed data"
    assert "checksum mismatch" in caplog.text


@pytest.mark.parametrize(
    ("changed", "explicit_pin"), [(True, False), (False, False), (True, True)]
)
def test_1046_mutable_upstream_can_advance_without_breaking_fallback(
    source, mirror_catalog, tmp_path, caplog, changed, explicit_pin
):
    payload = b"pinned snapshot"
    entry = mirror_catalog(source, payload, mutable=True)
    source.statuses["mirror-0"] = 404
    upstream = b"new weekly upstream snapshot" if changed else payload
    source.files["upstream"] = upstream
    target = tmp_path / "download"
    accepted = not (changed and explicit_pin)
    assert (
        download_file(
            entry["upstream_url"],
            str(target),
            use_cache=False,
            expected_sha256=entry["sha256"] if explicit_pin else None,
        )
        is accepted
    )
    if accepted:
        assert target.read_bytes() == upstream
    else:
        assert not target.exists()
    assert ("UPSTREAM_VERSION_DRIFT" in caplog.text) is (changed and not explicit_pin)


def test_1901_catalogued_mutable_source_requires_explicit_refresh(
    source, mirror_catalog, tmp_path, caplog
):
    entry = mirror_catalog(source, b"mirror snapshot", mutable=True)
    source.statuses["mirror-0"] = 404
    source.files["upstream"] = b"first upstream release"
    url = entry["upstream_url"]
    target = tmp_path / "download"
    assert download_file(url, str(target), use_cache=False)

    source.files["upstream"] = b"next upstream release"
    assert not download_file(url, str(target), use_cache=False)
    assert target.read_bytes() == b"first upstream release"
    caplog.clear()
    assert download_file(url, str(target), use_cache=False, refresh_mutable=True)
    assert target.read_bytes() == b"next upstream release"
    assert "trust-on-first-use" in caplog.text
    assert download_file(url, str(target), use_cache=False)


def test_2424_a_refresh_refusing_a_swapped_partial_keeps_the_previous_download(
    source, mirror_catalog, tmp_path, monkeypatch
):
    entry = mirror_catalog(source, b"mirror snapshot", mutable=True)
    source.statuses["mirror-0"] = 404
    source.files["upstream"] = b"first upstream release"
    url = entry["upstream_url"]
    target = tmp_path / "download"
    assert download_file(url, str(target), use_cache=False)
    manifest = target.with_name("download.download.json")
    recorded = manifest.read_bytes()
    source.files["upstream"] = b"next upstream release"
    partial = Path(f"{target}.partial")
    require_held = downloads.require_held

    def swap_after_check(staged, path, dest, **kwargs):
        # Another file takes the partial's name between the check and the rename.
        require_published = require_held(staged, path, dest, **kwargs)
        other = tmp_path / "other"
        other.write_bytes(b"another file")
        other.replace(partial)
        return require_published

    monkeypatch.setattr(downloads, "require_held", swap_after_check)

    assert not download_file(url, str(target), use_cache=False, refresh_mutable=True)

    assert target.read_bytes() == b"first upstream release"
    assert manifest.read_bytes() == recorded
    assert partial.read_bytes() == b"another file"


@pytest.mark.parametrize(
    ("mirror", "split"),
    [(True, None), (True, 4), (False, None)],
    ids=["mirror-resume", "later-part-resume", "upstream-resume"],
)
def test_1046_interrupted_download_resumes_its_original_source(
    source, mirror_catalog, tmp_path, mirror, split
):
    payload = bytes(range(256)) * 3000
    entry = mirror_catalog(source, payload, split=split)
    target = tmp_path / "download"
    cancel = threading.Event()

    def interrupt(done, total, speed):
        if done >= 256 * 1024:
            cancel.set()

    assert not download_file(
        entry["upstream_url"],
        str(target),
        interrupt,
        cancel,
        use_cache=False,
        use_mirrors=mirror,
    )
    partial = (
        Path(str(target) + f".mirror/part{1 if split else 0:04d}.partial")
        if mirror
        else Path(str(target) + ".partial")
    )
    received = partial.stat().st_size
    first_part_gets = source.get_paths.count("mirror-0")
    assert 0 < received < len(payload)
    assert not target.exists()
    cancel.clear()
    assert download_file(
        entry["upstream_url"], str(target), cancel_event=cancel, use_cache=False
    )
    assert target.read_bytes() == payload
    if mirror and split:
        assert first_part_gets > 0
        assert source.get_paths.count("mirror-0") == first_part_gets
    assert f"bytes={received}-" in source.gets()
    assert set(source.paths) == (
        ({"mirror-0", "mirror-1"} if split else {"mirror-0"})
        if mirror
        else {"upstream"}
    )
    assert not partial.exists()
    assert not Path(str(partial) + ".source").exists()
    assert not Path(str(target) + ".mirror").exists()


@pytest.mark.parametrize(
    "damage", ["torn-tail", "corrupt-first", "corrupt-second", "extra-tail"]
)
def test_1046_resume_verifies_assembled_prefix_before_skipping_parts(
    source, mirror_catalog, tmp_path, damage
):
    payload = b"first part and the rest of the resource"
    entry = mirror_catalog(source, payload, split=10)
    target = tmp_path / "download"
    work = Path(str(target) + ".mirror")
    work.mkdir()
    if damage == "torn-tail":
        saved = payload[:15]
    elif damage == "extra-tail":
        saved = payload + b"uncommitted trailing bytes"
    else:
        index = 0 if damage == "corrupt-first" else 12
        saved = payload[:index] + b"!" + payload[index + 1 :]
    (work / "assembled").write_bytes(saved)
    assert download_file(entry["upstream_url"], str(target), use_cache=False)
    assert target.read_bytes() == payload
    expected_gets = {
        "torn-tail": ["mirror-1"],
        "extra-tail": [],
        "corrupt-first": ["mirror-0", "mirror-1"],
        "corrupt-second": ["mirror-1"],
    }
    assert source.get_paths == expected_gets[damage]
    assert not work.exists()


@pytest.mark.parametrize(
    ("mode", "complete"), [("off", True), ("low", True), ("off", False)]
)
def test_1591_verified_mirror_staging_can_publish_without_network(
    source, mirror_catalog, tmp_path, mode, complete
):
    data = b"first part, then the rest"
    entry = mirror_catalog(source, data, split=10)
    target = tmp_path / "download"
    work = tmp_path / "download.mirror"
    work.mkdir()
    (work / "assembled").write_bytes(data[:10])
    if complete:
        (work / "part0001").write_bytes(data[10:])

    with network_options(mode, False):
        if complete:
            assert download_file(entry["upstream_url"], str(target), use_cache=False)
            assert target.read_bytes() == data
        else:
            with pytest.raises(NetworkRestricted, match="--network off"):
                download_file(entry["upstream_url"], str(target), use_cache=False)
            assert not target.exists()
            assert (work / "assembled").read_bytes() == data[:10]
    assert not source.requests


@pytest.mark.parametrize("available", [True, False])
def test_1046_restricted_resource_never_uses_even_an_accidental_mirror(
    source, mirror_catalog, tmp_path, caplog, available
):
    entry = mirror_catalog(source, b"licensed upstream data", allowed=False)
    if not available:
        source.statuses["upstream"] = 404
    target = tmp_path / "download"
    assert (
        download_file(entry["upstream_url"], str(target), use_cache=False) is available
    )
    assert source.paths and set(source.paths) == {"upstream"}
    if available:
        assert target.read_bytes() == b"licensed upstream data"
    else:
        assert not target.exists()
        assert "UPSTREAM_ONLY" in caplog.text and "Non-commercial" in caplog.text


def test_1046_cancelling_mirror_never_starts_upstream(source, mirror_catalog, tmp_path):
    entry = mirror_catalog(source, b"resource")
    cancel = threading.Event()
    cancel.set()
    assert not download_file(
        entry["upstream_url"], str(tmp_path / "download"), cancel_event=cancel
    )
    assert not source.paths


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize("corrupt_second_part", [False, True])
def test_1046_gnomad_stream_restarts_without_duplicate_af_rows(
    source, mirror_catalog, tmp_path, monkeypatch, corrupt_second_part
):
    vcf = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        '##INFO=<ID=AF_joint,Number=A,Type=Float,Description="AF">\n'
        '##INFO=<ID=AF_grpmax_joint,Number=A,Type=Float,Description="grpmax AF">\n'
        '##INFO=<ID=nhomalt_joint,Number=A,Type=Integer,Description="homozygotes">\n'
        '##INFO=<ID=fafmax_faf95_max_joint,Number=A,Type=Float,Description="grpmax FAF95">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t.\tPASS\t"
        "AF_joint=0.25;AF_grpmax_joint=0.5;nhomalt_joint=1;fafmax_faf95_max_joint=0.125\n"
        "chr1\t200\t.\tC\tT\t.\tPASS\tAF_joint=0.5\n"
    )
    data = gzip.compress(vcf.encode())
    entry = mirror_catalog(source, data, split=len(data) // 2)
    if corrupt_second_part:
        source.files["mirror-1"] = b"broken"
    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_URL", entry["upstream_url"])
    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_CONTIGS", ["chr1"])
    assert gnomad_af.build_gnomad_af(
        str(tmp_path / "library"), workers=1, attempts=1, download=True
    )
    table = tmp_path / "library/downloads/gnomad_hg38.tsv.gz"
    with gzip.open(table, "rt", encoding="utf-8") as output:
        assert output.read().splitlines()[-2:] == [
            "chr1\t100\tA\tG\t0.25\t0.5\t1\t0.125",
            "chr1\t200\tC\tT\t0.5\t.\t.\t.",
        ]
    assert ("upstream" in source.paths) is corrupt_second_part
    assert table.with_suffix(table.suffix + ".tbi").is_file()


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize("catalogued", [True, False])
def test_1591_gnomad_resumes_saved_contigs_offline(
    source, mirror_catalog, tmp_path, monkeypatch, catalogued
):
    entry = mirror_catalog(source, b"published contig bytes", allowed=catalogued)
    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_URL", entry["upstream_url"])
    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_CONTIGS", ["chr1"])
    library = tmp_path / "library"
    parts = library / "downloads" / f".gnomad_hg38_parts_v{gnomad_af._TABLE_SCHEMA}"
    parts.mkdir(parents=True)
    row = b"chr1\t100\tA\tG\t0.25\t0.5\t1\t0.125\n"
    plain = tmp_path / "chr1.tsv"
    plain.write_bytes(row)
    part_gz = parts / "chr1.tsv.gz"
    pysam = _get_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            pysam.tabix_compress(str(plain), str(part_gz), force=True)
    else:
        with part_gz.open("wb") as part:
            run_command(["bgzip", "-c", str(plain)], stdout=part)

    with network_options("off", False):
        assert gnomad_af.build_gnomad_af(str(library), workers=1, download=True)
    table = library / "downloads" / "gnomad_hg38.tsv.gz"
    result = run_command(["tabix", str(table), "chr1:100-100"], capture_output=True)
    assert result.stdout.encode() == row
    assert not source.requests


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("mode", "location"),
    [("off", "staged"), ("low", "staged"), ("off", "cache"), ("off", "missing")],
)
def test_1591_gnomad_mirror_feeder_only_requires_network_for_missing_raw_parts(
    source, mirror_catalog, tmp_path, monkeypatch, caplog, mode, location
):
    vcf = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        '##INFO=<ID=AF_joint,Number=A,Type=Float,Description="AF">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t.\tPASS\tAF_joint=0.25\n"
    )
    data = gzip.compress(vcf.encode())
    split = len(data) // 2
    entry = mirror_catalog(source, data, split=split)
    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_URL", entry["upstream_url"])
    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_CONTIGS", ["chr1"])
    library = tmp_path / "library"
    parts = library / "downloads" / f".gnomad_hg38_parts_v{gnomad_af._TABLE_SCHEMA}"
    staging = parts / "chr1.tsv.gz.mirror"
    staging.mkdir(parents=True)
    if location == "cache":
        monkeypatch.setitem(settings, "dev", {"download_cache": True})
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    for index, chunk in enumerate((data[:split], data[split:])):
        part = staging / f"part{index:04d}"
        if location == "missing" and index == 1:
            break
        part.write_bytes(chunk)
        if location == "cache":
            pin = entry["parts"][index]
            dev_download_cache.store_download_in_dev_cache(
                pin["url"], part, checksum_hint=f"sha256:{pin['sha256']}"
            )
            part.unlink()

    result = api.data.get(
        api.DataGetParams(dataset="gnomad", ref=library, release="4.1", network=mode),
        check=False,
    )
    table = library / "downloads/gnomad_hg38.tsv.gz"
    assert not source.requests
    if location == "missing":
        assert result.exit_code == 2
        assert result.error and "--network off" in result.error.message
        assert not table.exists()
        assert not (parts / "chr1.tsv.gz.partial").exists()
        assert (staging / "part0000").read_bytes() == data[:split]
        assert "MIRROR_FALLBACK" not in caplog.text
    else:
        assert result.exit_code == 0
        query = run_command(["tabix", str(table), "chr1:100-100"], capture_output=True)
        assert query.stdout == "chr1\t100\tA\tG\t0.25\t.\t.\t.\n"


@needs_tools("bcftools", "bgzip")
@pytest.mark.parametrize("stall", ["body", "headers", "mirror", "segmented-mirror"])
def test_1213_cancelled_gnomad_disconnects_stalled_download(
    source, mirror_catalog, tmp_path, monkeypatch, stall
):
    data = b"a" * (2 << 20)
    entry = mirror_catalog(source, data, allowed=stall.endswith("mirror"))
    path = "mirror-0" if stall.endswith("mirror") else "upstream"
    if stall == "segmented-mirror":
        source.etags = True
        monkeypatch.setattr(download_progress, "SEGMENTED_SIZE_PROBES_ENABLED", True)
        monkeypatch.setattr(segmented, "ranged_revision", ranged_revision)
        monkeypatch.setattr(segmented, "SEGMENTED_MIN_SIZE", len(data))
    started, release, disconnected = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    cancel = api.CancelToken()
    source.body_pauses[path] = (None if stall == "headers" else 1, started, release)
    source.body_disconnects[path] = disconnected
    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_URL", entry["upstream_url"])
    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_CONTIGS", ["chr1"])
    result = []

    def build():
        result.append(
            api.data.get(
                api.DataGetParams(
                    dataset="gnomad", ref=tmp_path, release="4.1", threads=1
                ),
                cancel=cancel,
                check=False,
            )
        )

    worker = threading.Thread(target=build, daemon=True)
    canceller = threading.Thread(target=cancel.cancel, daemon=True)
    worker.start()
    try:
        assert started.wait(5), "gnomAD did not begin streaming"
        deadline = time.monotonic() + 3
        canceller.start()
        canceller.join(max(0, deadline - time.monotonic()))
        assert not canceller.is_alive(), "gnomAD cancellation request stalled"
        worker.join(max(0, deadline - time.monotonic()))
        assert not worker.is_alive(), "cancelled gnomAD stream did not return promptly"
        assert result[0].exit_code == 130
        assert disconnected.wait(1), "client did not shut down the stalled response"
        assert source.get_paths == [path]
        assert not [file for file in tmp_path.rglob("*.gz*") if file.is_file()]
        if stall.endswith("mirror"):
            assert list(tmp_path.rglob("part0000.partial*"))
        if stall == "segmented-mirror":
            assert source.gets() == [f"bytes=0-{len(data) - 1}"]
            assert list(tmp_path.rglob("part0000.partial.segments"))
    finally:
        release.set()
        worker.join(5)
        if canceller.ident is not None:
            canceller.join(5)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX SIGTERM")
@needs_tools("bcftools", "bgzip", "tabix")
def test_1213_cli_sigterm_disconnects_gnomad(source, tmp_path):
    source.files["upstream"] = b"a" * (2 << 20)
    started, release, disconnected = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    source.body_pauses["upstream"] = (None, started, release)
    source.body_disconnects["upstream"] = disconnected
    script = (
        "import sys; from wgsextract_cli.core import gnomad_af; "
        "from wgsextract_cli.main import main; "
        "gnomad_af.GNOMAD_V4_URL = sys.argv[1]; "
        "gnomad_af.GNOMAD_V4_CONTIGS = ['chr1']; main(sys.argv[2:])"
    )
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            source.url_for("upstream"),
            "data",
            "get",
            "gnomad",
            "--release",
            "4.1",
            "--threads",
            "1",
            "--ref",
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as cli:
        try:
            assert started.wait(10), (
                f"gnomAD did not request the VCF (exit {cli.poll()})"
            )
            cli.send_signal(signal.SIGTERM)
            assert cli.wait(timeout=4) == 128 + signal.SIGTERM
            assert disconnected.wait(1), "CLI left the stalled response open"
            assert source.get_paths == ["upstream"]
        finally:
            release.set()
            if cli.poll() is None:
                cli.kill()


def test_1046_pr_code_only_edits_probe_no_unrelated_hosts():
    before = {
        "https://upstream/stable-v1": {},
        "https://mirror/a": {"sha256": "a", "size": 2},
    }
    assert checks.changed_urls(before, dict(before)) == {}
    after = {
        "https://upstream/stable-v2": {},
        "https://mirror/a": {"sha256": "b", "size": 2},
    }
    assert checks.changed_urls(before, after) == after


def test_1046_snapshot_resolves_all_contigs_and_keeps_restricted_sources():
    urls = checks.snapshot(checks.ROOT)
    assert all(
        gnomad_af.GNOMAD_V4_URL.format(contig=c) in urls
        for c in gnomad_af.GNOMAD_V4_CONTIGS
    )
    for entry in resource_mirrors.resources().values():
        assert entry["upstream_url"] in urls


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize("licence", ["Public data", "CC0-1.0", "CC-BY-4.0"])
def test_1046_publisher_splits_records_and_keeps_attribution(
    source, tmp_path, monkeypatch, truncated, licence
):
    monkeypatch.setattr(transfer.time, "sleep", lambda seconds: None)
    payload = b"redistributable source bytes"
    source.files.update(upstream=payload, licence=b"Public data source licence")
    entry = {
        "id": "public-data",
        "redistributable": True,
        "upstream_url": source.url_for("upstream"),
        "licence": licence,
        "licence_url": source.url_for("licence"),
        "attribution": "Synthetic contributor",
        "reason": "Unrestricted",
        "version": "1.2.3",
    }
    release = {}

    def github(*args):
        # GitHub is the true external boundary; exercise real HTTP and file IO.
        if args[:2] == ("release", "view"):
            return json.dumps({"assets": list(release.values())})
        if args[:2] == ("release", "upload"):
            path = Path(args[3])
            data = path.read_bytes()
            release[path.name] = {
                "name": path.name,
                "size": len(data),
                "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                "content": data.decode(errors="replace"),
            }
            return ""
        if args[:2] == ("release", "download"):
            directory = Path(args[args.index("--dir") + 1])
            name = args[args.index("--pattern") + 1]
            (directory / name).write_text(release[name]["content"], encoding="utf-8")
            return ""
        pytest.fail(f"Unexpected GitHub operation: {args[:2]}")

    monkeypatch.setattr(publisher, "gh", github)
    monkeypatch.setattr(publisher, "MAX_ASSET_BYTES", 10)
    if licence == "Public data" and not truncated:
        entry.update(upstream_mutable=True, sha256="0" * 64)
    if truncated:
        source.drop_paths.add("upstream")
    record = publisher.publish(entry, "download-resources-test", tmp_path / "publish")
    if truncated:
        assert ("GET", "bytes=5-9") in source.requests
    assert record["sha256"] == hashlib.sha256(payload).hexdigest()
    assert record["size"] == len(payload) and record["retrieved_at"]
    parts = record["parts"]
    assert (
        "".join(release[p["url"].rsplit("/", 1)[-1]]["content"] for p in parts)
        == payload.decode()
    )
    assert all(p["size"] <= 10 for p in parts)
    assert "Synthetic contributor" in release["public-data.NOTICE.txt"]["content"]
    if licence == "Public data":
        assert (
            release["public-data.LICENCE.txt"]["content"]
            == "Public data source licence"
        )
    else:
        assert "licence" not in source.paths
        for suffix, key in (
            ("LICENCE", "licence_snapshot_provenance"),
            ("LEGALCODE", "legalcode_snapshot_provenance"),
        ):
            content = release[f"public-data.{suffix}.txt"]["content"].encode()
            assert hashlib.sha256(content).hexdigest() == record[key]["sha256"]
            assert record[key]["source_url"] and record[key]["retrieved_at"]
    assert not list((tmp_path / "publish").glob("*.part*"))
    assert json.loads(release["public-data.record.json"]["content"]) == record
    before_assets = dict(release)
    before_requests = list(source.paths)
    source.statuses.update(upstream=403, licence=403)
    assert (
        publisher.publish(entry, "download-resources-test", tmp_path / "publish")
        == record
    )
    assert release == before_assets
    assert source.paths == before_requests
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"resources": [entry]}), encoding="utf-8")
    monkeypatch.setattr(publisher, "MANIFEST", manifest)
    publisher.activate(tmp_path / "publish", "download-resources-test")
    activated = json.loads(manifest.read_text(encoding="utf-8"))["resources"][0]
    assert activated["parts"] == record["parts"]
    assert activated["sha256"] == hashlib.sha256(payload).hexdigest()
    manifest.write_text(
        json.dumps({"resources": [dict(entry, redistributable=False)]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="upstream-only"):
        publisher.activate(tmp_path / "publish", "download-resources-test")
    with pytest.raises(ValueError, match="upstream-only"):
        publisher.publish(
            dict(entry, redistributable=False), "download-resources-test", tmp_path
        )


def test_1046_pr_inventory_compares_composed_urls_not_changed_code(tmp_path):
    snapshots = []
    for version in ("1", "2"):
        root = tmp_path / version
        (root / "src").mkdir(parents=True)
        (root / "tests").mkdir()
        (root / "src/urls.py").write_text(f'VERSION = "{version}"\n', encoding="utf-8")
        (root / "tests/test_remote_downloads.py").write_text(
            "from urls import VERSION\n"
            "def _download_urls():\n"
            '    return [f"https://upstream/data-v{VERSION}", "https://outage/unchanged"]\n',
            encoding="utf-8",
        )
        snapshots.append(checks.snapshot(root))
    assert checks.changed_urls(*snapshots) == {"https://upstream/data-v2": {}}


@pytest.mark.parametrize("changed", [None, "checksum", "size"])
def test_1046_nightly_detects_replaced_release_assets(source, monkeypatch, changed):
    source.files["part"] = b"mirrored data"
    digest = hashlib.sha256(b"mirrored data").hexdigest()
    url = "https://github.com/WGSExtract/wgsextract-cli/releases/download/download-resources-test/part"
    metadata = {
        "name": "part",
        "digest": "sha256:" + digest,
        "size": len(b"mirrored data"),
    }
    if changed == "checksum":
        metadata["digest"] = "sha256:" + "0" * 64
    elif changed == "size":
        metadata["size"] += 1
    monkeypatch.setattr(
        checks,
        "urlopen",
        lambda req, timeout: urlopen(source.url_for("part"), timeout=timeout),
    )
    monkeypatch.setattr(
        checks.subprocess,
        "check_output",
        lambda argv, **kwargs: (
            "HTTP/2.0 200 OK\n\n"
            + json.dumps([metadata] if "--paginate" in argv else {"id": 123})
        ),
    )
    checks.github_assets.cache_clear()
    pin = {"sha256": digest, "size": len(b"mirrored data")}
    try:
        if changed:
            with pytest.raises(ValueError, match="MIRROR_INTEGRITY"):
                checks.check_url(url, pin)
        else:
            checks.check_url(url, pin)
    finally:
        checks.github_assets.cache_clear()


@pytest.mark.parametrize("scoped", [True, False])
def test_2247_download_refuses_a_linked_assembled_mirror_file(
    source, mirror_catalog, tmp_path, scoped
):
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.utils import WGSExtractError

    entry = mirror_catalog(source, b"first part and the rest", split=10)
    library = tmp_path / "library"
    target = library / "download"
    work = Path(f"{target}.mirror")
    work.mkdir(parents=True)
    external = tmp_path / "external.tsv"
    external.write_bytes(b"external data")
    try:
        (work / "assembled").symlink_to(external)
    except OSError:
        pytest.skip("symlinks are unavailable")
    scope = read_scope.limited_to_folders([library]) if scoped else nullcontext()
    with scope, pytest.raises(WGSExtractError, match="symbolic link"):
        download_file(entry["upstream_url"], str(target), use_cache=False)
    assert external.read_bytes() == b"external data"
    assert not target.exists()
    assert not source.requests


def test_2247_mirror_chunks_never_truncates_through_a_linked_assembled_file(
    source, mirror_catalog, tmp_path
):
    entry = mirror_catalog(source, b"first part and the rest", split=10)
    work = tmp_path / "download.mirror"
    work.mkdir()
    external = tmp_path / "external.tsv"
    external.write_bytes(b"external data")
    try:
        (work / "assembled").symlink_to(external)
    except OSError:
        pytest.skip("symlinks are unavailable")
    with pytest.raises(resource_mirrors.MirrorError, match="symbolic link"):
        list(resource_mirrors.mirror_chunks(entry, work, assembled=work / "assembled"))
    assert external.read_bytes() == b"external data"
    assert not source.requests


def _hard_link_or_skip(link: Path, target: Path) -> None:
    try:
        os.link(target, link)
    except OSError:
        pytest.skip("hard links are unavailable")


def test_2247_mirror_chunks_never_truncates_a_hard_linked_assembled_file(
    source, mirror_catalog, tmp_path, tmp_path_factory
):
    entry = mirror_catalog(source, b"first part and the rest", split=10)
    work = tmp_path / "download.mirror"
    work.mkdir()
    external = tmp_path_factory.mktemp("outside") / "external.tsv"
    external.write_bytes(b"external data")
    _hard_link_or_skip(work / "assembled", external)
    with pytest.raises(resource_mirrors.MirrorError, match="hard link"):
        list(resource_mirrors.mirror_chunks(entry, work, assembled=work / "assembled"))
    assert external.read_bytes() == b"external data"
    assert not source.requests


def test_2247_download_never_appends_to_a_hard_linked_assembled_file(
    source, mirror_catalog, tmp_path, tmp_path_factory
):
    payload = b"first part and the rest"
    entry = mirror_catalog(source, payload, split=10)
    library = tmp_path / "library"
    target = library / "download"
    work = Path(f"{target}.mirror")
    work.mkdir(parents=True)
    external = tmp_path_factory.mktemp("outside") / "external.tsv"
    external.write_bytes(b"external data")
    _hard_link_or_skip(work / "assembled", external)
    assert download_file(entry["upstream_url"], str(target), use_cache=False)
    assert external.read_bytes() == b"external data"
    assert target.read_bytes() == payload


@pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="needs folder-relative opens"
)
def test_2364_open_staged_refuses_an_ancestor_swapped_after_the_scope_check(
    tmp_path,
):
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.folder_scope import FolderScope

    library = tmp_path / "library"
    ancestor = library / "references"
    staged = ancestor / "download.mirror" / "assembled"
    staged.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "download.mirror").mkdir(parents=True)
    moved = tmp_path / "moved"
    folders = FolderScope([library])
    checks = 0

    def allows(path):
        # A local writer swaps an ancestor for a link to another folder right
        # after the first scope check and puts it back before any later one.
        nonlocal checks
        checks += 1
        if checks == 2:
            ancestor.unlink()
            moved.rename(ancestor)
        allowed = folders.allows(path)
        if checks == 1:
            ancestor.rename(moved)
            try:
                ancestor.symlink_to(outside, target_is_directory=True)
            except OSError:
                moved.rename(ancestor)
                pytest.skip("symlinks are unavailable")
        return allowed

    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    with (
        read_scope.limited_to(allows),
        pytest.raises(resource_mirrors.MirrorError, match="symbolic link"),
    ):
        resource_mirrors._open_staged(staged, flags, "ab")
    assert not list((outside / "download.mirror").iterdir())


def test_2606_resource_mirrors_and_resource_releases_share_manifest_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patching resource_mirrors.MANIFEST + cache_clear() updates pinned_resource() too."""
    from wgsextract_cli.core import resource_releases

    manifest = tmp_path / "resource_mirrors.json"
    entry = {
        "id": "fixture-only-hg38",
        "upstream_url": "https://example.invalid/fixture-only.bin",
        "redistributable": False,
        "upstream_mutable": False,
        "version": "2026-12-14",
        "sha256": "a" * 64,
        "size": 123,
        "licence": "CC0-1.0",
        "licence_url": "https://example.invalid/licence",
        "attribution": "Fixture",
    }
    manifest.write_text(json.dumps({"resources": [entry]}), encoding="utf-8")
    monkeypatch.setattr(resource_mirrors, "MANIFEST", manifest)
    resource_mirrors.resources.cache_clear()
    try:
        assert entry["upstream_url"] in resource_mirrors.resources()
        pinned = resource_releases.pinned_resource("fixture-only", "hg38")
        assert pinned["sha256"] == "a" * 64
        assert pinned["upstream_url"] == entry["upstream_url"]

        # Updating the manifest and clearing _load_manifest invalidates both callers.
        entry["sha256"] = "b" * 64
        manifest.write_text(json.dumps({"resources": [entry]}), encoding="utf-8")
        resource_mirrors._load_manifest.cache_clear()
        assert (
            resource_releases.pinned_resource("fixture-only", "hg38")["sha256"]
            == "b" * 64
        )
    finally:
        monkeypatch.undo()
        resource_mirrors.resources.cache_clear()
