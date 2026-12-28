"""Checksum verification in CLI runs and jobs needs exact cloud-file approval."""

import errno
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import bgzip_index, needs_tools, write_build_vcf
from tests.http_server import serving
from tests.online_only_helpers import _forbid_reads, _offline
from tests.prepared_data import cacheable_tool
from tests.server_helpers import _serve, estimate_adapter, review_download_plan
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.api import (
    DataCheckParams,
    DataGetParams,
    RefGetParams,
    RefStatusParams,
)
from wgsextract_cli.api._specs import _target_cnv_data as giab
from wgsextract_cli.api._specs.annotate import (
    AnnotateGerpParams,
    AnnotatePhylopParams,
)
from wgsextract_cli.cli.online_only import check_reference_inputs
from wgsextract_cli.commands.annotate.annotation_helpers import require_annotation_file
from wgsextract_cli.commands.annotate.deleteriousness import run_gerp
from wgsextract_cli.commands.annotate.population import run_phylop
from wgsextract_cli.commands.call import clair3_models
from wgsextract_cli.commands.data_resources import vep as _vep_resources
from wgsextract_cli.commands.data_resources import vep_rs_cache as vep_rs
from wgsextract_cli.commands.data_resources.datasets import check_gnomad
from wgsextract_cli.commands.data_resources.gtex import run_gtex
from wgsextract_cli.commands.health import target_cnv_data
from wgsextract_cli.commands.ref import genomes, managed_resources
from wgsextract_cli.core import (
    _acmg_data_build,
    _acmg_data_checksums,
    _acmg_data_plan,
    aadr_resources,
    acmg_regions,
    ancestry_reference,
    annotation_resources,
    bigwig_resources,
    dbsnp,
    execution_context,
    gene_map,
    gnomad_sv,
    gtex_data,
    liftover_chains,
    methylation_annotations,
    native_deepvariant,
    pharmcat_resources,
    process_registry,
    read_scope,
    regulatory_data,
    ybrowse,
    ybrowse_grch37,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.liftover_chains import GRCH37_TO_GRCH38_CHAIN
from wgsextract_cli.core.microarray import chm13, coordinates
from wgsextract_cli.core.microarray.site_map import SiteMap
from wgsextract_cli.core.microarray.targets import genome_wide_target_path
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.ref_library import catalog as ref_catalog
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    verify_if_recorded,
)
from wgsextract_cli.core.ref_library.download_resume import read_source, write_source
from wgsextract_cli.core.ref_library.segmented import Revision, saved_revision
from wgsextract_cli.core.resource_mirrors import (
    download_mirror,
    mirror_chunks,
    mirror_for,
)
from wgsextract_cli.core.result_files import fingerprint
from wgsextract_cli.core.results import CommandResult, manifest_path_for
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.job_record import Job, job_timestamp, save_record
from wgsextract_cli.server.job_rerun_plan import describe_rerun
from wgsextract_cli.server.online_only_approval import online_only_digest
from wgsextract_cli.server.operation_specs import find_spec as find
from wgsextract_cli.server.path_guard import PathGuard, RequestError, params_from_json
from wgsextract_cli.server.preflight import estimate

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL: Any = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL
_CACHE_DIR: Path | None = None
_REAL_SPAWN = process_registry.ProcessRegistry.spawn


def _load_pysam() -> Any:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        with _PYSAM_LOCK:
            if _PYSAM_MOD is _PYSAM_SENTINEL:
                try:
                    import pysam as mod
                except ImportError:  # pragma: no cover - Windows/minimal fallback
                    mod = None
                _PYSAM_MOD = mod
    return _PYSAM_MOD


def _is_real_bgzf(path: Path) -> bool:
    """Check RFC 1952 gzip + FEXTRA + BGZF ``BC`` subfield (``slen == 2``)."""
    try:
        with path.open("rb") as fh:
            hdr = fh.read(12)
            if len(hdr) < 12 or hdr[:4] != b"\x1f\x8b\x08\x04":
                return False
            xlen = struct.unpack("<H", hdr[10:12])[0]
            extra = fh.read(xlen)
            if len(extra) < xlen:
                return False
    except OSError:
        return False
    pos = 0
    while pos + 4 <= len(extra):
        si = extra[pos : pos + 2]
        slen = struct.unpack("<H", extra[pos + 2 : pos + 4])[0]
        pos += 4
        if pos + slen > len(extra):
            return False
        if si == b"BC" and slen == 2:
            return True
        pos += slen
    return False


def _resolve_expected_tool(
    exe: str, tool_name: str, *, path_env: str | None, cwd_differs: bool
) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    has_sep = (
        os.sep in exe or "/" in exe or (os.altsep is not None and os.altsep in exe)
    )
    if cwd_differs:
        if has_sep:
            if not Path(exe).is_absolute():
                return None
        elif not path_env or any(
            not entry or not Path(entry).is_absolute()
            for entry in path_env.split(os.pathsep)
        ):
            return None
    try:
        expected = Path(configured).resolve()
        candidate = shutil.which(exe, path=path_env) if not has_sep else exe
        if candidate and Path(candidate).resolve() == expected:
            return expected
    except OSError:
        return None
    return None


