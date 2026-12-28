"""Regression for unnormalized ratios and unknown-sex-ploidy (issue 856)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import bgzip_index, needs_htslib, vcf_calls, write_fasta
from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from tests.reference_fixture_helpers import reference_for_vcf
from tests.sex_fixtures import distributed_alignment, low_pass_alignment
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.yleaf_helpers import native_tables as native_tables
from wgsextract_cli import api
from wgsextract_cli.api.lineage import (
    LineageYParams,
    YPrivateParams,
    YStrParams,
    y_private,
    y_str,
)
from wgsextract_cli.api.lineage import (
    y as lineage_y,
)
from wgsextract_cli.commands.inspect.metrics import (
    SEX_INFERENCE_VERSION,
    infer_sex_call,
    parse_idxstats,
    sample_sex,
    sample_sex_evidence,
)
from wgsextract_cli.core import quick_sex, read_scope
from wgsextract_cli.core.alignment.info_cache import info_cache_path
from wgsextract_cli.core.artifact_facts import header_lengths
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.quick_sex import detect_sex, file_sex
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.sample_workspace import SampleWorkspace, load_schema, tomllib
from wgsextract_cli.core.utils import WGSExtractError, popen, run_command
from wgsextract_cli.core.y_lineage_gate import y_lineage_diagnostic

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL

_GRCH38_LENGTHS: dict[str, int] = {
    "7": 159345973,
    "19": 58617616,
    "X": 156040895,
    "Y": 57227415,
}
_GRCH38_NONPAR: dict[str, tuple[int, int]] = {
    "X": (2781480, 155701382),
    "Y": (2781480, 26673214),
}
_READ_SEQ = "A" * 100
_READ_QUAL = "I" * 100
_QUICK_SEX_QUERY_FMT = r"%POS\t%END\t%REF\t%ALT\t%FILTER[\t%GT\t%FT]\n"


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


def _pysam_errors(pysam: Any) -> tuple[type[BaseException], ...]:
    samtools_err = getattr(pysam, "SamtoolsError", None)
    if isinstance(samtools_err, type) and issubclass(samtools_err, BaseException):
        return (OSError, ValueError, KeyError, samtools_err)
    return (OSError, ValueError, KeyError)


def _resolve_pinned_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        resolved = Path(configured).resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file():
        return None
    if os.name != "nt" and not os.access(resolved, os.X_OK):
        return None
    return resolved


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        if not candidate:
            return False
        resolved = Path(candidate).resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_file():
        return False
    if os.name != "nt" and not os.access(resolved, os.X_OK):
        return False
    return resolved == expected


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, str) or not cwd:
        return False
    candidate = Path(cwd)
    try:
        return candidate.is_dir() and candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


def _is_bgzf_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            header = fh.read(12)
            if (
                len(header) < 12
                or header[:3] != b"\x1f\x8b\x08"
                or not (header[3] & 0x04)
            ):
                return False
            xlen = struct.unpack("<H", header[10:12])[0]
            extra = fh.read(xlen)
    except OSError:
        return False
    if len(extra) < xlen:
        return False
    pos = 0
    while pos + 4 <= len(extra):
        si1, si2, slen = (
            extra[pos],
            extra[pos + 1],
            struct.unpack("<H", extra[pos + 2 : pos + 4])[0],
        )
        pos += 4
        if pos + slen > len(extra):
            return False
        if si1 == ord("B") and si2 == ord("C") and slen == 2:
            return True
        pos += slen
    return False


def _is_nonneg_ascii_int(value: str) -> bool:
    return value.isascii() and value.isdigit()


def _split_idx_path(target: str) -> tuple[str, str | None]:
    if "##idx##" in target:
        data, idx = target.split("##idx##", 1)
        return data, idx
    return target, None


def _parse_region(region: str) -> tuple[str, int, int] | None:
    if not region or region.startswith("-") or "," in region or ":" not in region:
        return None
    contig, span = region.rsplit(":", 1)
    if not contig or "-" not in span:
        return None
    start_s, end_s = span.split("-", 1)
    if not (_is_nonneg_ascii_int(start_s) and _is_nonneg_ascii_int(end_s)):
        return None
    start, end = int(start_s), int(end_s)
    if start < 1 or end < start:
        return None
    return contig, start, end


def _bgzip_index_fast(plain: Path, dest: Path | None = None) -> str:
    """Bgzip and tabix-index a VCF in-process when pysam is available."""
    pysam = _get_pysam()
    if pysam is None:
        return bgzip_index(plain, dest)
    target = dest or Path(f"{plain}.gz")
    with _PYSAM_LOCK:
        prev = pysam.set_verbosity(0)
        try:
            pysam.tabix_compress(str(plain), str(target), force=True)
            pysam.tabix_index(str(target), preset="vcf", force=True)
            if plain.resolve() != target.resolve():
                plain.unlink(missing_ok=True)
            return str(target)
        except _pysam_errors(pysam):
            return bgzip_index(plain, dest)
        finally:
            pysam.set_verbosity(prev)


def _publish_ready(entry: Path) -> None:
    ready = entry / ".ready"
    tmp_ready = entry / f".ready.{os.getpid()}.tmp"
    tmp_ready.write_bytes(b"ok\n")
    tmp_ready.replace(ready)


def _cached_low_pass_cram(
    tmp_path_factory: pytest.TempPathFactory,
    path: Path,
    *,
    x_spacing: int,
    y_spacing: int,
    auto_spacing: int = 4_000,
    capture_like: bool = False,
    stacked: int = 1,
) -> str:
    """Build or reuse a no-ref low-pass CRAM with narrow slices for fast bedcov."""
    from tests.vep_pgs_helpers import shared_basetemp_cache

    samtools = get_tool_path("samtools")
    assert samtools is not None
    seqs_per_slice = 1500 if stacked > 1 else 200
    spec = {
        "v": 1,
        "x_spacing": x_spacing,
        "y_spacing": y_spacing,
        "auto_spacing": auto_spacing,
        "capture_like": capture_like,
        "stacked": stacked,
        "seqs_per_slice": seqs_per_slice,
    }
    digest = hashlib.sha256(
        json.dumps(spec, sort_keys=True).encode("utf-8") + Path(__file__).read_bytes()
    ).hexdigest()[:24]
    cache_root = shared_basetemp_cache(tmp_path_factory, "sex-inference-lowpass-cram")
    entry = cache_root / digest
    ready = entry / ".ready"
    cram_cached = entry / "s.cram"
    crai_cached = entry / "s.cram.crai"

    if not (ready.is_file() and cram_cached.is_file() and crai_cached.is_file()):
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (
                ready.is_file() and cram_cached.is_file() and crai_cached.is_file()
            ):
                staging = cache_root / f".{digest}.{os.getpid()}.staging"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    staged_cram = staging / "s.cram"
                    pysam = _get_pysam()
                    if pysam is not None:
                        header = {
                            "HD": {"VN": "1.6", "SO": "coordinate"},
                            "SQ": [
                                {"SN": f"chr{c}", "LN": length}
                                for c, length in _GRCH38_LENGTHS.items()
                            ],
                            "RG": [{"ID": "r", "SM": "S"}],
                        }
                        with _PYSAM_LOCK:
                            prev = pysam.set_verbosity(0)
                            try:
                                qual = pysam.qualitystring_to_array(_READ_QUAL)
                                with pysam.AlignmentFile(
                                    str(staged_cram),
                                    "wc",
                                    header=header,
                                    threads=2,
                                    format_options=[
                                        b"no_ref=1",
                                        f"seqs_per_slice={seqs_per_slice}".encode(
                                            "ascii"
                                        ),
                                        b"slices_per_container=1",
                                    ],
                                ) as af:
                                    seg = pysam.AlignedSegment(af.header)
                                    seg.flag = 0
                                    seg.mapping_quality = 60
                                    seg.cigar = ((0, 100),)
                                    seg.query_sequence = _READ_SEQ
                                    seg.query_qualities = qual
                                    seg.set_tag("RG", "r")
                                    for tid, (chrom, spacing) in enumerate(
                                        (
                                            ("7", auto_spacing),
                                            ("19", auto_spacing),
                                            ("X", x_spacing),
                                            ("Y", y_spacing),
                                        )
                                    ):
                                        if not spacing:
                                            continue
                                        lo, hi = _GRCH38_NONPAR.get(
                                            chrom, (1, _GRCH38_LENGTHS[chrom])
                                        )
                                        seg.reference_id = tid
                                        for pos in range(lo, hi - 100, spacing):
                                            if capture_like and pos // 500_000 % 2 != 0:
                                                continue
                                            seg.reference_start = pos - 1
                                            for copy in range(stacked):
                                                seg.query_name = (
                                                    f"A00123:8:HABCDEFXX:2:"
                                                    f"{chrom}:{pos}:{copy}"
                                                )
                                                af.write(seg)
                                pysam.index("-@", "2", str(staged_cram))
                            finally:
                                pysam.set_verbosity(prev)
                    else:
                        fmt = (
                            f"cram,no_ref,seqs_per_slice={seqs_per_slice},"
                            "slices_per_container=1"
                        )
                        cmd = [
                            samtools,
                            "view",
                            "-C",
                            "-O",
                            fmt,
                            "-@",
                            "2",
                            "-o",
                            str(staged_cram),
                            "-",
                        ]
                        proc = popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
                        assert proc.stdin is not None
                        try:
                            hdr_lines = ["@HD\tVN:1.6\tSO:coordinate"]
                            hdr_lines.extend(
                                f"@SQ\tSN:chr{c}\tLN:{length}"
                                for c, length in _GRCH38_LENGTHS.items()
                            )
                            hdr_lines.append("@RG\tID:r\tSM:S")
                            proc.stdin.write(
                                ("\n".join(hdr_lines) + "\n").encode("ascii")
                            )
                            batch: list[str] = []
                            for chrom, spacing in (
                                ("7", auto_spacing),
                                ("19", auto_spacing),
                                ("X", x_spacing),
                                ("Y", y_spacing),
                            ):
                                if not spacing:
                                    continue
                                lo, hi = _GRCH38_NONPAR.get(
                                    chrom, (1, _GRCH38_LENGTHS[chrom])
                                )
                                for pos in range(lo, hi - 100, spacing):
                                    if capture_like and pos // 500_000 % 2 != 0:
                                        continue
                                    for copy in range(stacked):
                                        batch.append(
                                            f"A00123:8:HABCDEFXX:2:{chrom}:{pos}:{copy}"
                                            f"\t0\tchr{chrom}\t{pos}\t60\t100M\t*\t0\t0"
                                            f"\t{_READ_SEQ}\t{_READ_QUAL}\tRG:Z:r\n"
                                        )
                                        if len(batch) >= 8_192:
                                            proc.stdin.write(
                                                "".join(batch).encode("ascii")
                                            )
                                            batch.clear()
                            if batch:
                                proc.stdin.write("".join(batch).encode("ascii"))
                        finally:
                            proc.stdin.close()
                            stderr = (
                                proc.stderr.read().decode("utf-8", "replace")
                                if proc.stderr
                                else ""
                            )
                            if proc.stderr is not None:
                                proc.stderr.close()
                            rc = proc.wait()
                            if rc != 0:
                                raise RuntimeError(
                                    f"samtools view failed ({rc}): {stderr}"
                                )
                        run_command([samtools, "index", "-@", "2", str(staged_cram)])
                    entry.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(staged_cram, cram_cached)
                    shutil.copy2(Path(f"{staged_cram}.crai"), crai_cached)
                    _publish_ready(entry)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging, ignore_errors=True)

    out = path.with_suffix(".cram")
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cram_cached, out)
    shutil.copy2(crai_cached, Path(f"{out}.crai"))
    return str(out)


def _cached_snp_bam(
    tmp_path_factory: pytest.TempPathFactory, dest_dir: Path
) -> tuple[str, str]:
    from tests.test_sample_ploidy import _snp_bam
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "sex-inference-snp-bam")
    entry = cache_root / "chrX-chrY-chr7"
    ready = entry / ".ready"
    manifest = entry / "manifest.json"
    if not (ready.is_file() and manifest.is_file()):
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (ready.is_file() and manifest.is_file()):
                staging = cache_root / f".snp-bam.{os.getpid()}.staging"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    ref_s, bam_s = _snp_bam(staging, "chrX", "chrY", "chr7")
                    entry.mkdir(parents=True, exist_ok=True)
                    copied: list[str] = []
                    for item in staging.iterdir():
                        if item.is_file():
                            shutil.copy2(item, entry / item.name)
                            copied.append(item.name)
                    manifest.write_bytes(
                        json.dumps(
                            {
                                "ref": Path(ref_s).name,
                                "bam": Path(bam_s).name,
                                "files": copied,
                            }
                        ).encode("utf-8")
                    )
                    _publish_ready(entry)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging, ignore_errors=True)

    meta = json.loads(manifest.read_text(encoding="utf-8"))
    dest_dir.mkdir(parents=True, exist_ok=True)
    for name in meta["files"]:
        shutil.copy2(entry / name, dest_dir / name)
    return str(dest_dir / meta["ref"]), str(dest_dir / meta["bam"])


@pytest.fixture(autouse=True)
def _fast_sex_inference_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    from tests._vcf_cli_helpers import install_cached_build_parser
    from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
    from tests.session_probe_cache import install_session_probe_cache
    from wgsextract_cli.core import process_registry

    del reuse_tool_versions
    install_cached_build_parser(monkeypatch)
    samtools_expected = _resolve_pinned_tool("samtools")
    bcftools_expected = _resolve_pinned_tool("bcftools")
    trusted: list[Any] = []

    if (
        os.name != "nt"
        and _get_pysam() is not None
        and (samtools_expected is not None or bcftools_expected is not None)
    ):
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
                os.name != "nt"
                and factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and isinstance(command, Sequence)
                and not isinstance(command, (str, bytes))
                and len(command) >= 3
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stdout") == subprocess.PIPE
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                path_env: str | None
                if env is None:
                    path_env = os.environ.get("PATH", "")
                elif isinstance(env, Mapping) and isinstance(env.get("PATH"), str):
                    path_env = env["PATH"]
                else:
                    path_env = None

                if path_env is not None:
                    is_samtools = _matches_tool(command[0], samtools_expected, path_env)
                    is_bcftools = not is_samtools and _matches_tool(
                        command[0], bcftools_expected, path_env
                    )
                    if is_samtools or is_bcftools:
                        str_args: list[str] = []
                        for part in command[1:]:
                            raw = (
                                os.fspath(part)
                                if isinstance(part, os.PathLike)
                                else part
                            )
                            if not isinstance(raw, str):
                                str_args = []
                                break
                            str_args.append(raw)

                        out_text: str | None = None
                        pysam = _get_pysam()
                        if pysam is not None and str_args:
                            # Always delegate plain `samtools view -H` (without --no-PG)
                            # and all CRAM / --reference queries to real samtools.
                            if (
                                is_samtools
                                and len(str_args) == 11
                                and str_args[0] == "coverage"
                                and str_args[1] == "-H"
                                and str_args[2] == "-q"
                                and _is_nonneg_ascii_int(str_args[3])
                                and str_args[4] == "-Q"
                                and _is_nonneg_ascii_int(str_args[5])
                                and str_args[6] == "--ff"
                                and not str_args[7].startswith("-")
                                and str_args[8] == "-r"
                                and _parse_region(str_args[9]) is not None
                            ):
                                data_path, idx_path = _split_idx_path(str_args[10])
                                bai_ok = (
                                    Path(idx_path).is_file()
                                    if idx_path is not None
                                    else Path(f"{data_path}.bai").is_file()
                                )
                                if (
                                    not data_path.startswith("-")
                                    and Path(data_path).is_file()
                                    and bai_ok
                                    and _is_bgzf_file(Path(data_path))
                                ):
                                    with _PYSAM_LOCK:
                                        prev = pysam.set_verbosity(0)
                                        try:
                                            out_text = pysam.coverage(*str_args[1:])
                                        except _pysam_errors(pysam):
                                            out_text = None
                                        finally:
                                            pysam.set_verbosity(prev)
                            elif (
                                is_samtools
                                and len(str_args) == 11
                                and str_args[:9]
                                == [
                                    "bedcov",
                                    "-c",
                                    "-j",
                                    "-d",
                                    "1",
                                    "-Q",
                                    "20",
                                    "-G",
                                    "SUPPLEMENTARY",
                                ]
                                and not str_args[9].startswith("-")
                                and Path(str_args[9]).is_file()
                            ):
                                data_path, idx_path = _split_idx_path(str_args[10])
                                bai_ok = (
                                    Path(idx_path).is_file()
                                    if idx_path is not None
                                    else Path(f"{data_path}.bai").is_file()
                                )
                                if (
                                    not data_path.startswith("-")
                                    and Path(data_path).is_file()
                                    and bai_ok
                                    and _is_bgzf_file(Path(data_path))
                                ):
                                    with _PYSAM_LOCK:
                                        prev = pysam.set_verbosity(0)
                                        try:
                                            out_text = pysam.bedcov(*str_args[1:])
                                        except _pysam_errors(pysam):
                                            out_text = None
                                        finally:
                                            pysam.set_verbosity(prev)
                            elif (
                                is_samtools
                                and str_args[0] == "quickcheck"
                                and str_args[1:-1] in (["-v"], ["-v", "-u"])
                                and not str_args[-1].startswith("-")
                                and Path(str_args[-1]).is_file()
                                and _is_bgzf_file(Path(str_args[-1]))
                            ):
                                with _PYSAM_LOCK:
                                    prev = pysam.set_verbosity(0)
                                    try:
                                        out_text = pysam.quickcheck(*str_args[1:])
                                    except _pysam_errors(pysam):
                                        out_text = None
                                    finally:
                                        pysam.set_verbosity(prev)
                            elif (
                                is_samtools
                                and len(str_args) == 2
                                and str_args[0] == "idxstats"
                                and not str_args[1].startswith("-")
                                and Path(str_args[1]).is_file()
                                and Path(f"{str_args[1]}.bai").is_file()
                                and _is_bgzf_file(Path(str_args[1]))
                            ):
                                with _PYSAM_LOCK:
                                    prev = pysam.set_verbosity(0)
                                    try:
                                        out_text = pysam.idxstats(str_args[1])
                                    except _pysam_errors(pysam):
                                        out_text = None
                                    finally:
                                        pysam.set_verbosity(prev)
                            elif (
                                is_bcftools
                                and len(str_args) == 4
                                and str_args[:3] == ["view", "--no-version", "-h"]
                            ):
                                data_path, _ = _split_idx_path(str_args[3])
                                if (
                                    not data_path.startswith("-")
                                    and Path(data_path).is_file()
                                    and _is_bgzf_file(Path(data_path))
                                ):
                                    with _PYSAM_LOCK:
                                        prev = pysam.set_verbosity(0)
                                        try:
                                            with pysam.VariantFile(data_path) as vf:
                                                out_text = str(vf.header)
                                        except _pysam_errors(pysam):
                                            out_text = None
                                        finally:
                                            pysam.set_verbosity(prev)
                            elif (
                                is_bcftools
                                and len(str_args) == 7
                                and str_args[0] == "query"
                                and str_args[1] == "--allow-undef-tags"
                                and str_args[2] == "-r"
                                and str_args[4] == "-f"
                                and str_args[5] == _QUICK_SEX_QUERY_FMT
                            ):
                                parsed = _parse_region(str_args[3])
                                data_path, idx_path = _split_idx_path(str_args[6])
                                tbi_path = (
                                    idx_path
                                    if idx_path is not None
                                    else f"{data_path}.tbi"
                                )
                                if (
                                    parsed is not None
                                    and not data_path.startswith("-")
                                    and Path(data_path).is_file()
                                    and Path(tbi_path).is_file()
                                    and _is_bgzf_file(Path(data_path))
                                ):
                                    contig, start, end = parsed
                                    with _PYSAM_LOCK:
                                        prev = pysam.set_verbosity(0)
                                        try:
                                            with pysam.VariantFile(
                                                data_path, index_filename=tbi_path
                                            ) as vf:
                                                if len(vf.header.samples) == 1:
                                                    lines: list[str] = []
                                                    for rec in vf.fetch(
                                                        contig, start - 1, end
                                                    ):
                                                        alts = (
                                                            ",".join(rec.alts)
                                                            if rec.alts
                                                            else "."
                                                        )
                                                        flt = (
                                                            ";".join(rec.filter.keys())
                                                            if rec.filter
                                                            else "."
                                                        )
                                                        sample = next(
                                                            iter(rec.samples.values())
                                                        )
                                                        raw_gt = sample.get("GT")
                                                        if raw_gt is None:
                                                            gt_str = "."
                                                        else:
                                                            sep = (
                                                                "|"
                                                                if sample.phased
                                                                else "/"
                                                            )
                                                            gt_str = sep.join(
                                                                "."
                                                                if a is None
                                                                else str(a)
                                                                for a in raw_gt
                                                            )
                                                        ft_val = sample.get("FT")
                                                        ft_str = (
                                                            "."
                                                            if ft_val is None
                                                            else (
                                                                ";".join(ft_val)
                                                                if isinstance(
                                                                    ft_val,
                                                                    (tuple, list),
                                                                )
                                                                else str(ft_val)
                                                            )
                                                        )
                                                        lines.append(
                                                            f"{rec.pos}\t{rec.stop}\t"
                                                            f"{rec.ref}\t{alts}\t{flt}"
                                                            f"\t{gt_str}\t{ft_str}\n"
                                                        )
                                                    out_text = "".join(lines)
                                        except _pysam_errors(pysam):
                                            out_text = None
                                        finally:
                                            pysam.set_verbosity(prev)

                        if out_text is not None:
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
                                "",
                                text=is_text,
                                fallback_stream=sys.stderr,
                            )
                            return _CompletedProcess(
                                [str(part) for part in command],
                                0,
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

    install_session_probe_cache(monkeypatch, tmp_path_factory, trusted_spawns=trusted)


@pytest.mark.parametrize(("extension", "sex"), [("bam", "Female"), ("cram", "Male")])
def test_2102_quick_alignment_sex_requires_an_index(
    tmp_path: Path, extension: str, sex: str
) -> None:
    bam = Path(
        distributed_alignment(
            tmp_path / "sample.bam",
            **({"x_depth": 4, "y_depth": 0} if sex == "Female" else {}),
        )
    )
    path = bam
    if extension == "cram":
        path = bam.with_suffix(".cram")
        run_command(
            ["samtools", "view", "-C", "-O", "cram,no_ref", "-o", str(path), str(bam)]
        )
        run_command(["samtools", "index", str(path)])
    workspace = SampleWorkspace(tmp_path)
    evidence, _ = file_sex(path, workspace=workspace)
    assert evidence.value == sex
    assert evidence.method == "chrX/chrY depth"
    detected = workspace.detected("sex", path)
    assert detected is not None and detected.value == sex
    index = Path(f"{path}.{('bai' if extension == 'bam' else 'crai')}")
    index.unlink()
    result = detect_sex(path)
    assert result.value == "Unknown" and "no local index" in result.method
    assert not index.exists()


@pytest.mark.parametrize(
    ("symbolic", "gt_x", "gt_y", "suffix", "expected"),
    [
        ("<NON_REF>", "1", "1", "gvcf.gz", "Male"),
        ("<NON_REF>", "0/1", "./.", "gvcf.bgz", "Female"),
        ("<*>", "0/1", "./.", "g.vcf.gz", "Female"),
        ("<NON_REF>", "0/1", None, "gvcf.gz", "Unknown"),
    ],
)
def test_2105_screen_uses_real_gvcf_alleles_but_not_absence_of_y_records(
    tmp_path: Path,
    symbolic: str,
    gt_x: str,
    gt_y: str | None,
    suffix: str,
    expected: str,
) -> None:
    plain = tmp_path / "sample.g.vcf"
    plain.write_bytes(
        (
            "##fileformat=VCFv4.2\n##contig=<ID=chrX,length=156040895>\n"
            "##contig=<ID=chrY,length=57227415>\n"
            f'##ALT=<ID={symbolic[1:-1]},Description="Uncalled alternate alleles">\n'
            '##INFO=<ID=END,Number=1,Type=Integer,Description="End position">\n'
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tONE\n"
            + "".join(
                f"chrX\t{start + 1000 * i}\t.\tA\tG,{symbolic}\t60\tPASS\t.\tGT\t{gt_x}\n"
                for start in (22_000_000, 60_000_000)
                for i in range(24)
            )
            + "".join(
                (
                    f"chrY\t{start - 400_000}\t.\tA\t{symbolic}\t.\tPASS\tEND={start + 180_000}\tGT\t./.\n"
                    if gt_y == "./."
                    else "".join(
                        f"chrY\t{start + 1000 * i}\t.\tA\tG,{symbolic}\t60\tPASS\t.\tGT\t{gt_y}\n"
                        for i in range(24)
                    )
                )
                for start in (5_900_000, 11_800_000)
                if gt_y is not None
            )
        ).encode("utf-8")
    )
    evidence = detect_sex(Path(_bgzip_index_fast(plain, tmp_path / f"sample.{suffix}")))
    assert evidence.value == expected


@pytest.mark.parametrize(
    ("block_width", "expected"),
    [(50, "Male"), (100, "Male"), (50, "Female"), (100, "Female"), (100, "Unknown")],
)
def test_2105_dense_gvcf_blocks_do_not_hide_sex_chromosome_evidence(
    tmp_path: Path,
    block_width: int,
    expected: str,
) -> None:
    male = expected == "Male"
    symbolic = "<NON_REF>" if male else "<*>"
    header = (
        "##fileformat=VCFv4.2\n##contig=<ID=chrX,length=156040895>\n"
        "##contig=<ID=chrY,length=57227415>\n"
        f'##ALT=<ID={symbolic[1:-1]},Description="Uncalled alternate alleles">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End position">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tONE\n"
    )
    plain = tmp_path / "dense.g.vcf"
    chunks = [header]
    for chrom, starts in (
        ("chrX", (22_000_000, 60_000_000)),
        ("chrY", (5_900_000, 11_800_000)),
    ):
        for start in starts:
            # The informative variants follow hundreds of short reference
            # blocks in each sampled window, as in a reference-confidence VCF.
            for i, pos in enumerate(range(start, start + 60_000, block_width)):
                if 200 <= i < 224 and (male or chrom == "chrX"):
                    gt = "1" if male else "0/1"
                    chunks.append(
                        f"{chrom}\t{pos}\t.\tA\tG,{symbolic}\t60\tPASS\t.\tGT\t{gt}\n"
                    )
                else:
                    gt = "0" if male else "0/0" if chrom == "chrX" else "./."
                    if expected == "Unknown" and chrom == "chrY" and i == 300:
                        gt = "0"
                    chunks.append(
                        f"{chrom}\t{pos}\t.\tA\t{symbolic}\t.\tPASS\t"
                        f"END={pos + block_width - 1}\tGT\t{gt}\n"
                    )
    plain.write_bytes("".join(chunks).encode("utf-8"))
    vcf = Path(_bgzip_index_fast(plain))
    assert detect_sex(vcf).value == expected
    if expected == "Female":
        result = lineage_y(LineageYParams(input=vcf), check=False)
        assert result.error and result.error.code == "no_y_chromosome"


@pytest.mark.parametrize(
    ("gt_x", "gt_y", "expected"),
    [
        ("A", "A", "Male"),
        ("AG", "--", "Female"),
        ("AG", None, "Female"),
        ("AA", None, "Unknown"),
        ("AA", "--", "Unknown"),
    ],
)
def test_2102_raw_kit_sex_uses_nonpar_markers(
    tmp_path: Path,
    gt_x: str,
    gt_y: str | None,
    expected: str,
) -> None:
    kit = tmp_path / "kit.txt"
    kit.write_bytes(
        (
            "# generated by 23andMe using build 37\n# rsid\tchromosome\tposition\tgenotype\n"
            + "".join(f"rs{i}\tX\t{3_000_000 + i}\t{gt_x}\n" for i in range(60))
            + "".join(
                f"rs{i}\tY\t{3_000_000 + i}\t{gt_y}\n"
                for i in range(60, 80)
                if gt_y is not None
            )
        ).encode("utf-8")
    )
    assert detect_sex(kit, raw=True).value == expected


def test_2102_y_haplogroup_refuses_a_female_bam_before_analysis(tmp_path: Path) -> None:
    bam = Path(distributed_alignment(tmp_path / "female.bam", x_depth=4, y_depth=0))
    out = tmp_path / "out"
    result = lineage_y(LineageYParams(input=bam, outdir=out), check=False)
    assert result.exit_code == 1
    assert result.error is not None and result.error.code == "no_y_chromosome"
    assert "female, from chrX/chrY depth" in result.error.message
    assert "use mtDNA instead" in result.error.message
    assert not (out / "yleaf").exists()


def test_2105_all_y_operations_check_low_pass_alignments(tmp_path: Path) -> None:
    bam = Path(low_pass_alignment(tmp_path / "female", x_spacing=4000, y_spacing=0))
    assert detect_sex(bam).value == "Unknown"
    out = tmp_path / "out"
    for result in (
        lineage_y(LineageYParams(input=bam, outdir=out), check=False),
        y_private(YPrivateParams(input=bam, outdir=out), check=False),
        y_str(YStrParams(input=bam, outdir=out), check=False),
    ):
        assert result.exit_code == 1
        assert result.error and result.error.code == "no_y_chromosome"
        assert "low-pass screening" in result.error.message


def test_2105_timed_out_low_pass_measurement_stays_unknown(tmp_path: Path) -> None:
    bam = low_pass_alignment(tmp_path / "female", x_spacing=4000, y_spacing=0)
    stats, *_ = parse_idxstats(bam)

    def clock_limited_output(command: list[str]) -> str:
        if command[1] == "bedcov":
            raise subprocess.TimeoutExpired(command, 0)
        return run_command(command, capture_output=True).stdout

    call = infer_sex_call(stats, alignment=bam, quick_output=clock_limited_output)
    assert call.sex == "Unknown"
    assert call.confidence == "low"


def test_2105_y_screen_reuses_current_info_in_the_command_outdir(
    tmp_path: Path,
) -> None:
    bam = Path(distributed_alignment(tmp_path / "female.bam", x_depth=4, y_depth=0))
    out = tmp_path / "existing-output"
    api.inspect.inspect(api.InspectParams(input=bam, detailed=True, outdir=out))
    cache = info_cache_path(bam, out)
    record = json.loads(cache.read_text(encoding="utf-8"))
    assert record["sex_inference_version"] == SEX_INFERENCE_VERSION
    Path(f"{bam}.bai").unlink()
    assert detect_sex(bam).value == "Unknown"
    result = lineage_y(LineageYParams(input=bam, outdir=out), check=False)
    assert result.error and result.error.code == "no_y_chromosome"
    assert not Path(f"{bam}.bai").exists()


def test_2105_reference_dependent_cram_is_screened_with_the_library_fasta(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    bam = Path(distributed_alignment(inputs / "female.bam", x_depth=4, y_depth=0))
    header = run_command(["samtools", "view", "-H", bam], capture_output=True).stdout
    header_vcf_text = (
        "##fileformat=VCFv4.2\n"
        + "".join(
            f"##contig=<ID={name},length={length}>\n"
            for name, length in header_lengths(header).items()
        )
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    # One window per CRAM slice keeps random-access coverage checks fast without
    # changing the reference-dependent (embed_ref=0) encoding or out-of-scope UR.
    cram_fmt = "cram,embed_ref=0,seqs_per_slice=400,slices_per_container=1"
    cram = inputs / "female.cram"
    library = tmp_path / "library"
    library.mkdir()
    samtools = get_tool_path("samtools")
    if samtools and cacheable_tool(samtools):
        key = b"test_2105_ref_dependent_cram_ref_v1\0" + header_vcf_text.encode("utf-8")

        def build(root: Path) -> None:
            vcf = root / "reference.vcf"
            vcf.write_bytes(header_vcf_text.encode("utf-8"))
            reference_for_vcf(root / "original.fa.gz", vcf)

        cached = prepared_files(
            key,
            samtools,
            (
                "original.fa.gz",
                "original.fa.gz.fai",
                "original.fa.gz.gzi",
            ),
            build,
        )
        original = cached / "original.fa.gz"
        # Encode against the live published cached reference path (outside
        # [inputs, library]) so the CRAM header's UR points to an existing
        # out-of-scope file and never a staging path.
        cram_digest = hashlib.sha256(
            f"{original}\0{cram_fmt}\0".encode() + bam.read_bytes()
        ).hexdigest()[:24]
        cram_cache_root = shared_basetemp_cache(
            tmp_path_factory, "sex-inference-ref-cram"
        )
        cram_entry = cram_cache_root / cram_digest
        cram_ready = cram_entry / ".ready"
        cram_cached = cram_entry / "female.cram"
        crai_cached = cram_entry / "female.cram.crai"
        if not (
            cram_ready.is_file() and cram_cached.is_file() and crai_cached.is_file()
        ):
            cram_cache_root.mkdir(parents=True, exist_ok=True)
            with build_lock(str(cram_entry) + ".lock"):
                if not (
                    cram_ready.is_file()
                    and cram_cached.is_file()
                    and crai_cached.is_file()
                ):
                    staging = cram_cache_root / f".{cram_digest}.{os.getpid()}.staging"
                    if staging.exists():
                        shutil.rmtree(staging)
                    staging.mkdir(parents=True)
                    try:
                        staged_cram = staging / "female.cram"
                        run_command(
                            [
                                samtools,
                                "view",
                                "-C",
                                "-O",
                                cram_fmt,
                                "-T",
                                original,
                                "-o",
                                staged_cram,
                                bam,
                            ]
                        )
                        run_command([samtools, "index", staged_cram])
                        cram_entry.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(staged_cram, cram_cached)
                        shutil.copy2(Path(f"{staged_cram}.crai"), crai_cached)
                        _publish_ready(cram_entry)
                    finally:
                        if staging.exists():
                            shutil.rmtree(staging, ignore_errors=True)
        shutil.copy2(cram_cached, cram)
        shutil.copy2(crai_cached, Path(f"{cram}.crai"))
        for suffix in ("", ".fai", ".gzi"):
            copy_prepared(
                cached / f"original.fa.gz{suffix}",
                library / f"GRCh38.fa.gz{suffix}",
            )
    else:
        header_vcf = tmp_path / "reference.vcf"
        header_vcf.write_bytes(header_vcf_text.encode("utf-8"))
        original = reference_for_vcf(tmp_path / "original.fa.gz", header_vcf)
        run_command(
            [
                "samtools",
                "view",
                "-C",
                "-O",
                cram_fmt,
                "-T",
                original,
                "-o",
                cram,
                bam,
            ]
        )
        run_command(["samtools", "index", cram])
        for suffix in ("", ".fai", ".gzi"):
            (library / f"GRCh38.fa.gz{suffix}").write_bytes(
                Path(f"{original}{suffix}").read_bytes()
            )
    # Without read_scope, the CRAM's embedded UR resolves to the live external reference.
    assert detect_sex(cram).value == "Female"
    incomplete = write_fasta(library / "incomplete.fa", {"chr1": "A"})
    # The CRAM's historical UR points outside these folders after import.
    with read_scope.limited_to_folders([inputs, library]):
        outside_uri = detect_sex(cram)
        assert outside_uri.value == "Unknown"
        assert outside_uri.method == "the CRAM reference is outside the allowed folders"
        assert detect_sex(cram, ref=incomplete).value == "Unknown"
        diagnostic = y_lineage_diagnostic(cram, ref=library, force=False)
        assert diagnostic and diagnostic.blocked
        result = lineage_y(LineageYParams(input=cram, ref=library), check=False)
        assert (
            result.error and result.error.code == diagnostic.code == "no_y_chromosome"
        )
        resolved = library / "GRCh38.fa.gz"
        index = Path(f"{resolved}.fai")
        index.unlink()
        assert detect_sex(cram, ref=resolved).value == "Unknown"
        assert not index.exists()


@pytest.mark.parametrize("file_declared", [False, True])
def test_2105_trio_y_gate_only_honors_the_files_own_declaration(
    tmp_path: Path,
    native_tables: Path,
    file_declared: bool,
) -> None:
    folder = tmp_path / "mother"
    folder.mkdir()
    plain = folder / "trio.vcf"
    plain.write_bytes(
        (
            "##fileformat=VCFv4.2\n##contig=<ID=chrY,length=57227415>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tMOM\tDAD\tCHILD\n"
            + "".join(
                f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t.:0\t{gt}:20\t.:0\n"
                for pos, gt in (
                    (100, 1),
                    (110, 1),
                    (120, 1),
                    (130, 1),
                    (140, 0),
                    (150, 0),
                )
            )
        ).encode("utf-8")
    )
    vcf = Path(_bgzip_index_fast(plain))
    if file_declared:
        run_wgsextract(
            "library", "facts", "set", "--input", str(vcf), "--sex", "Female"
        )
    (folder / "genome-config.toml").write_bytes(b"")
    run_wgsextract(
        "library", "facts", "set", "--workspace", str(folder), "--sex", "Female"
    )
    if not file_declared:
        mother_bam = Path(
            distributed_alignment(folder / "mother.bam", x_depth=4, y_depth=0)
        )
        _, mother_evidence = file_sex(mother_bam)
        assert mother_evidence and mother_evidence.value == "Female"
    assert detect_sex(vcf).value == "Unknown"
    expected_code = "no_y_chromosome" if file_declared else "y_sex_unknown"
    index = Path(f"{vcf}.tbi")
    saved_index = index.rename(index.with_suffix(".saved"))
    diagnostic = y_lineage_diagnostic(vcf, ref=None, force=False, sample="DAD")
    assert diagnostic and diagnostic.code == expected_code
    assert not index.exists()
    saved_index.rename(index)

    params = LineageYParams(input=vcf, sample="DAD", no_ref_inference=True)
    if file_declared:
        blocked = lineage_y(params, check=False)
        assert blocked.error and blocked.error.code == expected_code
        params = replace(params, force=True)
    result = lineage_y(params)
    assert result.metrics["haplogroup"] == "R1b1"
    expected_warning = "y_sex_forced" if file_declared else "y_sex_unknown"
    assert expected_warning in {warning.code for warning in result.warnings}


def test_2102_y_haplogroup_unknown_warns_and_force_respects_explicit_opt_in(
    tmp_path: Path,
    native_tables: Path,
) -> None:
    plain = tmp_path / "kit.vcf"
    plain.write_bytes(
        (
            "##fileformat=VCFv4.2\n##contig=<ID=chrX,length=156040895>\n"
            "##contig=<ID=chrY,length=57227415>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tONE\n"
            + "".join(
                f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t{gt}:20\n"
                for pos, gt in (
                    (100, 1),
                    (110, 1),
                    (120, 1),
                    (130, 1),
                    (140, 0),
                    (150, 0),
                )
            )
        ).encode("utf-8")
    )
    vcf = Path(_bgzip_index_fast(plain))
    params = LineageYParams(
        input=vcf, no_ref_inference=True, outdir=tmp_path / "unknown"
    )
    unknown = lineage_y(params)
    assert unknown.metrics["haplogroup"] == "R1b1"
    assert "y_sex_unknown" in {warning.code for warning in unknown.warnings}
    run_wgsextract("library", "facts", "set", "--input", str(vcf), "--sex", "Female")
    refused = lineage_y(params, check=False)
    assert refused.error and refused.error.code == "no_y_chromosome"
    assert "female, declared" in refused.error.message
    forced = lineage_y(replace(params, force=True, outdir=tmp_path / "forced"))
    assert forced.metrics["haplogroup"] == "R1b1"
    assert "y_sex_forced" in {warning.code for warning in forced.warnings}


@pytest.mark.parametrize("build", ["GRCh37", "GRCh38"])
@pytest.mark.parametrize(
    ("options", "sex"),
    [
        ({"x_depth": 4, "y_depth": 0}, "Female"),
        ({}, "Male"),
        ({"y_depth": 0}, "Unknown"),  # X0-like: one X does not imply XY
        ({"auto_depth": 0}, "Unknown"),
        ({"auto_depth": 1, "x_depth": 1, "y_depth": 0}, "Unknown"),
        ({"narrow_x": True}, "Unknown"),  # unequal capture breadth
        ({"par_only": True}, "Unknown"),
        ({"extra_flags": 1024}, "Unknown"),  # duplicated reads are not support
    ],
)
def test_issue_856_nonpar_normalization_on_fake_genomes(
    tmp_path: Path, build: str, options: dict[str, int | bool], sex: str
) -> None:
    bam = distributed_alignment(tmp_path / "S.bam", build=build, **options)
    rows, *_ = parse_idxstats(bam)
    call = infer_sex_call(rows, alignment=bam)
    assert call.sex == sex
    assert call.confidence == ("low" if sex == "Unknown" else "medium")
    assert infer_sex_call(rows).sex == "Unknown"


def test_issue_856_unknown_sex_ploidy_refuses_until_explicit_override(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    ref, bam = _cached_snp_bam(tmp_path_factory, tmp_path / "sample")
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="Unknown sex"):
        run_wgsextract(
            "call",
            "small",
            "--input",
            bam,
            "--ref",
            ref,
            "--outdir",
            str(out),
            "--ploidy",
            "GRCh38",
            "--threads",
            "1",
        )
    snp_name = f"{Path(bam).stem}_snp.vcf.gz"
    assert not (out / snp_name).exists()
    observed = SampleWorkspace(tmp_path / "sample").detected("sex", bam)
    assert observed is not None
    assert observed.value == "Unknown" and observed.confidence == "low"
    jsonschema.validate(
        tomllib.loads(
            (tmp_path / "sample" / "wgsextract.sample.toml").read_text(encoding="utf-8")
        ),
        load_schema(),
    )
    numeric_out = tmp_path / "numeric"
    run_wgsextract(
        "call",
        "small",
        "--input",
        bam,
        "--ref",
        ref,
        "--outdir",
        str(numeric_out),
        "--ploidy",
        "2",
        "--threads",
        "1",
    )
    assert all(row[-1] == "1/1" for row in vcf_calls(numeric_out / snp_name))
    ploidy_file = tmp_path / "diploid.ploidy"
    ploidy_file.write_bytes(b"* * * M 2\n* * * F 2\n")
    custom_out = tmp_path / "custom"
    run_wgsextract(
        "call",
        "small",
        "--input",
        bam,
        "--ref",
        ref,
        "--outdir",
        str(custom_out),
        "--ploidy-file",
        str(ploidy_file),
        "--threads",
        "1",
    )
    assert all(row[-1] == "1/1" for row in vcf_calls(custom_out / snp_name))
    run_wgsextract("library", "facts", "set", "--input", bam, "--sex", "Male")
    result = CommandResult(command="call small")
    with collecting(result):
        run_wgsextract(
            "call",
            "small",
            "--input",
            bam,
            "--ref",
            ref,
            "--outdir",
            str(out),
            "--ploidy",
            "GRCh38",
            "--threads",
            "1",
        )
    assert result.metrics["observed_sex"] == "Unknown"
    assert result.metrics["sex_confidence"] == "low"
    assert result.metrics["declared_sex"] == result.metrics["effective_sex"] == "Male"
    calls = vcf_calls(out / snp_name)
    assert next(row for row in calls if row[0] == "chrY")[-1] == "1"
    observed = SampleWorkspace(tmp_path / "sample").detected("sex", bam)
    assert observed is not None and observed.value == "Unknown"


def test_issue_856_info_preserves_observed_and_declared_sex(tmp_path: Path) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    run_wgsextract("library", "facts", "set", "--input", bam, "--sex", "Female")
    result = api.inspect.inspect(
        api.InspectParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    assert result.metrics["sex"] == "Male"
    assert result.metrics["sex_confidence"] == "medium"
    assert result.metrics["declared_sex"] == "Female"
    assert result.details is not None and result.details["sex_call"][0] == "Male"
    assert SampleWorkspace(tmp_path).overrides(bam)["sex"] == "Female"


def test_issue_856_unknown_measurement_recovers_after_index_restored(
    tmp_path: Path,
) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    run_wgsextract("library", "facts", "set", "--input", bam, "--platform", "illumina")
    Path(bam + ".bai").unlink()
    first = api.inspect.inspect(
        api.InspectParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    assert first.metrics["sex"] == "Unknown"
    assert SampleWorkspace(tmp_path).detected("sex", bam) is None
    run_command(["samtools", "index", bam])
    assert sample_sex(bam) == "Male"
    second = api.inspect.inspect(
        api.InspectParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    assert second.metrics["sex"] == "Male"
    observed = SampleWorkspace(tmp_path).detected("sex", bam)
    assert observed is not None and observed.confidence == "medium"


def test_issue_856_fast_info_discards_retired_sex_cache(tmp_path: Path) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    api.inspect.inspect(
        api.InspectParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    cache = Path(bam).parent / "manifests" / f"{Path(bam).name}.wgse_info.json"
    old = json.loads(cache.read_text(encoding="utf-8"))
    old.update(
        sex_inference_version=2,
        gender="Female",
        sex_call=["Female", "raw X/Y reads", "high"],
    )
    cache.write_text(json.dumps(old), encoding="utf-8")
    result = api.inspect.inspect(api.InspectParams(input=Path(bam), outdir=tmp_path))
    assert "sex" not in result.metrics
    assert result.details is not None and "sex_call" not in result.details


def test_issue_856_unavailable_sex_keeps_other_cached_info(tmp_path: Path) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    Path(bam + ".bai").unlink()
    api.inspect.inspect(
        api.InspectParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    cache = Path(bam).parent / "manifests" / f"{Path(bam).name}.wgse_info.json"
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["avg_read_len"] = 123
    cache.write_text(json.dumps(data), encoding="utf-8")
    result = api.inspect.inspect(
        api.InspectParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    assert result.metrics["avg_read_len"] == 123
    assert result.metrics["sex"] == "Unknown"


def test_issue_856_multisample_detection_does_not_publish_last_sample_sex(
    tmp_path: Path,
) -> None:
    a = distributed_alignment(tmp_path / "a.bam")
    b = distributed_alignment(tmp_path / "b.bam", x_depth=4, y_depth=0)
    result = CommandResult(command="ancestry relate")
    with collecting(result):
        assert sample_sex(a) == "Male"
        assert sample_sex(b) == "Female"
    assert (
        "observed_sex" not in result.metrics and "effective_sex" not in result.metrics
    )


def test_issue_856_header_only_policy_keeps_no_scan_unknown_unrecorded(
    tmp_path: Path,
) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    run_wgsextract("library", "facts", "set", "--input", bam, "--platform", "illumina")
    assert sample_sex(bam, allow_scan=False) == "Unknown"
    workspace = SampleWorkspace(tmp_path)
    assert workspace.detected("sex", bam) is None
    assert sample_sex(bam) == "Male"
    Path(bam + ".bai").unlink()
    assert sample_sex(bam, allow_scan=False) == "Male"


@pytest.mark.parametrize(
    ("spacing", "sex"),
    [
        ({"x_spacing": 4_000, "y_spacing": 0}, "Female"),
        ({"x_spacing": 8_000, "y_spacing": 16_000}, "Male"),
        ({"x_spacing": 8_000, "y_spacing": 0}, "Unknown"),  # X0-like
        # One read per 50 kb: too few to compare dosage
        ({"x_spacing": 50_000, "y_spacing": 0, "auto_spacing": 50_000}, "Unknown"),
        # Dense reads in half the genome: targeted, not low-pass WGS
        (
            {
                "x_spacing": 1_000,
                "y_spacing": 0,
                "auto_spacing": 1_000,
                "capture_like": True,
            },
            "Unknown",
        ),
        # Narrow targets every 10 kb fill every window but cover few bases
        (
            {
                "x_spacing": 10_000,
                "y_spacing": 0,
                "auto_spacing": 10_000,
                "stacked": 12,
            },
            "Unknown",
        ),
    ],
)
def test_low_pass_cram_sex_below_3x_regressed_by_891(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    spacing: dict[str, int | bool],
    sex: str,
) -> None:
    """Since #891 (sampled non-PAR depth), every CRAM below 3x was Unknown,
    so sex-dependent ploidy refused low-pass genomes."""
    cram = _cached_low_pass_cram(tmp_path_factory, tmp_path / "S", **spacing)
    effective, observed, _ = sample_sex_evidence(cram)
    assert effective == observed.sex == sex
    assert observed.confidence == ("low" if sex == "Unknown" else "medium")


@pytest.mark.parametrize(
    ("platform", "elapsed_after_header", "expected"),
    [
        ("win32", 4.0, "Male"),
        ("win32", 10.5, "Unknown"),
        ("linux", 4.0, "Unknown"),
        ("linux", 2.0, "Male"),
    ],
)
def test_2671_windows_quick_sex_uses_larger_default_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    elapsed_after_header: float,
    expected: str,
) -> None:
    """#2671: Windows spawns 21 samtools processes per BAM screen and needs >3s headroom."""
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"BAM")
    (tmp_path / "sample.bam.bai").write_bytes(b"BAI")
    now = 0.0
    calls = 0

    def fake_monotonic() -> float:
        return now

    def fake_run_captured(
        command: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        nonlocal calls, now
        calls += 1
        if calls == 1:
            now += elapsed_after_header
        if command[:2] == ["samtools", "view"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=(
                    "@HD\tVN:1.6\tSO:coordinate\n"
                    "@SQ\tSN:chr7\tLN:159345973\n"
                    "@SQ\tSN:chr19\tLN:58617616\n"
                    "@SQ\tSN:chrX\tLN:156040895\n"
                    "@SQ\tSN:chrY\tLN:57227415\n"
                    "@RG\tID:r\tSM:S\n"
                ),
                stderr="",
            )
        if command[:2] == ["samtools", "coverage"]:
            region = command[command.index("-r") + 1]
            contig, span = region.split(":")
            start, end = span.split("-")
            depth = "4" if contig in {"chr7", "chr19"} else "2"
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=f"{contig}\t{start}\t{end}\t400\t10000\t100\t{depth}\t40\t60\n",
                stderr="",
            )
        raise AssertionError(f"Unexpected samtools command: {command}")

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(quick_sex, "monotonic", fake_monotonic)
    monkeypatch.setattr(quick_sex, "get_tool_path", lambda name: name)
    monkeypatch.setattr(quick_sex, "run_captured", fake_run_captured)

    evidence = detect_sex(bam)
    assert evidence.value == expected


def test_low_pass_sampling_uses_selected_temporary_workspace(tmp_path):
    from wgsextract_cli.core.sex_inference import sampled_read_density
    from wgsextract_cli.core.temp_directory import run_temporary_directory

    def output(command):
        bed = Path(command[-2])
        assert bed.is_relative_to(tmp_path)
        assert bed.read_text(encoding="utf-8").startswith("chr7\t")
        return "chr7\t0\t50000\t7\t100\t90\t2\n"

    with run_temporary_directory(tmp_path):
        result = sampled_read_density(
            "reads.bam",
            {
                "7": ("chr7", 159345973),
                "X": ("chrX", 156040895),
                "Y": ("chrY", 57227415),
            },
            output=output,
        )
    assert "7" in result