def _resolve_arg_path(raw: str, base_cwd: Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else base_cwd / p


def _make_completed(
    cmd: list[str],
    returncode: int,
    stdout_text: str,
    stderr_text: str,
    *,
    stdout_target: Any,
    stderr_target: Any,
    text_mode: bool,
) -> _CompletedProcess:
    if stderr_target == subprocess.STDOUT:
        stdout_text = stdout_text + stderr_text
        stderr_text = ""
        stderr_target = subprocess.DEVNULL
    out_stream, out_data = _deliver_stream(
        stdout_target, stdout_text, text=text_mode, fallback_stream=sys.stdout
    )
    err_stream, err_data = _deliver_stream(
        stderr_target, stderr_text, text=text_mode, fallback_stream=sys.stderr
    )
    return _CompletedProcess(
        cmd,
        returncode,
        out_stream,
        err_stream,
        stdout_data=out_data,
        stderr_data=err_data,
    )


def _try_in_process_htslib(
    cmd: list[str],
    *,
    base_cwd: Path,
    cwd_differs: bool,
    path_env: str | None,
    stdout_target: Any,
    stderr_target: Any,
    stdin_target: Any,
    text_mode: bool,
    encoding: str | None,
) -> _CompletedProcess | None:
    pysam = _load_pysam()
    if pysam is None or stdin_target not in (None, subprocess.DEVNULL):
        return None
    if encoding is not None and encoding.lower().replace("_", "-") not in (
        "utf-8",
        "utf8",
        "ascii",
    ):
        return None
    exe = cmd[0]
    stem = Path(exe).stem.lower()
    if stem == "tabix":
        if (
            _resolve_expected_tool(
                exe, "tabix", path_env=path_env, cwd_differs=cwd_differs
            )
            is None
        ):
            return None
        args = cmd[1:]
        # tabix -l <file>
        if len(args) == 2 and args[0] == "-l" and not args[1].startswith("-"):
            target = _resolve_arg_path(args[1], base_cwd)
            if not target.is_file() or not _is_real_bgzf(target):
                return None
            if not (Path(f"{target}.tbi").is_file() or Path(f"{target}.csi").is_file()):
                return None
            try:
                with _PYSAM_LOCK, pysam.TabixFile(str(target)) as tf:
                    out_text = "".join(f"{c}\n" for c in tf.contigs)
            except (OSError, ValueError, pysam.SamtoolsError):
                return None
            return _make_completed(
                cmd,
                0,
                out_text,
                "",
                stdout_target=stdout_target,
                stderr_target=stderr_target,
                text_mode=text_mode,
            )
        # tabix [-f] -p vcf <file>  OR  tabix [-f] -s1 -b2 -e2 <file>
        force = False
        idx = 0
        if idx < len(args) and args[idx] == "-f":
            force = True
            idx += 1
        rem = args[idx:]
        is_vcf_idx = (
            len(rem) == 3
            and rem[0] == "-p"
            and rem[1] == "vcf"
            and not rem[2].startswith("-")
        )
        is_tsv_idx = (
            len(rem) == 4
            and rem[:3] == ["-s1", "-b2", "-e2"]
            and not rem[3].startswith("-")
        )
        if is_vcf_idx or is_tsv_idx:
            target = _resolve_arg_path(rem[-1], base_cwd)
            if not target.is_file() or not _is_real_bgzf(target):
                return None
            out_tbi = Path(f"{target}.tbi")
            if out_tbi.exists() and not force:
                return None
            staged_out: Path | None = None
            try:
                fd, tmp_name = tempfile.mkstemp(
                    dir=str(target.parent), prefix=".wgse_tbi_", suffix=".tbi"
                )
                staged_out = Path(tmp_name)
                os.close(fd)
                with _PYSAM_LOCK:
                    if is_vcf_idx:
                        pysam.tabix_index(
                            str(target),
                            preset="vcf",
                            force=True,
                            index=str(staged_out),
                        )
                    else:
                        pysam.tabix_index(
                            str(target),
                            seq_col=0,
                            start_col=1,
                            end_col=1,
                            force=True,
                            index=str(staged_out),
                        )
                os.replace(staged_out, out_tbi)
                staged_out = None
            except (OSError, ValueError, pysam.SamtoolsError):
                return None
            finally:
                if staged_out is not None:
                    staged_out.unlink(missing_ok=True)
            return _make_completed(
                cmd,
                0,
                "",
                "",
                stdout_target=stdout_target,
                stderr_target=stderr_target,
                text_mode=text_mode,
            )
        return None

    if stem == "bcftools":
        if (
            _resolve_expected_tool(
                exe, "bcftools", path_env=path_env, cwd_differs=cwd_differs
            )
            is None
        ):
            return None
        args = cmd[1:]
        # Only exact read-only query: bcftools query -f '%CHROM\t%POS\t%REF\t%ALT\n' <vcf>
        if (
            len(args) == 4
            and args[0] == "query"
            and args[1] == "-f"
            and args[2] == "%CHROM\t%POS\t%REF\t%ALT\n"
            and not args[3].startswith("-")
        ):
            target = _resolve_arg_path(args[3], base_cwd)
            if not target.is_file():
                return None
            try:
                with _PYSAM_LOCK, pysam.VariantFile(str(target)) as vf:
                    if len(vf.header.samples) != 1:
                        return None
                    lines = [
                        f"{rec.chrom}\t{rec.pos}\t{rec.ref}\t"
                        f"{','.join(rec.alts) if rec.alts else '.'}\n"
                        for rec in vf
                    ]
            except (OSError, ValueError, pysam.SamtoolsError):
                return None
            return _make_completed(
                cmd,
                0,
                "".join(lines),
                "",
                stdout_target=stdout_target,
                stderr_target=stderr_target,
                text_mode=text_mode,
            )
        return None

    return None


def _shared_basetemp_cache(
    tmp_path_factory: pytest.TempPathFactory, namespace: str
) -> Path:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    return shared_basetemp_cache(tmp_path_factory, namespace)


@pytest.fixture(autouse=True)
def _fast_online_only_checksum_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    global _CACHE_DIR
    _CACHE_DIR = _shared_basetemp_cache(tmp_path_factory, "online_only_checksums")

    def _spawn_in_process(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Any,
        *,
        new_group: bool = True,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            factory is not None
            or kwargs.get("shell")
            or kwargs.get("executable") is not None
            or not isinstance(command, Sequence)
            or isinstance(command, (str, bytes))
            or len(command) < 2
            or not isinstance(command[0], str)
        ):
            return _REAL_SPAWN(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )
        env = kwargs.get("env")
        if env is not None:
            if not isinstance(env, Mapping) or not isinstance(env.get("PATH"), str):
                return _REAL_SPAWN(
                    self, key, command, new_group=new_group, factory=factory, **kwargs
                )
            path_env: str | None = env["PATH"]
        else:
            path_env = os.environ.get("PATH")
        proc_cwd = Path.cwd().resolve()
        raw_cwd = kwargs.get("cwd")
        if raw_cwd is not None:
            cwd_path = Path(os.fspath(raw_cwd))
            if not cwd_path.is_dir():
                return _REAL_SPAWN(
                    self, key, command, new_group=new_group, factory=factory, **kwargs
                )
            base_cwd = cwd_path.resolve()
            cwd_differs = base_cwd != proc_cwd
        else:
            base_cwd = proc_cwd
            cwd_differs = False
        try:
            cmd = [os.fspath(part) for part in command]
        except TypeError:
            return _REAL_SPAWN(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )
        if not all(isinstance(part, str) for part in cmd):
            return _REAL_SPAWN(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )
        text_mode = bool(
            kwargs.get("text")
            or kwargs.get("universal_newlines")
            or kwargs.get("encoding") is not None
            or kwargs.get("errors") is not None
        )
        completed = _try_in_process_htslib(
            cmd,
            base_cwd=base_cwd,
            cwd_differs=cwd_differs,
            path_env=path_env,
            stdout_target=kwargs.get("stdout"),
            stderr_target=kwargs.get("stderr"),
            stdin_target=kwargs.get("stdin"),
            text_mode=text_mode,
            encoding=kwargs.get("encoding"),
        )
        if completed is not None:
            return completed
        return _REAL_SPAWN(
            self, key, command, new_group=new_group, factory=factory, **kwargs
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn_in_process)
    install_session_probe_cache(
        monkeypatch, tmp_path_factory, trusted_spawns=(_spawn_in_process,)
    )


def _bgzip_bytes(plain_bytes: bytes, dest: Path) -> None:
    plain_lf = plain_bytes.replace(b"\r\n", b"\n")
    pysam = _load_pysam()
    if pysam is not None:
        raw = dest.with_name(f".{dest.name}.{uuid4().hex}.plain")
        try:
            raw.write_bytes(plain_lf)
            pysam.tabix_compress(str(raw), str(dest), force=True)
        finally:
            raw.unlink(missing_ok=True)
        return
    bgzip = get_tool_path("bgzip") or "bgzip"
    raw = dest.with_name(f".{dest.name}.{uuid4().hex}.plain")
    try:
        raw.write_bytes(plain_lf)
        with dest.open("wb") as stream:
            run_command([bgzip, "-c", str(raw)], stdout=stream)
    finally:
        raw.unlink(missing_ok=True)


def _cached_bgzip_indexed(
    plain_bytes: bytes,
    target: Path,
    *,
    is_vcf: bool,
    with_csi: bool = False,
) -> Path:
    """Create a BGZF-compressed VCF/TSV plus ``.tbi`` (and optional ``.csi``)."""
    plain_lf = plain_bytes.replace(b"\r\n", b"\n")
    cache_root = _CACHE_DIR
    suffixes = (".tbi", ".csi") if with_csi else (".tbi",)

    def _build_at(out_gz: Path) -> None:
        pysam = _load_pysam()
        if pysam is not None:
            _bgzip_bytes(plain_lf, out_gz)
            if is_vcf:
                pysam.tabix_index(str(out_gz), preset="vcf", force=True)
            else:
                pysam.tabix_index(
                    str(out_gz), seq_col=0, start_col=1, end_col=1, force=True
                )
            if with_csi:
                pysam.tabix_index(
                    str(out_gz),
                    seq_col=0,
                    start_col=1,
                    end_col=1,
                    csi=True,
                    force=True,
                )
            return
        plain_tmp = out_gz.with_name(f".{out_gz.name}.{uuid4().hex}.plain")
        plain_tmp.write_bytes(plain_lf)
        try:
            if is_vcf:
                bgzip_index(plain_tmp, out_gz)
            else:
                bgzip = get_tool_path("bgzip") or "bgzip"
                tabix = get_tool_path("tabix") or "tabix"
                with out_gz.open("wb") as stream:
                    run_command([bgzip, "-c", str(plain_tmp)], stdout=stream)
                run_command([tabix, "-s", "1", "-b", "2", "-e", "2", str(out_gz)])
            if with_csi:
                tabix = get_tool_path("tabix") or "tabix"
                run_command([tabix, "-C", "-s", "1", "-b", "2", "-e", "2", str(out_gz)])
        finally:
            plain_tmp.unlink(missing_ok=True)

    if cache_root is None:
        _build_at(target)
        return target

    key_data = (
        f"v1:{'vcf' if is_vcf else 'tsv'}:{'csi' if with_csi else 'tbi'}:".encode()
        + plain_lf
    )
    digest = hashlib.sha256(key_data).hexdigest()[:16]
    entry = cache_root / digest
    ready = entry / ".ready"
    cached_gz = entry / ("payload.vcf.gz" if is_vcf else "payload.tsv.gz")
    if not ready.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not ready.is_file():
                staging = entry.with_name(f".{entry.name}.{uuid4().hex}.tmp")
                staging.mkdir(parents=True, exist_ok=True)
                try:
                    staged_gz = staging / cached_gz.name
                    _build_at(staged_gz)
                    entry.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(staged_gz, cached_gz)
                    for ext in suffixes:
                        shutil.copy2(
                            Path(f"{staged_gz}{ext}"), Path(f"{cached_gz}{ext}")
                        )
                    ready_tmp = entry / f".ready.{uuid4().hex}"
                    ready_tmp.write_bytes(b"ok\n")
                    os.replace(ready_tmp, ready)
                finally:
                    try:
                        shutil.rmtree(staging)
                    except FileNotFoundError:
                        pass
    shutil.copy2(cached_gz, target)
    for ext in suffixes:
        shutil.copy2(Path(f"{cached_gz}{ext}"), Path(f"{target}{ext}"))
    return target


def _verify_with_consent(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    verify: Callable[[], object],
    expected: object,
) -> None:
    with monkeypatch.context() as patch, execution_context.bound(server_job=True):
        _offline(patch, path)
        attempts = _forbid_reads(patch, {path})
        with pytest.raises(OnlineOnlyError, match="Make .* available on this device"):
            verify()
        with (
            execution_context.bound(
                approved_online_only=frozenset(
                    {execution_context.online_only_key(path.parent)}
                )
            ),
            pytest.raises(OnlineOnlyError, match="Make .* available on this device"),
        ):
            verify()
        assert attempts == []
    approved = frozenset({execution_context.online_only_key(path)})
    with monkeypatch.context() as patch, execution_context.bound(cli_run=True):
        _offline(patch, path)
        attempts = _forbid_reads(patch, {path})
        with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH"):
            verify()
        assert attempts == []
    # Some verifiers recreate the retained input. Mark its current generation
    # separately for each attempt.
    for scope in ("cli_run", "server_job"):
        with (
            monkeypatch.context() as patch,
            execution_context.bound(approved_online_only=approved, **{scope: True}),
        ):
            _offline(patch, path)
            assert verify() == expected


def test_cadd_published_md5_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    # Indel data/index are already installed. The retained SNV table has no
    # receipt or index, as when a run was interrupted before fetching its index.
    for name in ("cadd_indel_hg38.tsv.gz", "cadd_indel_hg38.tsv.gz.tbi"):
        (downloads / name).touch()
    table = downloads / "cadd_hg38.tsv.gz"
    data = b"synthetic CADD table"
    table.write_bytes(data)
    digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    lookups = []

    def checksum_response(url: str, *, timeout: int) -> io.BytesIO:
        lookups.append(url)
        return io.BytesIO(digest.encode())

    monkeypatch.setattr(annotation_resources, "urlopen", checksum_response)
    monkeypatch.setattr(annotation_resources, "download_file", lambda *a, **kw: True)
    with execution_context.bound(network_mode="full"):
        _verify_with_consent(
            monkeypatch,
            table,
            lambda: annotation_resources.download_cadd(str(tmp_path)),
            True,
        )
    assert (
        lookups
        == [
            f"{annotation_resources.CADD_BASE_URL}/GRCh38/{annotation_resources.CADD_SNV_FILE}.md5"
        ]
        * 2
    )
    assert table.read_bytes() == data


@pytest.mark.parametrize(
    "check", ["dbsnp", "vep-md5", "vep-bsd", "acmg-digests", "acmg-bsd", "acmg-sha256"]
)
def test_publisher_checksum_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    path = tmp_path / "reference"
    path.write_bytes(b"A")
    md5 = hashlib.md5(b"A", usedforsecurity=False).hexdigest()
    sha256 = hashlib.sha256(b"A").hexdigest()
    if check == "vep-bsd":
        # Exercise the BSD Python fallback even if the host has cksum or sum.
        monkeypatch.setenv("PATH", str(tmp_path))
    checks: dict[str, tuple[Callable[[], object], object]] = {
        "dbsnp": (lambda: dbsnp._verify_sha256(path, sha256, path.name), None),
        "vep-md5": (lambda: vep_rs._check_download(path, md5, path.name), None),
        "vep-bsd": (lambda: _vep_resources.calculate_bsd_sum(str(path)), (65, 1)),
        "acmg-digests": (lambda: _acmg_data_checksums.digests(path), (sha256, md5)),
        "acmg-bsd": (lambda: _acmg_data_checksums.bsd_sum(path), (65, 1)),
        "acmg-sha256": (lambda: _acmg_data_build._sha256(path), sha256),
    }
    verify, expected = checks[check]
    _verify_with_consent(monkeypatch, path, verify, expected)


def test_vep_gunzip_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, dest = tmp_path / "source.gz", tmp_path / "dest"
    source.write_bytes(gzip.compress(b"source"))

    def unpack() -> bytes:
        vep_rs._gunzip(source, dest)
        return dest.read_bytes()

    _verify_with_consent(monkeypatch, source, unpack, b"source")


def _write_gtex_track(table: Path) -> tuple[Path, str]:
    table.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(table)) as db:
        db.executescript(
            "PRAGMA user_version=1; "
            "CREATE TABLE association (chrom, pos, ref, alt, ordinal, tissue, gene, gene_name, cs, pip, afc); "
            "INSERT INTO association VALUES ('1', 1, 'A', 'C', 0, 'Liver', 'gene', 'G', 1, 1, 1);"
        )
    receipt = gtex_data.receipt_path(table)
    digest = hashlib.sha256(table.read_bytes()).hexdigest()
    receipt.write_text(
        json.dumps({**gtex_data._source(None), "database_sha256": digest}),
        encoding="utf-8",
    )
    return receipt, digest


def test_2536_ref_gtex_cli_approves_only_exact_online_only_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    library = tmp_path / "reference library"
    table = gtex_data.path(str(library))
    receipt, digest = _write_gtex_track(table)
    _offline(monkeypatch, table, receipt)
    monkeypatch.chdir(tmp_path)
    cmd = ["data", "check", "gtex", "--ref", str(library), "--network", "off", "--json"]

    with monkeypatch.context() as patch:
        attempts = _forbid_reads(patch, {table, receipt})
        for approvals in (
            [],
            ["--allow-online-only", str(library)],
            ["--allow-online-only", str(tmp_path / table.name)],
        ):
            code, out, _ = run_cli_in_process([*approvals, *cmd])
            assert code == 2
            message = json.loads(out)["error"]["message"]
            assert "Make " in message and "available on this device first" in message
            assert "--allow-online-only PATH" in message
            assert {str(table), str(receipt)} <= {
                line.strip() for line in message.splitlines()
            }
        assert attempts == []

    table_path = str(table.relative_to(tmp_path))
    with monkeypatch.context() as patch:
        attempts = _forbid_reads(patch, {receipt})
        code, out, _ = run_cli_in_process([*cmd, f"--allow-online-only={table_path}"])
        assert code == 2
        message = json.loads(out)["error"]["message"]
        assert str(receipt) in message
        assert str(table) not in {line.strip() for line in message.splitlines()}
        assert attempts == []

    # Repeatable global options combine even when split across command levels,
    # and approval is scoped to one run — never leaked into context or config.
    from wgsextract_cli.cli import dispatch as cli_dispatch

    real_dispatch = cli_dispatch.dispatch_command
    post_dispatch_state: list[tuple[frozenset[str], bool]] = []

    def _spy_dispatch(*args: Any, **kwargs: Any) -> Any:
        result_val = real_dispatch(*args, **kwargs)
        post_dispatch_state.append(
            (
                execution_context.current().approved_online_only,
                any("online" in key.lower() for key in settings),
            )
        )
        return result_val

    with monkeypatch.context() as patch:
        patch.setattr(cli_dispatch, "dispatch_command", _spy_dispatch)
        code, out, err = run_cli_in_process(
            ["--allow-online-only", table_path, *cmd, f"--allow-online-only={receipt}"]
        )
    assert code == 0, err
    result = json.loads(out)
    assert result["status"] == "ok"
    assert result["details"]["gtex_source"]["database_sha256"] == digest
    assert post_dispatch_state == [(frozenset(), False)]

    # Approval is scoped to one run, never saved in config or process state.
    code, _, _ = run_cli_in_process(cmd)
    assert code == 2


@needs_tools("bcftools", "bgzip", "tabix")
def test_2536_annotate_gtex_does_not_require_approval_for_sample_or_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = write_build_vcf(tmp_path / "sample.vcf")
    sample_path = _cached_bgzip_indexed(
        plain.read_bytes(), tmp_path / "sample.vcf.gz", is_vcf=True
    )
    plain.unlink()
    sample = str(sample_path)
    library = tmp_path / "reference"
    _write_gtex_track(gtex_data.path(str(library)))
    _offline(monkeypatch, Path(sample), Path(f"{sample}.tbi"))

    code, out, err = run_cli_in_process(
        [
            "annotate",
            "gtex",
            "--input",
            sample,
            "--ref",
            str(library),
            "--outdir",
            str(tmp_path / "annotated"),
            "--network",
            "off",
            "--json",
        ]
    )

    assert code == 0, err
    assert json.loads(out)["status"] == "ok"
    assert (tmp_path / "annotated" / "gtex_eqtl.tsv").is_file()


@pytest.mark.parametrize(
    "cloud_file,verify_digest", [("receipt", False), ("table", False), ("table", True)]
)
def test_gtex_open_track_requires_exact_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cloud_file: str,
    verify_digest: bool,
) -> None:
    table = tmp_path / "gtex.sqlite"
    receipt, digest = _write_gtex_track(table)

    def verify() -> object:
        with gtex_data.open_track(table, verify=verify_digest) as (db, source):
            return db.execute("SELECT tissue FROM association").fetchone(), source[
                "database_sha256"
            ]

    _verify_with_consent(
        monkeypatch,
        receipt if cloud_file == "receipt" else table,
        verify,
        (("Liver",), digest),
    )


@pytest.mark.parametrize(
    "action,cloud_file",
    [("provenance", "receipt"), ("provenance", "table"), ("snapshot", "index")],
)
def test_screen_track_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, cloud_file: str
) -> None:
    table = tmp_path / "screen.bed.gz"
    table.write_bytes(b"table")
    index = regulatory_data.index(table)
    index.write_bytes(b"index")
    receipt = regulatory_data.marker(table)
    source = {
        "release": regulatory_data.LABEL,
        "build": regulatory_data.BUILD,
        "origin": "upstream",
        "source_sha256": regulatory_data.SHA256,
        "source_url": regulatory_data.URL,
        "bed_sha256": hashlib.sha256(b"table").hexdigest(),
        "index_sha256": hashlib.sha256(b"index").hexdigest(),
    }
    receipt.write_text(json.dumps(source), encoding="utf-8")

    def verify() -> object:
        if action == "provenance":
            return regulatory_data.provenance(table, verify=True)
        with regulatory_data.snapshot(table, tmp_path) as (staged, provenance):
            assert regulatory_data.index(staged).read_bytes() == b"index"
            return provenance

    _verify_with_consent(
        monkeypatch,
        {"table": table, "index": index, "receipt": receipt}[cloud_file],
        verify,
        source,
    )


@pytest.fixture(scope="module")
def _chm13_catalogue() -> chm13.CHM13Catalogue:
    """Reference contig profile from the packaged CHM13 manifest.

    ``validate_chm13_reference`` checks only the reference contigs and file
    digests, so tests do not need to decode the 3M-row site map.
    """
    from array import array
    from types import MappingProxyType

    manifest_path = (
        Path(chm13.__file__).resolve().parents[2]
        / "assets/microarray/chm13/v2/manifest.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    profile = manifest["provenance"]["native_reference"]
    contigs = {
        row["name"]: chm13.ReferenceContig(row["length"], row["md5"])
        for row in profile["contigs"]
    }
    chrY_variants = {
        row["md5"]: row["masking"] for row in profile.get("chrY_variants", [])
    }
    par = tuple(
        chm13.PARInterval(row["chrom"], row["start0"], row["end0"])
        for row in profile["par_intervals"]
    )
    empty_map = SiteMap(
        (),
        (),
        MappingProxyType({}),
        array("B"),
        array("I"),
        array("B"),
        array("I"),
        array("B"),
        array("I"),
    )
    return chm13.CHM13Catalogue(
        empty_map,
        MappingProxyType(contigs),
        MappingProxyType(
            {row["name"]: row["length"] for row in manifest["source_contigs"]}
        ),
        par,
        profile["sha256"],
        profile["fai_sha256"],
        profile["gzi_sha256"],
        chrY_variants=MappingProxyType(chrY_variants),
    )


@pytest.mark.parametrize("cloud_file", ["fasta", "fai", "gzi"])
def test_validate_chm13_reference_checks_each_asset_with_exact_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cloud_file: str,
    _chm13_catalogue: chm13.CHM13Catalogue,
) -> None:
    catalogue = _chm13_catalogue
    fasta = tmp_path / "ref.fa.gz"
    paths = {"fasta": fasta, "fai": Path(f"{fasta}.fai"), "gzi": Path(f"{fasta}.gzi")}
    data = {
        "fasta": b">chr1\nA\n",
        "fai": "".join(
            f"{name}\t{contig.length}\t0\t1\t2\n"
            for name, contig in catalogue.contigs.items()
        ).encode(),
        "gzi": struct.pack("<Q", 0),
    }
    for name, path in paths.items():
        path.write_bytes(data[name])
    catalogue = replace(
        catalogue,
        **{
            f"{name}_sha256": hashlib.sha256(body).hexdigest()
            for name, body in data.items()
        },
    )
    _verify_with_consent(
        monkeypatch,
        paths[cloud_file],
        lambda: chm13.validate_chm13_reference(fasta, catalogue),
        {name: name for name in catalogue.contigs},
    )


def test_project_coordinates_requires_exact_chain_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = tmp_path / "test.chain"
    chain.write_text(
        "chain 1 chr1 100 + 0 100 chr1 100 + 0 100 1\n100\n", encoding="ascii"
    )

    def verify() -> object:
        rows, counts = coordinates.project_coordinates(
            [("chr1", 12)], str(chain), str(tmp_path)
        )
        return list(rows), counts.lifted

    _verify_with_consent(
        monkeypatch, chain, verify, ([coordinates.Projection(0, "chr1", 12, False)], 1)
    )


@pytest.mark.parametrize("track", ["phylop", "gerp"])
def test_verify_catalog_bigwig_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, track: str
) -> None:
    path = tmp_path / f"{track}_hg38.bw"
    data = b"synthetic pinned bigwig"
    path.write_bytes(data)
    url = (
        bigwig_resources.PHYLOP_URLS
        if track == "phylop"
        else bigwig_resources.GERP_URLS
    )["hg38"]
    pin = mirror_for(url)
    assert pin is not None
    monkeypatch.setitem(pin, "sha256", hashlib.sha256(data).hexdigest())
    _verify_with_consent(
        monkeypatch,
        path,
        lambda: bigwig_resources.verify_catalog_bigwig(path, url),
        True,
    )


def test_detailed_mask_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(settings, "reference_library", str(tmp_path))
    data = gzip.compress(b"chr1\t10\t30\n")
    digest = hashlib.sha256(data).hexdigest()
    monkeypatch.setitem(giab.DIGESTS, "hg38", (digest, digest))
    cache = giab.mask_cache()
    cache.mkdir(parents=True)
    paths = [cache / name for name, _, _ in giab.giab_tracks("hg38")]
    for path in paths:
        path.write_bytes(data)
    _verify_with_consent(
        monkeypatch,
        paths[0],
        lambda: target_cnv_data._detailed_mask("hg38").intervals,
        {"1": [(10, 30)]},
    )


def test_ensure_pharmcat_reference_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_pharmcat_resources import reference_archive

    fasta = pharmcat_resources.REFERENCE_FASTA
    data = reference_archive(
        {
            fasta: b"reference",
            fasta + ".fai": b"chr1\t1\t0\t1\t2\n",
            fasta + ".gzi": struct.pack("<Q", 0),
        }
    )
    monkeypatch.setattr(
        pharmcat_resources, "REFERENCE_SHA256", hashlib.sha256(data).hexdigest()
    )
    archive = tmp_path / pharmcat_resources.REFERENCE_ARCHIVE
    archive.write_bytes(data)

    def verify() -> bytes:
        # Offline at both entry points. Recreate the same archive path after
        # the CLI publishes it so the server exercises the archive too.
        with execution_context.bound(
            network_mode="off",
            allow_downloads=not execution_context.current().server_job,
        ):
            path = Path(pharmcat_resources.ensure_reference(str(tmp_path)))
        installed = path.read_bytes()
        for name in pharmcat_resources.REFERENCE_FILES:
            (tmp_path / name).unlink()
        archive.write_bytes(data)
        return installed

    _verify_with_consent(monkeypatch, archive, verify, b"reference")


@pytest.mark.parametrize("cloud_file", ["source", "marker"])
def test_reuse_staged_vep_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloud_file: str
) -> None:
    source, marker = tmp_path / "source.fa.gz", tmp_path / "source.fa.gz.ok"
    data = b"completed Ensembl download"
    source.write_bytes(data)
    marker.write_text(hashlib.sha256(data).hexdigest(), encoding="ascii")
    _verify_with_consent(
        monkeypatch,
        source if cloud_file == "source" else marker,
        lambda: vep_rs._reuse_staged(source),
        True,
    )


def test_verify_clair3_model_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = tmp_path / "r941_prom_sup_g5014"
    model.mkdir()
    data = b"synthetic Clair3 weights"
    for name in clair3_models.MODEL_FILES:
        (model / name).write_bytes(data)
    monkeypatch.setitem(
        clair3_models.pinned_models(),
        model.name,
        {
            "files": dict.fromkeys(
                clair3_models.MODEL_FILES, hashlib.sha256(data).hexdigest()
            ),
            "url": "https://example.invalid/clair3",
        },
    )
    _verify_with_consent(
        monkeypatch,
        model / clair3_models.MODEL_FILES[0],
        lambda: clair3_models.verify_model(model)["verified"],
        True,
    )


@pytest.mark.parametrize("cloud_file", ["asset", "receipt"])
def test_verify_if_recorded_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloud_file: str
) -> None:
    asset = tmp_path / "managed.vcf.gz"
    asset.write_bytes(b"managed public annotation")
    receipt = _retained_receipt(asset)
    _verify_with_consent(
        monkeypatch,
        asset if cloud_file == "asset" else receipt,
        lambda: verify_if_recorded(asset),
        True,
    )


def test_verify_vep_rs_cache_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    params = DataCheckParams(dataset="vep", vep_cache=tmp_path, engine="vep-rs")
    version = params.version_dir()
    transcript = version / "transcripts" / "1"
    transcript.mkdir(parents=True)
    (version / "info.json").write_text(
        json.dumps({"assembly": params.assembly, "species": params.species}),
        encoding="utf-8",
    )
    path = transcript / "transcripts.json.gz"
    data = gzip.compress(b'{"transcripts": []}')
    path.write_bytes(data)
    (version / "CHECKSUMS.sha256").write_text(
        f"{hashlib.sha256(data).hexdigest()}  {path.relative_to(version).as_posix()}\n",
        encoding="utf-8",
    )
    _verify_with_consent(
        monkeypatch, path, lambda: vep_rs.verify_vep_rs_cache(params), None
    )


def test_installed_gnomad_sv_table_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cat = gnomad_sv.CATALOGUES["sr", "hg38"]
    table = gnomad_sv.folder(str(tmp_path)) / cat.table
    table.parent.mkdir(parents=True)
    data = b"synthetic installed gnomAD table"
    table.write_bytes(data)
    Path(f"{table}.tbi").touch()
    gnomad_sv.receipt_path(table).write_text(
        json.dumps(
            {
                "sources": [source.sha256 for source in cat.files],
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    _verify_with_consent(
        monkeypatch, table, lambda: gnomad_sv.installed_table(str(tmp_path), cat), table
    )


@needs_tools("bgzip", "tabix")
@pytest.mark.parametrize("cloud_file", ["part", "stamp"])
def test_gnomad_sv_install_requires_exact_approval_of_retained_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloud_file: str
) -> None:
    cat = gnomad_sv.CATALOGUES["sr", "hg38"]
    source = replace(cat.files[0], size=1)
    cat = replace(cat, files=(source,))
    root = gnomad_sv.folder(str(tmp_path))
    _, part, stamp, _ = next(gnomad_sv.part_paths(root, cat))
    part.parent.mkdir(parents=True)
    row = b"chr1\t2\t3\tDEL\t2\t0.01\t0.02\tvariant\n"
    _bgzip_bytes(row, part)
    staged = part.read_bytes()
    digests = f"{source.sha256} {hashlib.sha256(staged).hexdigest()}"
    stamp.write_text(digests, encoding="ascii")

    def verify() -> bytes:
        table = gnomad_sv.install(str(tmp_path), cat)
        with gzip.open(table, "rb") as packed:
            last_row = packed.readlines()[-1]
        for path in (table, Path(f"{table}.tbi"), gnomad_sv.receipt_path(table)):
            path.unlink()
        part.parent.mkdir()
        part.write_bytes(staged)
        stamp.write_text(digests, encoding="ascii")
        return last_row

    _verify_with_consent(
        monkeypatch, part if cloud_file == "part" else stamp, verify, row
    )


def test_native_deepvariant_weights_require_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"synthetic DeepVariant weights"
    digests = native_deepvariant.WEIGHTS_SHA256["WGS"]
    for name in digests:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        monkeypatch.setitem(digests, name, hashlib.sha256(data).hexdigest())
    monkeypatch.setitem(settings, native_deepvariant.WEIGHTS_SETTING, str(tmp_path))
    _verify_with_consent(
        monkeypatch,
        tmp_path / next(iter(digests)),
        lambda: native_deepvariant.weights_evidence("WGS")["verified"],
        True,
    )


def test_pinned_hg38_cpg_islands_require_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(settings, "reference_library", str(tmp_path))
    path = methylation_annotations.hg38_island_path()
    path.parent.mkdir()
    data = gzip.compress(b"synthetic UCSC CpG island table")
    path.write_bytes(data)
    monkeypatch.setattr(
        methylation_annotations, "HG38_ISLAND_SHA256", hashlib.sha256(data).hexdigest()
    )
    _verify_with_consent(monkeypatch, path, methylation_annotations._hg38_islands, data)


def test_acmg_repair_checks_retained_bed_with_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag = "lcr"
    path = tmp_path / acmg_regions.region_name(flag)
    data = b"synthetic interval track"
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    manifest = {
        "databases": {flag: {"file": path.name, "bytes": len(data), "sha256": digest}}
    }
    _verify_with_consent(
        monkeypatch,
        path,
        lambda: acmg_regions.verified_region_bed(tmp_path, manifest, flag),
        digest,
    )


def test_single_download_resume_reads_source_with_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.invalid/reference"
    partial = tmp_path / "asset.partial"
    revision = Revision(size=10, etag='"v1"')
    write_source(url, partial, revision)
    _verify_with_consent(
        monkeypatch,
        Path(f"{partial}.source"),
        lambda: read_source(partial),
        (hashlib.sha256(url.encode()).hexdigest(), revision),
    )


def test_segmented_download_resume_reads_state_with_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.invalid/reference"
    revision = Revision(size=10, etag='"v1"')
    state = tmp_path / "asset.partial.segments"
    state.write_text(
        json.dumps(
            {
                "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
                **revision.to_json(),
                "received": {"0": 10},
            }
        ),
        encoding="utf-8",
    )
    _verify_with_consent(
        monkeypatch,
        state,
        lambda: saved_revision(str(state), url),
        revision,
    )


def test_download_mirror_requires_approval_before_opening_assembled_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"synthetic completed mirror prefix"
    digest = hashlib.sha256(data).hexdigest()
    target = tmp_path / "asset"
    staged = tmp_path / "asset.mirror" / "assembled"
    staged.parent.mkdir()
    staged.write_bytes(data)
    entry = {
        "size": len(data),
        "sha256": digest,
        "parts": [
            {
                "size": len(data),
                "sha256": digest,
                "url": "https://example.invalid/asset",
            }
        ],
    }

    def verify() -> bytes:
        assert download_mirror(entry, str(target), None, None, digest)
        installed = target.read_bytes()
        staged.parent.mkdir()
        target.replace(staged)
        return installed

    _verify_with_consent(monkeypatch, staged, verify, data)


def test_mirror_chunks_requires_exact_approval_of_cached_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    part = tmp_path / "part0000"
    data = b"cached mirror part"
    part.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    entry = {
        "size": len(data),
        "sha256": digest,
        "parts": [
            {
                "size": len(data),
                "sha256": digest,
                "url": "https://example.invalid/asset",
            },
        ],
    }
    _verify_with_consent(
        monkeypatch,
        part,
        lambda: b"".join(mirror_chunks(entry, tmp_path, keep_staged=True)),
        data,
    )


def _review_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> tuple[dict[str, Any], Path]:
    params: dict[str, Any] = {"outdir": str(tmp_path)}
    if op == "data/get:vep":
        request = DataGetParams(
            dataset="vep", vep_cache=tmp_path, engine="vep-rs", variations=False
        )
        cloud = vep_rs.staging_dir(request) / "Homo_sapiens.GRCh38.116.gff3.gz"
        cloud.parent.mkdir(parents=True)
        cloud.with_name(f"{cloud.name}.ok").write_text("", encoding="ascii")
        params = {k: v for k, v in request.to_dict().items() if k != "save_config"}
    elif op == "data/check:vep":
        request = DataCheckParams(dataset="vep", vep_cache=tmp_path, engine="vep-rs")
        version = request.version_dir()
        version.mkdir(parents=True)
        cloud = version / "protein.json.gz"
        (version / "CHECKSUMS.sha256").write_text(
            f"{'a' * 64}  {cloud.name}\n", encoding="utf-8"
        )
        params = {k: v for k, v in request.to_dict().items() if k != "save_config"}
    elif op == "clair3":
        for name in clair3_models.MODEL_FILES:
            (tmp_path / name).write_bytes(b"weight")
        cloud = tmp_path / clair3_models.MODEL_FILES[0]
        params.update(
            caller="clair3", input=str(tmp_path / "sample.bam"), model=str(tmp_path)
        )
    elif op == "deepvariant":
        weights = tmp_path / "weights"
        monkeypatch.setitem(settings, native_deepvariant.WEIGHTS_SETTING, str(weights))
        monkeypatch.setattr(native_deepvariant, "installed", lambda: "wgse-deepvariant")
        cloud = weights / next(iter(native_deepvariant.WEIGHTS_SHA256["WGS"]))
        cloud.parent.mkdir(parents=True)
        params.update(
            caller="deepvariant", input=str(tmp_path / "sample.bam"), model_type="WGS"
        )
    elif op == "ref/get":
        params = {"ref": str(tmp_path), "genome": "hs38"}
        (tmp_path / "genomes").mkdir(parents=True, exist_ok=True)
        cloud = tmp_path / "genomes" / "hs38.fa.gz.partial.segments"
    elif op.startswith(("data/get:", "data/check:")):
        _, dataset = op.split(":", 1)
        params = {"dataset": dataset, "ref": str(tmp_path)}
        folder = tmp_path / "downloads"
        name = {
            "bootstrap": BOOTSTRAP_FILENAME,
            "cadd": "cadd_hg38.tsv.gz",
            "gerp": "gerp_hg38.bw",
            "phylop": "phylop_hg38.bw",
            "clinvar": "clinvar_hg38.vcf.gz",
            "alphamissense": "alphamissense_hg38.tsv.gz",
            "revel": "revel_hg38.tsv.gz",
            "spliceai": "spliceai_hg38.vcf.gz",
        }.get(dataset if op.startswith("data/get:") else "")
        if op == "data/get:bootstrap":
            params.pop("ref")
            monkeypatch.setitem(settings, "reference_library", str(tmp_path))
            folder = tmp_path
        if name:
            cloud = folder / f"{name}.partial.source"
        elif op == "data/get:dbsnp":
            params["build"] = "hg38"
            cloud = Path(
                f"{dbsnp.dbsnp_vcf_path(tmp_path, 'hg38')}.tbi.partial.segments"
            )
        elif op == "data/get:gene-map":
            cloud = folder / "refGene_hg19.txt.gz.partial.source"
        elif op == "data/check:phylop":
            params["build"] = "hg19"
            track = tmp_path / "ref" / "phylop_hg19.bw"
            track.parent.mkdir()
            track.touch()
            cloud = manifest_path(track)
        elif op == "data/get:gtex":
            cloud = Path(f"{gtex_data.path(str(tmp_path))}.partial.source")
        elif op == "data/get:regulatory":
            cloud = Path(f"{regulatory_data.path(str(tmp_path))}.partial.segments")
        elif op == "data/get:acmg-data":
            params["chromosomes"] = "chr22"
            sources = _acmg_data_plan.folder(tmp_path) / "sources"
            cloud = sources / "clinvar_20260412.vcf.gz.partial.source"
        else:
            assert op == "data/get:gnomad-sv"
            params["build"] = "hg38"
            cat = gnomad_sv.CATALOGUES["sr", "hg38"]
            _, _, _, target = next(
                gnomad_sv.part_paths(gnomad_sv.folder(str(tmp_path)), cat)
            )
            cloud = Path(f"{target}.partial.segments")
        cloud.parent.mkdir(parents=True, exist_ok=True)
    elif op == "methylation/regions":
        monkeypatch.setitem(settings, "reference_library", str(tmp_path))
        cloud = methylation_annotations.hg38_island_path()
        cloud.parent.mkdir()
        params.update(
            input=str(tmp_path / "sample.bed"),
            ref=str(tmp_path / "ref.fa"),
            preset="cpg-islands",
            build="hg38",
        )
    elif op == "health/target-cnv":
        monkeypatch.setitem(settings, "reference_library", str(tmp_path))
        name, _, _ = next(giab.giab_tracks("hg38"))
        cloud = giab.mask_cache() / name
        cloud.parent.mkdir(parents=True)
        params.update(
            input=str(tmp_path / "sample.bam"),
            bed=str(tmp_path / "targets.bed"),
            download=True,
        )
    else:
        sample = tmp_path / "sample.vcf"
        sample.write_text(
            "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
            encoding="utf-8",
        )
        params.update(input=str(sample), ref=str(tmp_path))
        if op == "health/pgx":
            params.pop("ref")
            monkeypatch.setitem(settings, "reference_library", str(tmp_path))
            cloud = tmp_path / "pharmcat" / pharmcat_resources.REFERENCE_ARCHIVE
        elif op == "annotate/gnomad-sv":
            cat = gnomad_sv.CATALOGUES["sr", "hg38"]
            cloud = gnomad_sv.receipt_path(gnomad_sv.folder(str(tmp_path)) / cat.table)
        elif op == "annotate/gtex":
            cloud = gtex_data.receipt_path(gtex_data.path(str(tmp_path)))
        elif op == "annotate/regulatory":
            cloud = regulatory_data.marker(regulatory_data.path(str(tmp_path)))
        else:
            cloud = tmp_path / "downloads" / "phylop_hg38.bw"
        cloud.parent.mkdir()
    cloud.write_bytes(b"synthetic cloud asset")
    return json.loads(json.dumps(params, default=str)), cloud


def _assert_estimate_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    params: dict[str, Any],
    clouds: set[Path],
) -> tuple[frozenset[str], str]:
    _offline(monkeypatch, *clouds)
    guard = PathGuard([tmp_path])
    manager = estimate_adapter(config_path=tmp_path / "config.toml")
    with monkeypatch.context() as patch:
        attempts = _forbid_reads(patch, clouds)
        report = estimate({"op": op, "params": params}, guard, manager)
        assert report["online_only_digest"]
        assert {
            Path(row["path"])
            for row in report["diagnostics"]
            if row["code"] == "input_online_only"
        } == clouds
        submission = manager.prepare_submission(find(op), params, guard)
        with pytest.raises(RequestError) as error:
            submission.require_admissible()
        assert error.value.code == "file_online_only"
        approved = submission.require_admissible(
            allow_online_only=True, online_only_digest=report["online_only_digest"]
        )
        assert approved == frozenset(
            execution_context.online_only_key(cloud) for cloud in clouds
        )
        assert attempts == []
    return approved, report["online_only_digest"]


@pytest.mark.parametrize(
    "op",
    [
        "annotate/phylop",
        "annotate/gnomad-sv",
        "deepvariant",
        "annotate/gtex",
        "annotate/regulatory",
        "health/target-cnv",
        "health/pgx",
        "methylation/regions",
        "clair3",
        "data/get:vep",
        "data/check:vep",
        "data/get:bootstrap",
        "ref/get",
        "data/get:gene-map",
        "data/check:phylop",
        "data/get:cadd",
        "data/get:dbsnp",
        "data/get:gerp",
        "data/get:phylop",
        "data/get:gnomad-sv",
        "data/get:gtex",
        "data/get:regulatory",
        "data/get:acmg-data",
        "data/get:alphamissense",
        "data/get:clinvar",
        "data/get:revel",
        "data/get:spliceai",
    ],
)
def test_checksum_estimate_discloses_but_never_opens_online_only_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    params, cloud = _review_case(tmp_path, monkeypatch, op)
    _assert_estimate_approval(
        tmp_path,
        monkeypatch,
        "call/small" if "caller" in params else op.split(":", 1)[0],
        params,
        {cloud},
    )


@pytest.mark.parametrize("op", ["ref/get", "data/get:gene-map", "data/check:phylop"])
def test_cli_checksum_disclosure_names_retained_reference_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    raw, cloud = _review_case(tmp_path, monkeypatch, op)
    params = params_from_json(find(op.split(":", 1)[0]), raw)
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})

    with (
        execution_context.bound(cli_run=True),
        pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as denied,
    ):
        check_reference_inputs(params)

    assert f"  {cloud}" in str(denied.value).splitlines()
    assert attempts == []


def _forbid_status_native_reads(
    patch: pytest.MonkeyPatch, path: Path
) -> Callable[[Sequence[str]], None] | None:
    if path.suffix == ".sqlite":
        connect = sqlite3.connect

        def reject_database(
            database: str | Path, *args: Any, **kwargs: Any
        ) -> sqlite3.Connection:
            assert path.name not in str(database), f"Unexpected SQLite read of {path}"
            return connect(database, *args, **kwargs)

        patch.setattr(sqlite3, "connect", reject_database)
    if path.suffix not in {".tbi", ".csi"}:
        return None

    def reject_tabix(command: Sequence[str]) -> None:
        assert not (
            any(Path(arg).stem == "tabix" for arg in command)
            and str(path.with_suffix("")) in command
        ), f"Unexpected tabix read of {path}"

    return reject_tabix


def _assert_reference_operation_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    params: dict[str, Any],
    required: Path,
    run: Callable[[], CommandResult],
    *,
    clouds: set[Path] | None = None,
    check_refusal: set[Path] | None = None,
) -> CommandResult:
    # By default every retained file is online-only. The worker then detects
    # any undisclosed read, not just a missing approval for `required`.
    if clouds is None:
        clouds = {path for path in tmp_path.rglob("*") if path.is_file()}
    approved, digest = _assert_estimate_approval(
        tmp_path, monkeypatch, op, params, clouds
    )
    guard = PathGuard([tmp_path])
    job = Job(
        id="interrupted-reference",
        op="call/small" if "caller" in params else op,
        kind="job",
        status="interrupted",
        started=job_timestamp(),
        params=params,
    )
    with monkeypatch.context() as patch:
        attempts = _forbid_reads(patch, clouds)
        with pytest.raises(RequestError) as error:
            describe_rerun(job.snapshot(), guard)
        assert error.value.code == "file_online_only"
        with pytest.raises(RequestError) as error:
            describe_rerun(
                job.snapshot(),
                guard,
                allow_online_only=True,
                online_only_digest=online_only_digest(clouds - {required}),
            )
        assert error.value.code == "file_online_only"
        assert required.name in str(error.value)
        plan = describe_rerun(
            job.snapshot(), guard, allow_online_only=True, online_only_digest=digest
        )
        assert plan["kind"] == (
            "public-download" if job.snapshot().is_download else "offline"
        )
        assert attempts == []
    with read_scope.limited_to(guard.allows), execution_context.bound(server_job=True):
        for withheld in sorted(check_refusal or {required}):
            with monkeypatch.context() as patch:
                attempts = _forbid_reads(patch, {withheld})
                hook = (
                    _forbid_status_native_reads(patch, withheld)
                    if op in {"ref/status", "data/check"}
                    else None
                )
                with (
                    execution_context.bound(
                        approved_online_only=approved
                        - {execution_context.online_only_key(withheld)},
                        tool_hook=hook,
                    ),
                    pytest.raises(
                        api.CommandFailed, match="Make .* available"
                    ) as failed,
                ):
                    run()
                assert isinstance(failed.value.__cause__, OnlineOnlyError)
                assert withheld.name in str(failed.value)
                assert attempts == []
        with execution_context.bound(approved_online_only=approved):
            result = run()
    assert result.status == "ok"
    return result


def _retained_receipt(
    key: Path, url: str = "https://example.invalid/ref", data: bytes | None = None
) -> Path:
    if data is None:
        data = key.read_bytes()
    receipt = manifest_path(key)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(
        json.dumps(
            {
                "verification": "trust-on-first-use",
                "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "etag": None,
            }
        ),
        encoding="utf-8",
    )
    return receipt


@needs_tools("curl", "samtools", "bcftools", "tabix", "bgzip", "htsfile")
@pytest.mark.parametrize("state", ["live", "fallback", "installed"])
def test_ref_library_approves_installation_checksums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    name = "tiny.fa.gz"
    data = gzip.compress(b">chr1\nACGTACGT\n")
    with serving(None, {name: data}) as server:
        url = server.url_for(name)
        url_hash = hashlib.sha256(url.encode()).hexdigest()
        catalog = {"code": "tiny", "final": name, "source": "local", "label": name}
        mirrors = [{**catalog, "url": url}]
        live = tmp_path / "genomes" / name
        target = live
        if state == "fallback":
            mirrors.insert(0, {**catalog, "url": server.url_for("missing")})
            target = live.parent / f".{name}.restart" / url_hash / name
        for module in (genomes, ref_catalog):
            monkeypatch.setattr(module, "get_available_genomes", lambda: mirrors)
        target.parent.mkdir(parents=True)
        partial = Path(f"{target}.partial")
        clouds = None
        if state == "installed":
            live.write_bytes(data)
            Path(f"{live}.fai").write_text("chr1\t8\t6\t8\t9\n", encoding="ascii")
            required = _retained_receipt(live, url)
            clouds = {live, required}
        else:
            required = _retained_receipt(
                tmp_path / "manifests" / "downloads" / name / url_hash / name, url, data
            )
        if state == "fallback":
            partial.write_bytes(data)
            required = Path(f"{partial}.segments")
            revision = Revision(size=len(data), etag='"complete"')
            required.write_text(
                json.dumps(
                    {
                        "url_sha256": url_hash,
                        **revision.to_json(),
                        "received": {"0": len(data)},
                    }
                ),
                encoding="utf-8",
            )
        elif state == "live":
            partial.write_bytes(data[:8])
            write_source(url, partial, Revision())
        request = RefGetParams(ref=tmp_path, genome="tiny", network="full")
        _assert_reference_operation_approval(
            tmp_path,
            monkeypatch,
            "ref/get",
            {"ref": str(tmp_path), "genome": "tiny", "network": "full"},
            required,
            lambda: api.ref.get(request),
            clouds=clouds,
        )
    assert read_fai_lengths(live) == {"chr1": 8}
    assert not partial.exists()


@needs_tools("curl", "bgzip", "tabix")
def test_ref_gene_map_approves_raw_receipts_and_resume_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = gzip.compress(
        b"0\tNM_007294\tchr17\t-\t43044294\t43125364\t0\t0\t0\t0\t0\t0\tBRCA1\n"
    )
    with serving(raw) as server:
        downloads = tmp_path / "downloads"
        downloads.mkdir()
        receipts = []
        for build in gene_map.GENE_MAP_URLS:
            url = server.url_for(f"{build}/refGene.txt.gz")
            monkeypatch.setitem(gene_map.GENE_MAP_URLS, build, url)
            source = downloads / f"refGene_{build}.txt.gz"
            receipts.append(_retained_receipt(source, url, raw))
            partial = Path(f"{source}.partial")
            partial.write_bytes(raw[:8])
            write_source(url, partial, Revision())
        params = DataGetParams(dataset="gene-map", ref=tmp_path, network="full")
        _assert_reference_operation_approval(
            tmp_path,
            monkeypatch,
            "data/get",
            {"dataset": "gene-map", "ref": str(tmp_path), "network": "full"},
            receipts[0],
            lambda: api.data.get(params),
        )
    for build in gene_map.GENE_MAP_URLS:
        assert "BRCA1\tchr17\t43044295\t43125364" in (
            downloads / f"genes_{build}.tsv"
        ).read_text(encoding="utf-8")


def _status_bootstrap_files(
    library: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    *,
    asset_folder: Path | None = None,
) -> Path:
    for name in (
        "microarray/raw_file_templates/head/MyHeritage_V2.csv",
        "xgen_plus_spikein.GRCh38num.bed",
        "ploidy_hg19.txt",
        "ploidy_hg38.txt",
    ):
        path = library / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic support file\n", encoding="ascii")
    # Bootstrap v1 ships every pinned chain (#2609); stand-ins with their SHAs.
    pinned = {}
    for pair, chain in liftover_chains.CHAINS.items():
        path = library / chain.name
        path.write_bytes(chain.name.encode())
        pinned[pair] = replace(
            chain, sha256=hashlib.sha256(path.read_bytes()).hexdigest()
        )
    monkeypatch.setattr(liftover_chains, "CHAINS", pinned)
    _retained_receipt(library / "ploidy_hg19.txt")
    asset = (asset_folder or library) / "bootstrap-asset.txt"
    asset.write_text("recorded fingerprint\n", encoding="ascii")
    manifest = manifest_path_for(library / "bootstrap")
    if variant == "legacy-cloud-manifest":
        manifest = library / manifest.name
    manifest.parent.mkdir(exist_ok=True)
    manifest.write_text(
        json.dumps(
            {
                "outputs": [
                    {
                        "role": "reference_resource",
                        "exists": True,
                        "path": str(asset),
                        "size_bytes": asset.stat().st_size,
                        "fingerprint": fingerprint(asset),
                    }
                ]
            }
        ),
        encoding="ascii",
    )
    return asset


def _status_ancestry_files(library: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import numpy as np

    base = ancestry_reference.path(str(library))
    base.parent.mkdir()
    np.savez(base, info=json.dumps({"version": 1}))
    base_sha = hashlib.sha256(base.read_bytes()).hexdigest()
    monkeypatch.setattr(ancestry_reference, "SHA256", base_sha)
    regions = ancestry_reference.regions_path(str(library))
    painting = ancestry_reference.painting_path(str(library))
    for path, pin in ((regions, "REGIONS_SHA256"), (painting, "PAINTING_SHA256")):
        np.savez(path, info=json.dumps({"base_sha256": base_sha}), P=np.zeros((1, 1)))
        monkeypatch.setattr(
            ancestry_reference, pin, hashlib.sha256(path.read_bytes()).hexdigest()
        )
    return base


def _status_ybrowse_files(library: Path, build: str) -> set[Path]:
    version = "a" * 64
    root = library / "ybrowse" / build
    directory = root / version
    directory.mkdir(parents=True)
    (root / "current.json").write_text(
        json.dumps({"version": version}), encoding="ascii"
    )
    files = {}
    for name in ybrowse.RESOURCE_FILES:
        (directory / name).write_bytes(name.encode())
        files[name] = hashlib.sha256(name.encode()).hexdigest()
    manifest = {
        "schema": 1,
        "assembly": "GRCh38",
        "chrY_length": ybrowse.Y_LENGTH,
        "copyright": ybrowse.COPYRIGHT,
        "sites_only": True,
        "source_sha256": version,
        "attribution": f"Thomas Krahn / YSEQ; {ybrowse.SOURCE_URL}",
        "source_url": ybrowse.SOURCE_URL,
        "files": files,
    }
    assets = {root / "current.json", directory / "manifest.json"}
    if build == "hg19":
        manifest.update(
            assembly="GRCh37",
            chrY_length=ybrowse_grch37.Y_LENGTH,
            liftover={"name": "chain", "sha256": version},
            counts=dict.fromkeys(ybrowse_grch37.COUNT_KEYS, 0),
        )
        parent = root.parent / "hg38" / "current.json"
        parent.parent.mkdir()
        parent.write_text(json.dumps({"version": version}), encoding="ascii")
        assets.add(parent)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="ascii")
    return assets | {directory / name for name in files}


def _status_verification_files(
    library: Path, monkeypatch: pytest.MonkeyPatch, kind: str, build: str, variant: str
) -> Path:
    if kind == "bootstrap":
        return _status_bootstrap_files(library, monkeypatch, variant)
    if kind == "ancestry":
        return _status_ancestry_files(library, monkeypatch)
    if kind == "ybrowse":
        _status_ybrowse_files(library, build)
        return library / "ybrowse" / build / "current.json"
    if kind == "aadr":
        ho_path = aadr_resources.aadr_ho_1240k_path(str(library))
        ho_path.parent.mkdir()
        ho_path.write_bytes(b"synthetic ho 1240k panel")
        path = aadr_resources.aadr_2m_path(str(library))
        path.write_bytes(b"synthetic 2m panel")
        monkeypatch.setattr(
            aadr_resources,
            "AADR_HO_1240K_SHA256",
            hashlib.sha256(ho_path.read_bytes()).hexdigest(),
        )
        monkeypatch.setattr(
            aadr_resources,
            "AADR_2M_GZ_SHA256",
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        return path

    folder = library / "downloads"
    folder.mkdir()
    if kind == "gene-map":
        path = folder / f"genes_{build}.tsv"
        path.write_text(
            "symbol\tchrom\tstart\tend\nGENE1\tchr1\t1\t4\n", encoding="ascii"
        )
        return path  # Legacy tables need not have a download receipt.
    if kind == "gerp" or (kind == "phylop" and variant != "tabix"):
        pybigwig = pytest.importorskip("pyBigWig")
        path = folder / f"{kind}_{build}.bw"
        with pybigwig.open(str(path), "w") as bw:
            bw.addHeader([("chr1", 10)])
            bw.addEntries("chr1", 1, values=[4.0], span=1, step=1)
        return _retained_receipt(path)

    if kind == "microarray-targets":
        names = [Path(genome_wide_target_path(str(library), build))]
        names[0].parent.mkdir(parents=True)
    elif kind == "dbsnp":
        names = [folder / f"dbsnp_common_{build}.vcf.gz"]
    elif kind in {"clinvar", "spliceai"} or (kind == "gnomad" and variant == "2.1.1"):
        names = [folder / f"{kind}_{build}.vcf.gz"]
        if kind == "gnomad":
            # With no release selection, lookup prefers the TSV to the VCF.
            (folder / f"gnomad_{build}.tsv.gz").write_bytes(b"unused table")
    elif kind in {"revel", "gnomad", "cadd", "phylop", "alphamissense", "pharmgkb"}:
        names = [folder / f"{kind}_{build}.tsv.gz"]
        if kind == "cadd":
            names.append(folder / f"cadd_indel_{build}.tsv.gz")
    else:
        pytest.fail(f"Missing ref status verification fixture for {kind}")
    for tool in ("bgzip", "tabix"):
        if not get_tool_path(tool):
            pytest.skip(f"{tool} missing")
    payloads = set()
    for target in names:
        plain = target.with_suffix("")
        if ".vcf." in target.name:
            write_build_vcf(plain)
            if kind == "dbsnp":
                plain.write_text(
                    plain.read_text(encoding="ascii").replace("1\t2\t.", "1\t2\trs1"),
                    encoding="ascii",
                )
            _cached_bgzip_indexed(plain.read_bytes(), target, is_vcf=True)
            plain.unlink()
        else:
            _cached_bgzip_indexed(
                b"chr1\t1\t4\n", target, is_vcf=False, with_csi=(kind == "phylop")
            )
        if kind == "dbsnp":
            database = folder / f"dbsnp_common_{build}.rsid.sqlite"
            dbsnp.build_rsid_sqlite(target, database, build)
        if kind == "phylop":
            # Exercise both receipt types on the same payload.
            payloads.add(Path(f"{target}.csi"))
        payloads.update((target, Path(f"{target}.tbi")))
    # Exercise the index guard independently of any receipt.
    unrecorded_index = Path(f"{names[0]}.tbi")
    for path in sorted(payloads - {unrecorded_index}):
        _retained_receipt(path)
    return unrecorded_index


def _observe_status_guarded_reads(
    patch: pytest.MonkeyPatch, guarded: set[Path]
) -> None:
    # The reference-read guard consults this key for each attempted file read.
    key = execution_context.online_only_key

    def observe(path: PathInput) -> str:
        candidate = Path(path)
        if candidate.is_file():
            guarded.add(candidate)
        return key(path)

    patch.setattr(execution_context, "online_only_key", observe)


@pytest.mark.parametrize(
    "kind,variant",
    [
        *(
            (kind, "default")
            for kind in (
                "clinvar",
                "revel",
                "gnomad",
                "cadd",
                "gerp",
                "phylop",
                "spliceai",
                "alphamissense",
                "pharmgkb",
                "ancestry",
                "bootstrap",
                "ybrowse",
                "aadr",
                "gene-map",
                "dbsnp",
                "microarray-targets",
            )
        ),
        ("phylop", "tabix"),
        ("gnomad", "2.1.1"),
        ("gnomad", "4.1"),
        ("ybrowse", "hg19"),
        ("bootstrap", "legacy-cloud-manifest"),
    ],
)
def test_ref_status_verify_resource_discloses_observed_guarded_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, variant: str
) -> None:
    build = "hg19" if variant in {"hg19", "2.1.1"} else "hg38"
    ref = str(tmp_path)
    from wgsextract_cli.api._specs.data import _BUILD_DATASETS_CHECK

    raw: dict[str, Any] = {"dataset": kind, "ref": ref}
    if kind in _BUILD_DATASETS_CHECK:
        raw["build"] = build
    if kind == "gnomad" and variant != "default":
        raw["release"] = variant
    required = _status_verification_files(tmp_path, monkeypatch, kind, build, variant)
    params = DataCheckParams(
        dataset=kind,
        ref=tmp_path,
        build=raw.get("build"),
        release=raw.get("release"),
    )
    expected_unread = set()
    locally_read = set()
    if kind in {"dbsnp", "gene-map", "microarray-targets"}:
        # Verification must not consult the unrelated yBrowse inventory.
        expected_unread.update(_status_ybrowse_files(tmp_path, "hg38"))
        unrelated = dbsnp.dbsnp_sqlite_path(tmp_path, "hg19")
        unrelated.parent.mkdir(exist_ok=True)
        unrelated.write_bytes(b"unused database")
        expected_unread.add(unrelated)
    elif kind == "bootstrap":
        expected_unread.update(
            {
                tmp_path / "microarray/raw_file_templates/head/MyHeritage_V2.csv",
                tmp_path / "xgen_plus_spikein.GRCh38num.bed",
            }
        )
        if variant != "legacy-cloud-manifest":
            locally_read.add(manifest_path_for(tmp_path / "bootstrap"))
    elif kind == "gnomad" and variant == "2.1.1":
        expected_unread.add(tmp_path / "downloads" / f"gnomad_{build}.tsv.gz")
    clouds = {path for path in tmp_path.rglob("*") if path.is_file()}
    clouds -= expected_unread | locally_read
    guarded: set[Path] = set()

    def run() -> CommandResult:
        guarded.clear()
        with monkeypatch.context() as patch:
            _forbid_reads(patch, expected_unread)
            for path in expected_unread:
                _forbid_status_native_reads(patch, path)
            _observe_status_guarded_reads(patch, guarded)
            return api.data.check(params)

    result = _assert_reference_operation_approval(
        tmp_path,
        monkeypatch,
        "data/check",
        raw,
        required,
        run,
        clouds=clouds,
        # The pre-existing pinned-chain resolver deliberately skips unknown
        # candidate copies, rather than opening them or requiring approval.
        check_refusal=clouds - {tmp_path / GRCH37_TO_GRCH38_CHAIN.name},
    )
    assert result.details["resource"] == kind
    assert guarded == clouds | locally_read


def test_ref_status_bootstrap_discloses_resolved_paths_through_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(library, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable")
    asset = _status_bootstrap_files(library, monkeypatch, "default")
    manifest = manifest_path_for(library / "bootstrap")
    alias_manifest = alias / manifest.relative_to(library)
    clouds = {manifest, asset, alias_manifest, alias / asset.name}
    result = _assert_reference_operation_approval(
        tmp_path,
        monkeypatch,
        "data/check",
        {"dataset": "bootstrap", "ref": str(alias)},
        asset,
        lambda: api.data.check(DataCheckParams(dataset="bootstrap", ref=alias)),
        clouds=clouds,
        check_refusal={alias_manifest, asset},
    )
    assert result.details["resource"] == "bootstrap"


def test_ref_status_bootstrap_discloses_assets_through_symlinked_child_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    downloads = library / "downloads"
    alias = library / "other-downloads"
    try:
        downloads.symlink_to(shared, target_is_directory=True)
        alias.symlink_to(shared, target_is_directory=True)
        (shared / "back-to-library").symlink_to(library, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable")
    asset = _status_bootstrap_files(
        library, monkeypatch, "default", asset_folder=downloads
    )
    manifest = manifest_path_for(library / "bootstrap")
    result = _assert_reference_operation_approval(
        tmp_path,
        monkeypatch,
        "data/check",
        {"dataset": "bootstrap", "ref": str(library)},
        asset,
        lambda: api.data.check(DataCheckParams(dataset="bootstrap", ref=library)),
        clouds={manifest, asset, alias / asset.name},
        check_refusal={manifest, asset},
    )
    assert result.details["resource"] == "bootstrap"


class Test2585BootstrapFallbackBudget:
    class _SyntheticEntry:
        def __init__(self, name: str) -> None:
            self.name = name

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            return False

        def is_symlink(self) -> bool:
            return False

    @classmethod
    def _pad_scandir(
        cls,
        monkeypatch: pytest.MonkeyPatch,
        target: Path,
        *,
        overflow: int,
        entry_limit: int = 25,
    ) -> None:
        """Pad ``os.scandir(target)`` past the fallback entry budget."""
        from wgsextract_cli.server import reference_checksum_paths

        if hasattr(reference_checksum_paths, "BOOTSTRAP_FALLBACK_ENTRY_LIMIT"):
            assert reference_checksum_paths.BOOTSTRAP_FALLBACK_ENTRY_LIMIT == 20_000
            monkeypatch.setattr(
                reference_checksum_paths, "BOOTSTRAP_FALLBACK_ENTRY_LIMIT", entry_limit
            )
            total_entries = entry_limit + overflow
        else:
            total_entries = 20_000 + overflow
        real_scandir = os.scandir
        entry_cls = cls._SyntheticEntry

        class _PaddedScandir:
            def __init__(self, path: os.PathLike[str] | str | int) -> None:
                self._inner = real_scandir(path)
                self._it: Iterator[Any] | None = None

            def _ensure_iter(self) -> Iterator[Any]:
                if self._it is None:
                    real_entries = list(self._inner)
                    extra = max(0, total_entries - len(real_entries))
                    self._it = iter(
                        [
                            *real_entries,
                            *(
                                entry_cls(f"vep_chunk_{index}.bin")
                                for index in range(extra)
                            ),
                        ]
                    )
                return self._it

            def __enter__(self) -> Any:
                self._inner.__enter__()
                self._ensure_iter()
                return self

            def __exit__(self, *exc_info: Any) -> Any:
                return self._inner.__exit__(*exc_info)

            def __iter__(self) -> Any:
                return self

            def __next__(self) -> Any:
                return next(self._ensure_iter())

            def close(self) -> None:
                self._inner.close()

        def scandir(path: os.PathLike[str] | str | int = ".") -> Any:
            if not isinstance(path, int) and Path(os.fsdecode(path)) == target:
                return _PaddedScandir(path)
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", scandir)

    def test_2585_ref_status_bootstrap_reports_unconfirmed_when_fallback_budget_exhausts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        library = tmp_path / "library"
        deep = library / "deep"
        deep.mkdir(parents=True)
        asset = _status_bootstrap_files(
            library, monkeypatch, "default", asset_folder=deep
        )
        manifest = manifest_path_for(library / "bootstrap")
        unrelated_cloud = library / "unrelated_cache.bin"
        unrelated_cloud.write_bytes(b"cache")

        params = {"dataset": "bootstrap", "ref": str(library)}
        guard = PathGuard([tmp_path])
        expected_digest = online_only_digest([manifest], [library])
        manifest_only_digest = online_only_digest([manifest])

        manager = estimate_adapter(config_path=tmp_path / "config.toml")
        with monkeypatch.context() as cloud_patch:
            _offline(cloud_patch, manifest, unrelated_cloud, asset)
            self._pad_scandir(cloud_patch, library, overflow=5)
            with monkeypatch.context() as patch:
                attempts = _forbid_reads(patch, {manifest, unrelated_cloud, asset})
                plan = estimate({"op": "data/check", "params": params}, guard, manager)
                assert plan["online_only_digest"] == expected_digest
                assert plan["online_only_references"] == [library.name]
                diagnostics = {
                    (row["code"], row["field"], row["severity"], row.get("path"))
                    for row in plan["diagnostics"]
                }
                assert (
                    "reference_unconfirmed",
                    "ref",
                    "warning",
                    str(library),
                ) in (diagnostics)
                assert (
                    "input_online_only",
                    "ref",
                    "warning",
                    str(manifest),
                ) in diagnostics
                assert not any(
                    row.get("path") == str(unrelated_cloud)
                    for row in plan["diagnostics"]
                )
                unconfirmed_row = next(
                    row
                    for row in plan["diagnostics"]
                    if row["code"] == "reference_unconfirmed"
                )
                assert "ann_vcf" not in unconfirmed_row["message"]

                submission = manager.prepare_submission(
                    find("data/check"), params, guard
                )
                assert submission.online_only == (manifest,)
                assert submission.unconfirmed_references == (library,)
                assert submission.unconfirmed_annotations == ()
                with pytest.raises(RequestError) as refused:
                    submission.require_admissible()
                assert (refused.value.status, refused.value.code) == (
                    409,
                    "file_online_only",
                )
                body = refused.value.to_dict()
                assert body["online_only"] == {
                    "files": [manifest.name],
                    "references": [library.name],
                    "digest": expected_digest,
                }
                assert library.name in body["error"]["message"]
                assert manifest.name in body["error"]["message"]
                with pytest.raises(RequestError) as stale:
                    submission.require_admissible(
                        allow_online_only=True,
                        online_only_digest=manifest_only_digest,
                    )
                assert stale.value.status == 409
                approved = submission.require_admissible(
                    allow_online_only=True, online_only_digest=expected_digest
                )

                job = Job(
                    id="interrupted-bootstrap",
                    op="data/check",
                    kind="job",
                    status="interrupted",
                    started=job_timestamp(),
                    params=params,
                )
                with pytest.raises(RequestError) as rerun_refused:
                    describe_rerun(job.snapshot(), guard)
                assert rerun_refused.value.to_dict()["online_only"] == {
                    "files": [manifest.name],
                    "references": [library.name],
                    "digest": expected_digest,
                }
                with pytest.raises(RequestError):
                    describe_rerun(
                        job.snapshot(),
                        guard,
                        allow_online_only=True,
                        online_only_digest=manifest_only_digest,
                    )
                assert describe_rerun(
                    job.snapshot(),
                    guard,
                    allow_online_only=True,
                    online_only_digest=expected_digest,
                ) == {"kind": "offline"}
                assert attempts == []

            # Approving an unconfirmed library never authorizes unnamed online-only assets.
            with (
                read_scope.limited_to(guard.allows),
                execution_context.bound(server_job=True, approved_online_only=approved),
            ):
                with monkeypatch.context() as patch:
                    attempts = _forbid_reads(patch, {asset})
                    with pytest.raises(
                        api.CommandFailed, match=f"Make {asset.name} available"
                    ) as failed:
                        api.data.check(
                            DataCheckParams(dataset="bootstrap", ref=library)
                        )
                    assert isinstance(failed.value.__cause__, OnlineOnlyError)
                    assert attempts == []

        # When unvisited assets are already local, approving the unconfirmed 409 succeeds.
        with monkeypatch.context() as cloud_patch:
            _offline(cloud_patch, manifest, unrelated_cloud)
            with (
                read_scope.limited_to(guard.allows),
                execution_context.bound(server_job=True, approved_online_only=approved),
            ):
                result = api.data.check(
                    DataCheckParams(dataset="bootstrap", ref=library)
                )
            assert result.status == "ok"
            assert result.details["resource"] == "bootstrap"

        # Making the manifest local resolves exact assets without the fallback scan.
        with monkeypatch.context() as cloud_patch:
            _offline(cloud_patch, asset)
            self._pad_scandir(cloud_patch, library, overflow=5)
            local_plan = estimate(
                {"op": "data/check", "params": params}, guard, manager
            )
            assert local_plan["online_only_references"] == []
            assert local_plan["online_only_digest"] == online_only_digest([asset])
            assert not any(
                row["code"] == "reference_unconfirmed"
                for row in local_plan["diagnostics"]
            )
            local_submission = manager.prepare_submission(
                find("data/check"), params, guard
            )
            local_approved = local_submission.require_admissible(
                allow_online_only=True,
                online_only_digest=online_only_digest([asset]),
            )
            with (
                read_scope.limited_to(guard.allows),
                execution_context.bound(
                    server_job=True, approved_online_only=local_approved
                ),
            ):
                result = api.data.check(
                    DataCheckParams(dataset="bootstrap", ref=library)
                )
            assert result.status == "ok"
            assert result.details["resource"] == "bootstrap"

    def test_2585_ref_status_bootstrap_reports_unconfirmed_when_pending_dir_remains_at_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        library = tmp_path / "library"
        deep = library / "deep"
        deep.mkdir(parents=True)
        asset = _status_bootstrap_files(
            library, monkeypatch, "default", asset_folder=deep
        )
        manifest = manifest_path_for(library / "bootstrap")

        # Exhaust the entry budget on the root listing while subdirectories stay queued.
        guard = PathGuard([tmp_path])
        manager = estimate_adapter(config_path=tmp_path / "config.toml")
        with monkeypatch.context() as scan_patch:
            _offline(scan_patch, manifest, asset)
            self._pad_scandir(scan_patch, library, overflow=0)
            submission = manager.prepare_submission(
                find("data/check"),
                {"dataset": "bootstrap", "ref": str(library)},
                guard,
            )
        assert submission.online_only == (manifest,)
        assert submission.unconfirmed_references == (library,)

    @pytest.mark.parametrize(
        "error_code", [errno.EACCES, errno.EDEADLK], ids=["eacces", "edeadlk"]
    )
    def test_2585_ref_status_bootstrap_reports_unconfirmed_when_fallback_folder_is_unlistable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_code: int
    ) -> None:
        library = tmp_path / "library"
        nested = library / "nested"
        nested.mkdir(parents=True)
        asset = _status_bootstrap_files(
            library, monkeypatch, "default", asset_folder=nested
        )
        manifest = manifest_path_for(library / "bootstrap")
        unrelated = library / "unrelated.txt"
        unrelated.write_text("placeholder\n", encoding="ascii")

        real_scandir = os.scandir

        def blocked_scandir(path: os.PathLike[str] | str | int = "."):
            if not isinstance(path, int) and Path(os.fsdecode(path)) == nested:
                raise OSError(error_code, os.strerror(error_code), os.fspath(path))
            return real_scandir(path)

        guard = PathGuard([tmp_path])
        params = {"dataset": "bootstrap", "ref": str(library)}
        manager = estimate_adapter(config_path=tmp_path / "config.toml")
        with monkeypatch.context() as scan_patch:
            _offline(scan_patch, manifest, asset, unrelated)
            scan_patch.setattr(os, "scandir", blocked_scandir)
            submission = manager.prepare_submission(find("data/check"), params, guard)
            assert submission.online_only == (manifest,)
            assert submission.unconfirmed_references == (nested,)
            plan = estimate({"op": "data/check", "params": params}, guard, manager)
        assert plan["online_only_references"] == [nested.name]
        assert ("reference_unconfirmed", "ref", "warning", str(nested)) in {
            (row["code"], row["field"], row["severity"], row.get("path"))
            for row in plan["diagnostics"]
        }

    def test_2585_ref_status_bootstrap_returns_409_reference_unconfirmed_without_flagged_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        library = tmp_path / "library"
        deep = library / "deep"
        deep.mkdir(parents=True)
        _status_bootstrap_files(library, monkeypatch, "default", asset_folder=deep)
        manifest = manifest_path_for(library / "bootstrap")

        def dataless_manifest_read(_root: Path, _manifest: Path):
            raise OnlineOnlyError(manifest)

        guard = PathGuard([tmp_path])
        manager = estimate_adapter(config_path=tmp_path / "config.toml")
        with monkeypatch.context() as scan_patch:
            scan_patch.setattr(
                managed_resources,
                "bootstrap_manifest_records",
                dataless_manifest_read,
            )
            self._pad_scandir(scan_patch, library, overflow=5)
            submission = manager.prepare_submission(
                find("data/check"),
                {"dataset": "bootstrap", "ref": str(library)},
                guard,
            )
        assert submission.online_only == ()
        assert submission.unconfirmed_references == (library,)
        with pytest.raises(RequestError) as refused:
            submission.require_admissible()
        assert (refused.value.status, refused.value.code) == (
            409,
            "reference_unconfirmed",
        )
        assert refused.value.to_dict()["online_only"] == {
            "files": [],
            "references": [library.name],
            "digest": online_only_digest([], [library]),
        }
        submission.require_admissible(
            allow_online_only=True,
            online_only_digest=online_only_digest([], [library]),
        )


def _status_inventory_files(library: Path) -> tuple[Path, set[Path]]:
    ybrowse_files = _status_ybrowse_files(library, "hg19")
    database = dbsnp.dbsnp_sqlite_path(library, "hg38")
    database.parent.mkdir()
    with closing(sqlite3.connect(database)) as conn:
        conn.executescript("""
            CREATE TABLE meta (key TEXT, value TEXT);
            INSERT INTO meta VALUES ('schema_version', '1'), ('build', 'hg38'), ('count', '1');
            CREATE TABLE chroms (cid INTEGER, name TEXT);
            INSERT INTO chroms VALUES (1, 'chr1');
            CREATE TABLE rsids (cid INTEGER, pos INTEGER);
            INSERT INTO rsids VALUES (1, 2);
            """)
    # Neither status mode reads snapshot manifests or payloads.
    return database, {path for path in ybrowse_files if path.name != "current.json"}


def test_ref_status_full_discloses_observed_guarded_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, expected_unread = _status_inventory_files(tmp_path)
    clouds = {path for path in tmp_path.rglob("*") if path.is_file()} - expected_unread
    params = RefStatusParams(ref=tmp_path)
    guarded: set[Path] = set()

    def run() -> CommandResult:
        guarded.clear()
        with monkeypatch.context() as patch:
            _forbid_reads(patch, expected_unread)
            _observe_status_guarded_reads(patch, guarded)
            return api.ref.status(params)

    result = _assert_reference_operation_approval(
        tmp_path,
        monkeypatch,
        "ref/status",
        {"ref": str(tmp_path)},
        database,
        run,
        clouds=clouds,
        check_refusal=clouds,
    )
    assert guarded == clouds
    assert result.details["dbsnp"]["hg38"]["rsidIndexValid"] is True
    assert result.details["ybrowseGrch37"]["installed"] is True

    with monkeypatch.context() as patch, execution_context.bound(cli_run=True):
        attempts = _forbid_reads(patch, clouds | expected_unread)
        _forbid_status_native_reads(patch, database)
        with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as denied:
            check_reference_inputs(params)
        assert set(str(denied.value).splitlines()[1:]) == {
            f"  {path}" for path in clouds
        }
        assert attempts == []


def test_ref_status_inventory_accepts_online_only_sqlite_and_ybrowse_without_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    database, expected_unread = _status_inventory_files(library)
    clouds = {path for path in library.rglob("*") if path.is_file()} - expected_unread
    _offline(monkeypatch, *clouds)
    attempts = _forbid_reads(monkeypatch, clouds | expected_unread)
    _forbid_status_native_reads(monkeypatch, database)
    guard = PathGuard([tmp_path])
    manager = estimate_adapter(config_path=tmp_path / "config.toml")
    raw = {"ref": str(library), "inventory_only": True}
    report = estimate({"op": "ref/status", "params": raw}, guard, manager)
    assert not any(row["code"] == "input_online_only" for row in report["diagnostics"])
    submission = manager.prepare_submission(find("ref/status"), raw, guard)
    assert submission.require_admissible() == frozenset()

    guarded: set[Path] = set()
    _observe_status_guarded_reads(monkeypatch, guarded)
    params = RefStatusParams(ref=library, inventory_only=True)
    with execution_context.bound(cli_run=True):
        check_reference_inputs(params)
    with read_scope.limited_to(guard.allows), execution_context.bound(server_job=True):
        result = api.ref.status(params)
    assert result.status == "ok"
    assert guarded == set()
    assert attempts == []
    resources = result.details["managedResources"]
    assert resources["hg38"]["dbsnp"] == "unindexed"
    assert resources["hg19"]["ybrowse"] == resources["hg38"]["ybrowse"] == "unindexed"


def test_ref_status_ybrowse_estimate_does_not_open_online_only_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clouds = _status_ybrowse_files(tmp_path, "hg38")
    pointer = tmp_path / "ybrowse" / "hg38" / "current.json"
    _offline(monkeypatch, pointer)
    attempts = _forbid_reads(monkeypatch, {pointer})
    _assert_estimate_approval(
        tmp_path,
        monkeypatch,
        "data/check",
        {"dataset": "ybrowse", "ref": str(tmp_path)},
        clouds,
    )
    assert attempts == []


def test_vep_verify_review_discloses_candidates_under_online_only_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    params = DataCheckParams(dataset="vep", vep_cache=tmp_path, engine="vep-rs")
    version = params.version_dir()
    transcript = version / "transcripts" / "1" / "transcripts.json.gz"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(b"synthetic transcript")
    manifest = version / "CHECKSUMS.sha256"
    manifest.write_text(
        f"{hashlib.sha256(transcript.read_bytes()).hexdigest()}  transcripts/1/transcripts.json.gz\n",
        encoding="ascii",
    )
    _assert_estimate_approval(
        tmp_path,
        monkeypatch,
        "data/check",
        json.loads(json.dumps(params.to_dict(), default=str)),
        {manifest, transcript},
    )


def test_clair3_review_discloses_weights_when_bam_header_is_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = tmp_path / "r941_prom_sup_g5014"
    model.mkdir()
    for name in clair3_models.MODEL_FILES:
        (model / name).write_bytes(b"weight")
    monkeypatch.setattr(clair3_models, "bundled_models_dir", lambda _: tmp_path)
    sample = tmp_path / "sample.bam"
    sample.write_bytes(b"sample")
    _assert_estimate_approval(
        tmp_path,
        monkeypatch,
        "call/small",
        {"caller": "clair3", "input": str(sample), "outdir": str(tmp_path)},
        {sample, model / clair3_models.MODEL_FILES[0]},
    )


@pytest.mark.parametrize(
    "op",
    [
        "annotate/phylop",
        "health/pgx",
        "methylation/regions",
        "clair3",
        "data/check:vep",
    ],
)
def test_offline_rerun_review_discloses_checksum_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    params, cloud = _review_case(tmp_path, monkeypatch, op)
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})
    job = Job(
        id="interrupted-checksum",
        op="call/small" if "caller" in params else op.split(":", 1)[0],
        kind="job",
        status="interrupted",
        params=params,
    )
    with pytest.raises(RequestError) as error:
        describe_rerun(job.snapshot(), PathGuard([tmp_path]))
    assert error.value.code == "file_online_only"
    assert cloud.name in str(error.value)
    assert attempts == []


def test_vep_rerun_review_keeps_cloud_and_public_download_approval_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    params, cloud = _review_case(tmp_path, monkeypatch, "data/get:vep")
    job = Job(
        id="interrupted-vep",
        op="data/get",
        kind="job",
        status="interrupted",
        started=job_timestamp(),
        params={**params, "network": "full"},
    )
    records = tmp_path / "state" / "jobs"
    records.mkdir(parents=True)
    save_record(records, job.record())
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})
    with _serve(tmp_path, [tmp_path], network="full", in_process=True) as client:
        route = f"/jobs/{job.id}/rerun"
        status, refusal = client.request("GET", route)
        assert status == 409
        assert refusal["error"]["code"] == "file_online_only"
        assert refusal["online_only"]["files"] == [cloud.name]
        approve_file = (
            "allow_online_only=1&online_only_digest=" + refusal["online_only"]["digest"]
        )
        status, plan = client.request("GET", f"{route}?{approve_file}")
        assert status == 200 and plan["kind"] == "public-download"
        status, denied = client.request("POST", f"{route}?resume=1&{approve_file}")
        assert (status, denied["error"]["code"]) == (
            403,
            "download_confirmation_required",
        )
        assert client.request(
            "POST", f"{route}?resume=1&download=1&network=full&plan={plan['plan']}"
        ) == (409, refusal)
    assert attempts == []


def test_reviewed_bigwig_public_download_cannot_authorize_a_cloud_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = tmp_path / "downloads" / "phylop_hg38.bw"
    cloud.parent.mkdir()
    cloud.write_bytes(b"synthetic cached track")
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})
    with pytest.raises(RequestError) as refused:
        review_download_plan(
            "resource", "phylop", {"ref": str(tmp_path)}, PathGuard([tmp_path])
        )
    assert refused.value.status == 409
    assert refused.value.code == "file_online_only"
    assert refused.value.to_dict()["online_only"]["files"] == [cloud.name]
    assert attempts == []


@pytest.mark.parametrize(
    "op,field,names,explicit",
    [
        (
            "annotate/cadd",
            "cadd_file",
            ("cadd_hg38.tsv.gz", "cadd_indel_hg38.tsv.gz"),
            False,
        ),
        ("annotate/clinvar", "clinvar_file", ("clinvar_hg38.vcf.gz",), False),
        ("annotate/clinvar", "clinvar_file", ("custom-clinvar.vcf.gz",), True),
        (
            "annotate/chain",
            "",
            ("cadd_hg38.tsv.gz", "cadd_indel_hg38.tsv.gz"),
            False,
        ),
    ],
)
def test_annotation_review_approval_covers_payload_indexes_and_all_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    field: str,
    names: tuple[str, ...],
    explicit: bool,
) -> None:
    sample = write_build_vcf(tmp_path / "sample.vcf")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    targets = [downloads / name for name in names]
    clouds = set()
    for dest in targets:
        for path in (dest, Path(f"{dest}.tbi"), Path(f"{dest}.csi")):
            path.write_bytes(path.name.encode())
            clouds.update((path, _retained_receipt(path)))
    params = {"input": str(sample), "ref": str(tmp_path), "outdir": str(tmp_path)}
    if explicit:
        params[field] = str(targets[0])
    if op == "annotate/chain":
        params["annotations"] = "cadd"
    approved, _ = _assert_estimate_approval(tmp_path, monkeypatch, op, params, clouds)
    with (
        read_scope.limited_to(PathGuard([tmp_path]).allows),
        execution_context.bound(server_job=True, approved_online_only=approved),
    ):
        for dest in targets:
            assert require_annotation_file(str(dest), "unused", dest.name) == str(dest)


@needs_tools("bcftools", "tabix", "bgzip")
@pytest.mark.parametrize("track", ["phylop", "gerp"])
def test_library_bigwig_review_approval_includes_its_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, track: str
) -> None:
    pybigwig = pytest.importorskip("pyBigWig")
    sample = write_build_vcf(tmp_path / "sample.vcf")
    dest = tmp_path / "downloads" / f"{track}_hg38.bw"
    dest.parent.mkdir()
    with pybigwig.open(str(dest), "w") as bw:
        bw.addHeader([("1", 248956422)])
        bw.addEntries("1", 1, values=[4.0], span=1, step=1)
    receipt = _retained_receipt(dest)
    outdir = tmp_path / "output"
    paths = {"input": sample, "ref": tmp_path, "outdir": outdir}
    approved, _ = _assert_estimate_approval(
        tmp_path,
        monkeypatch,
        f"annotate/{track}",
        {field: str(path) for field, path in paths.items()},
        {dest, receipt},
    )
    with execution_context.bound(server_job=True, approved_online_only=approved):
        if track == "phylop":
            run_phylop(AnnotatePhylopParams(input=sample, ref=tmp_path, outdir=outdir))
        else:
            run_gerp(AnnotateGerpParams(input=sample, ref=tmp_path, outdir=outdir))
    assert (outdir / f"{track}_annotated.vcf.gz").is_file()


@pytest.mark.parametrize(
    "op,raw_extra,names",
    [
        (
            "data/get",
            {"dataset": "cadd"},
            ("cadd_hg38.tsv.gz", "cadd_indel_hg38.tsv.gz"),
        ),
        (
            "data/check",
            {"dataset": "gnomad", "release": "2.1.1"},
            ("gnomad_hg38.vcf.bgz", "gnomad_hg19.vcf.bgz"),
        ),
    ],
)
def test_installed_annotation_review_includes_receipts_for_all_existing_indexes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    raw_extra: dict[str, Any],
    names: tuple[str, ...],
) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    clouds = set()
    for name in names:
        for suffix in ("", ".tbi", ".csi"):
            path = downloads / f"{name}{suffix}"
            path.write_bytes(path.name.encode())
            clouds.add(_retained_receipt(path))
    approved, _ = _assert_estimate_approval(
        tmp_path, monkeypatch, op, {**raw_extra, "ref": str(tmp_path)}, clouds
    )
    with execution_context.bound(server_job=True, approved_online_only=approved):
        if raw_extra["dataset"] == "cadd":
            assert annotation_resources.download_cadd(str(tmp_path))
        else:
            check_gnomad(
                DataCheckParams(dataset="gnomad", release="2.1.1", ref=tmp_path)
            )


@pytest.mark.parametrize("cloud_file", ["table", "receipt"])
def test_ref_gtex_late_online_only_refusal_never_downloads_or_replaces_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloud_file: str
) -> None:
    table = gtex_data.path(str(tmp_path))
    receipt, _ = _write_gtex_track(table)
    original = {path: path.read_bytes() for path in (table, receipt)}
    params = DataGetParams(dataset="gtex", ref=tmp_path)
    raw = {"dataset": "gtex", "ref": str(tmp_path)}
    guard = PathGuard([tmp_path])
    manager = estimate_adapter(config_path=tmp_path / "config.toml")
    admitted = manager.prepare_submission(find("data/get"), raw, guard)
    approved = admitted.require_admissible()
    assert not approved
    cloud = receipt if cloud_file == "receipt" else table
    _offline(monkeypatch, cloud)

    def forbid_install(*args: object, **kwargs: object) -> None:
        pytest.fail("GTEx refusal must not become an installation")

    monkeypatch.setattr(gtex_data, "install", forbid_install)
    with (
        execution_context.bound(
            server_job=True, approved_online_only=approved, network_mode="full"
        ),
        pytest.raises(OnlineOnlyError, match=cloud.name),
    ):
        run_gtex(params)
    approved, _ = _assert_estimate_approval(
        tmp_path, monkeypatch, "data/get", raw, {cloud}
    )
    with execution_context.bound(server_job=True, approved_online_only=approved):
        run_gtex(params)
    assert {path: path.read_bytes() for path in original} == original


@pytest.mark.parametrize("suffix", [".txt", ".txt.gz"])
def test_vep_rs_review_approval_covers_table_resume_without_completion_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    request = DataGetParams(
        dataset="vep",
        vep_cache=tmp_path,
        engine="vep-rs",
        assembly="GRCh37",
        variations=False,
    )
    dest = vep_rs.staging_dir(request) / "core_dumps" / f"transcript{suffix}"
    dest.parent.mkdir(parents=True)
    partial = Path(f"{dest}.partial")
    source, state = Path(f"{partial}.source"), Path(f"{partial}.segments")
    url = f"https://example.invalid/{dest.name}"
    revision = Revision(size=10, etag='"v1"')
    url_hash = hashlib.sha256(url.encode()).hexdigest()
    write_source(url, partial, revision)
    state.write_text(
        json.dumps(
            {"url_sha256": url_hash, **revision.to_json(), "received": {"0": 10}}
        ),
        encoding="utf-8",
    )
    approved, _ = _assert_estimate_approval(
        tmp_path,
        monkeypatch,
        "data/get",
        {
            k: v
            for k, v in json.loads(json.dumps(request.to_dict(), default=str)).items()
            if k != "save_config"
        },
        {source, state},
    )
    with execution_context.bound(server_job=True, approved_online_only=approved):
        assert read_source(partial) == (url_hash, revision)
        assert saved_revision(str(state), url) == revision


def test_deepvariant_review_uses_explicit_model_type_before_wes_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"synthetic DeepVariant weights"
    digests = native_deepvariant.WEIGHTS_SHA256["WGS"]
    weights = tmp_path / "weights"
    for name in digests:
        path = weights / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        monkeypatch.setitem(digests, name, hashlib.sha256(data).hexdigest())
    monkeypatch.setitem(settings, native_deepvariant.WEIGHTS_SETTING, str(weights))
    monkeypatch.setattr(native_deepvariant, "installed", lambda: "wgse-deepvariant")
    params = {
        "caller": "deepvariant",
        "input": str(tmp_path / "sample.bam"),
        "model_type": "WGS",
        "wes": True,
    }
    approved, _ = _assert_estimate_approval(
        tmp_path,
        monkeypatch,
        "call/small",
        params,
        {weights / name for name in digests},
    )
    with execution_context.bound(server_job=True, approved_online_only=approved):
        assert native_deepvariant.weights_evidence("WGS")["verified"]
