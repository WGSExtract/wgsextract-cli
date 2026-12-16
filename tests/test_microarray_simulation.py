"""`microarray` end to end on a tiny library: genotypes, no-calls, sex
chromosomes, --parallel, --region, VCF input and hg38 liftover.

The library has the `ref bootstrap` layout (genomes/<build>.fa and chip
templates), so the genome-wide target is built from the templates. Every marker
is an A in the reference.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import random
import shutil
import struct
import subprocess
import sys
import threading
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import bgzip_index, needs_htslib, sam_to_bam, write_fasta
from tests.microarray_helpers import install_all_sites, kit_text
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import WGSExtractError, run_command

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL

_BGZF_BLOCK_SIZE = 65_280
_BGZF_EOF = (
    b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
    b"\x1b\x00\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
)
_BGZF_HEADER_PREFIX = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"

_QUERY_FULL_FMT = "%ID\t%CHROM\t%POS\t[%TGT\t%DP\t%GQ]\t%REF\t%ALT\t%QUAL\t%FILTER\n"
_QUERY_SITES_FMT = "%CHROM\t%POS\t[%TGT\t%DP\t%GQ]\t%REF\t%ALT\t%FILTER\n"
_QUERY_ID_TGT_FMT = "%ID\t%CHROM\t%POS\t[%TGT]\n"
_QUERY_POS_TGT_FMT = "%CHROM\t%POS\t[%TGT]\t%REF\t%ALT\n"


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if "pysam" in sys.modules and sys.modules["pysam"] is None:
        return None
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


def _pysam_errors(pysam: Any) -> tuple[type[BaseException], ...]:
    errors: list[type[BaseException]] = [OSError, ValueError]
    samtools_err = getattr(pysam, "SamtoolsError", None)
    if isinstance(samtools_err, type) and issubclass(samtools_err, BaseException):
        errors.append(samtools_err)
    return tuple(errors)


def _bgzf_encode(data: bytes) -> bytes:
    """Encode raw bytes into RFC 1952 BGZF blocks plus empty EOF block."""
    out = bytearray()
    for offset in range(0, len(data), _BGZF_BLOCK_SIZE):
        chunk = data[offset : offset + _BGZF_BLOCK_SIZE]
        comp = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
        compressed = comp.compress(chunk) + comp.flush()
        bsize = 18 + len(compressed) + 8 - 1
        out.extend(_BGZF_HEADER_PREFIX)
        out.extend(struct.pack("<H", bsize))
        out.extend(compressed)
        out.extend(struct.pack("<II", zlib.crc32(chunk) & 0xFFFFFFFF, len(chunk)))
    out.extend(_BGZF_EOF)
    return bytes(out)


class _ContextCompletedProcess(_CompletedProcess):
    """Popen-compatible shim supporting ``with popen(...) as proc:``."""

    def __enter__(self) -> _ContextCompletedProcess:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.stdout is not None and hasattr(self.stdout, "close"):
            self.stdout.close()
        if self.stderr is not None and hasattr(self.stderr, "close"):
            self.stderr.close()


def _shared_basetemp_cache(
    tmp_path_factory: pytest.TempPathFactory, namespace: str
) -> Path:
    basetemp = tmp_path_factory.getbasetemp()
    root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    return root / f".wgse-{namespace}-cache"


def _resolve_pinned_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str | None) -> bool:
    if expected is None:
        return False
    try:
        located = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(located and Path(located).resolve() == expected)
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    try:
        return Path(cwd).resolve() == Path.cwd().resolve()
    except OSError:
        return False


def _verified_vcf_readable(target: str) -> bool:
    if not target or target == "-" or target.startswith("-"):
        return False
    path = Path(target)
    if not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    if head[:2] == b"\x1f\x8b":
        return True
    return head.startswith(b"##") or head.startswith(b"#C")


def _is_plain_text_file(target: str) -> bool:
    if not target or target == "-" or target.startswith("-"):
        return False
    path = Path(target)
    if not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(2)
    except OSError:
        return False
    return bool(head) and head != b"\x1f\x8b"


def _format_single_sample_query(vf: Any, fmt: str, *, allow_undef: bool) -> str | None:
    """Format single-sample VCF records identically to ``bcftools query``."""
    if len(vf.header.samples) != 1:
        return None
    if fmt in (_QUERY_FULL_FMT, _QUERY_SITES_FMT) and not allow_undef:
        if "DP" not in vf.header.formats or "GQ" not in vf.header.formats:
            return None
    lines: list[str] = []
    for rec in vf:
        sample = rec.samples[0]
        alleles = rec.alleles or ()
        gt = sample.get("GT")
        sep = "|" if sample.phased else "/"
        if gt is None or len(gt) == 0:
            tgt = "."
        else:
            parts: list[str] = []
            for idx in gt:
                if idx is None:
                    parts.append(".")
                elif 0 <= idx < len(alleles):
                    parts.append(alleles[idx])
                else:
                    return None
            tgt = sep.join(parts)
        if fmt == _QUERY_ID_TGT_FMT:
            lines.append(f"{rec.id or '.'}\t{rec.chrom}\t{rec.pos}\t{tgt}\n")
            continue
        alt_s = ",".join(rec.alts) if rec.alts else "."
        ref_s = rec.ref or "."
        if fmt == _QUERY_POS_TGT_FMT:
            lines.append(f"{rec.chrom}\t{rec.pos}\t{tgt}\t{ref_s}\t{alt_s}\n")
            continue
        dp_val = sample["DP"] if "DP" in sample else None
        gq_val = sample["GQ"] if "GQ" in sample else None
        if isinstance(dp_val, tuple) or isinstance(gq_val, tuple):
            return None
        dp_s = "." if dp_val is None else str(dp_val)
        gq_s = "." if gq_val is None else str(gq_val)
        flt_s = ";".join(rec.filter.keys()) if len(rec.filter) else "."
        if fmt == _QUERY_SITES_FMT:
            lines.append(
                f"{rec.chrom}\t{rec.pos}\t{tgt}\t{dp_s}\t{gq_s}\t"
                f"{ref_s}\t{alt_s}\t{flt_s}\n"
            )
        else:
            qual_s = (
                "." if rec.qual is None or rec.qual != rec.qual else f"{rec.qual:g}"
            )
            lines.append(
                f"{rec.id or '.'}\t{rec.chrom}\t{rec.pos}\t{tgt}\t{dp_s}\t"
                f"{gq_s}\t{ref_s}\t{alt_s}\t{qual_s}\t{flt_s}\n"
            )
    return "".join(lines)


def _run_simulation_pysam_op(
    cmd: Sequence[Any],
    *,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    samtools_expected: Path | None,
    bgzip_expected: Path | None,
    path_env: str | None,
) -> tuple[int, str | bytes, str] | None:
    """Execute strictly guarded read-only/index htslib commands via pysam."""
    pysam = _get_pysam()
    if pysam is None or len(cmd) < 2 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    str_args: list[str] = []
    for part in cmd[1:]:
        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
        if not isinstance(raw, str):
            return None
        str_args.append(raw)

    if _matches_tool(exe, samtools_expected, path_env):
        # `samtools view [-H | --no-PG -H | -H --no-PG | -H -T <ref>] <bam>`
        bam_header_target: str | None = None
        if len(str_args) == 3 and str_args[:2] == ["view", "-H"]:
            bam_header_target = str_args[2]
        elif (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1:3] in (["--no-PG", "-H"], ["-H", "--no-PG"])
        ):
            bam_header_target = str_args[3]
        elif (
            len(str_args) == 5
            and str_args[0] == "view"
            and str_args[1:3] == ["-H", "-T"]
        ):
            bam_header_target = str_args[4]
        if bam_header_target is not None:
            target = bam_header_target
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not is_bgzf(target)
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.AlignmentFile(target, "rb") as af:
                        return (0, str(af.header), "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `samtools idxstats <bam>`
        if len(str_args) == 2 and str_args[0] == "idxstats":
            target = str_args[1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not is_bgzf(target)
                or not (
                    Path(f"{target}.bai").is_file()
                    or Path(target).with_suffix(".bai").is_file()
                )
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.AlignmentFile(target, "rb") as af:
                        lines = [
                            f"{stat.contig}\t{af.get_reference_length(stat.contig)}\t"
                            f"{stat.mapped}\t{stat.unmapped}\n"
                            for stat in af.get_index_statistics()
                        ]
                        lines.append(f"*\t0\t0\t{af.nocoordinate}\n")
                        return (0, "".join(lines), "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `samtools faidx <fasta>`
        if len(str_args) == 2 and str_args[0] == "faidx":
            target = str_args[1]
            if not _is_plain_text_file(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.faidx(target)
                    return (0, "", "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `samtools faidx --region-file <file> <fasta>`
        if (
            len(str_args) == 4
            and str_args[0] == "faidx"
            and str_args[1] == "--region-file"
        ):
            reg_file, fasta = str_args[2], str_args[3]
            if (
                not _is_plain_text_file(reg_file)
                or not _is_plain_text_file(fasta)
                or not Path(f"{fasta}.fai").is_file()
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    regions = [
                        ln.strip()
                        for ln in Path(reg_file)
                        .read_text(encoding="utf-8")
                        .splitlines()
                        if ln.strip()
                    ]
                    out_parts: list[str] = []
                    with pysam.FastaFile(fasta) as ff:
                        for reg in regions:
                            seq = ff.fetch(region=reg)
                            out_parts.append(f">{reg}\n")
                            for i in range(0, len(seq), 60):
                                out_parts.append(seq[i : i + 60] + "\n")
                    return (0, "".join(out_parts), "")
                except _pysam_errors(pysam) + (KeyError,):
                    return None
                finally:
                    pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, bcftools_expected, path_env):
        # `bcftools view [-h | --no-version -h | -h --no-version] <vcf>`
        if (len(str_args) == 3 and str_args[:2] == ["view", "-h"]) or (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1:3] in (["--no-version", "-h"], ["-h", "--no-version"])
        ):
            target = str_args[-1]
            if not _verified_vcf_readable(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `bcftools query -l <vcf>`
        if len(str_args) == 3 and str_args[:2] == ["query", "-l"]:
            target = str_args[2]
            if not _verified_vcf_readable(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.VariantFile(target) as vf:
                        samples = list(vf.header.samples)
                    out = ("\n".join(samples) + "\n") if samples else ""
                    return (0, out, "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `bcftools query -i INFO/DP>255 -f %POS\n <vcf>`
        if (
            len(str_args) == 6
            and str_args[:4] == ["query", "-i", "INFO/DP>255", "-f"]
            and str_args[4] in (r"%POS\n", "%POS\n")
        ):
            target = str_args[5]
            if not _verified_vcf_readable(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    hits: list[str] = []
                    with pysam.VariantFile(target) as vf:
                        for rec in vf:
                            dp = rec.info.get("DP")
                            if isinstance(dp, tuple):
                                return None
                            if isinstance(dp, int) and dp > 255:
                                hits.append(f"{rec.pos}\n")
                    return (0, "".join(hits), "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `bcftools query [-u] -f <known_microarray_fmt> <vcf>`
        if (
            len(str_args) in (4, 5)
            and str_args[0] == "query"
            and (
                (len(str_args) == 4 and str_args[1] == "-f")
                or (len(str_args) == 5 and str_args[1:3] == ["-u", "-f"])
            )
        ):
            allow_undef = len(str_args) == 5
            fmt = str_args[-2]
            target = str_args[-1]
            if fmt not in (
                _QUERY_FULL_FMT,
                _QUERY_SITES_FMT,
                _QUERY_ID_TGT_FMT,
                _QUERY_POS_TGT_FMT,
            ) or not _verified_vcf_readable(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.VariantFile(target) as vf:
                        formatted = _format_single_sample_query(
                            vf, fmt, allow_undef=allow_undef
                        )
                    if formatted is None:
                        return None
                    return (0, formatted, "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `bcftools index -s <vcf>`
        if len(str_args) == 3 and str_args[:2] == ["index", "-s"]:
            target = str_args[2]
            tbi = Path(f"{target}.tbi")
            csi = Path(f"{target}.csi")
            if (
                not target
                or target == "-"
                or not Path(target).is_file()
                or not tbi.is_file()
                or csi.is_file()
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with (
                        pysam.VariantFile(target) as vf,
                        pysam.TabixFile(target) as tbx,
                    ):
                        lines: list[str] = []
                        for chrom in tbx.contigs:
                            count = sum(1 for _ in tbx.fetch(chrom))
                            if count <= 0:
                                continue
                            contig = vf.header.contigs.get(chrom)
                            length = (
                                str(contig.length)
                                if contig is not None and contig.length is not None
                                else "."
                            )
                            lines.append(f"{chrom}\t{length}\t{count}\n")
                        return (0, "".join(lines), "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `bcftools view --targets-file <tab.gz> -Oz -o <out.vcf.gz> <in.vcf.gz>`
        if (
            len(str_args) == 7
            and str_args[:2] == ["view", "--targets-file"]
            and str_args[3:5] == ["-Oz", "-o"]
        ):
            targets_file, out_vcf, in_vcf = str_args[2], str_args[5], str_args[6]
            if (
                out_vcf.endswith(".gz")
                and Path(targets_file).is_file()
                and is_bgzf(targets_file)
                and _verified_vcf_readable(in_vcf)
                and Path(f"{in_vcf}.tbi").is_file()
            ):
                try:
                    target_sites: set[tuple[str, int]] = set()
                    with gzip.open(targets_file, "rt", encoding="utf-8") as tfh:
                        for line in tfh:
                            if not line.strip() or line.startswith("#"):
                                continue
                            parts = line.rstrip("\r\n").split("\t")
                            if len(parts) < 2 or not parts[1].isdigit():
                                return None
                            target_sites.add((parts[0], int(parts[1])))
                except OSError:
                    return None
                with _PYSAM_LOCK:
                    prev = pysam.set_verbosity(0)
                    try:
                        with pysam.VariantFile(in_vcf) as vf:
                            recs = list(vf)
                            if any(
                                "END" in rec.info
                                or len(rec.ref or "") != 1
                                or any(
                                    (alt or "").startswith("<")
                                    for alt in (rec.alts or ())
                                )
                                for rec in recs
                            ):
                                return None
                            with pysam.VariantFile(
                                out_vcf, "wz", header=vf.header
                            ) as sink:
                                for rec in recs:
                                    if (rec.chrom, rec.pos) in target_sites:
                                        sink.write(rec)
                        return (0, "", "")
                    except _pysam_errors(pysam):
                        return None
                    finally:
                        pysam.set_verbosity(prev)

        # `bcftools annotate [--threads <N>] -a <tab.gz> -c CHROM,POS,ID -Oz -o <out> <in>`
        if str_args and str_args[0] == "annotate":
            ann_args = str_args[1:]
            if len(ann_args) >= 2 and ann_args[0] == "--threads":
                if (
                    not ann_args[1].isascii()
                    or not ann_args[1].isdigit()
                    or int(ann_args[1]) < 1
                ):
                    return None
                ann_args = ann_args[2:]
            if (
                len(ann_args) == 8
                and ann_args[0] == "-a"
                and ann_args[2:4] == ["-c", "CHROM,POS,ID"]
                and ann_args[4:6] == ["-Oz", "-o"]
            ):
                ann_tab, out_vcf, in_vcf = ann_args[1], ann_args[6], ann_args[7]
                if (
                    in_vcf != "-"
                    and out_vcf.endswith(".gz")
                    and Path(ann_tab).is_file()
                    and Path(f"{ann_tab}.tbi").is_file()
                    and is_bgzf(ann_tab)
                    and _verified_vcf_readable(in_vcf)
                ):
                    try:
                        id_map: dict[tuple[str, int], str] = {}
                        with gzip.open(ann_tab, "rt", encoding="utf-8") as afh:
                            for line in afh:
                                if not line.strip() or line.startswith("#"):
                                    continue
                                parts = line.rstrip("\r\n").split("\t")
                                if len(parts) < 3 or not parts[1].isdigit():
                                    return None
                                key = (parts[0], int(parts[1]))
                                if key in id_map:
                                    return None
                                id_map[key] = parts[2]
                    except OSError:
                        return None
                    with _PYSAM_LOCK:
                        prev = pysam.set_verbosity(0)
                        try:
                            with (
                                pysam.VariantFile(in_vcf) as vf,
                                pysam.VariantFile(
                                    out_vcf, "wz", header=vf.header
                                ) as sink,
                            ):
                                for rec in vf:
                                    mapped = id_map.get((rec.chrom, rec.pos))
                                    if mapped is not None:
                                        rec.id = mapped
                                    sink.write(rec)
                            return (0, "", "")
                        except _pysam_errors(pysam):
                            return None
                        finally:
                            pysam.set_verbosity(prev)

        # `bcftools concat [--threads <N>] [--verbosity 0] -Oz -o <out> <in1> ...`
        if str_args and str_args[0] == "concat":
            cat_args = str_args[1:]
            idx_c = 0
            while idx_c + 1 < len(cat_args) and cat_args[idx_c] in (
                "--threads",
                "--verbosity",
            ):
                val = cat_args[idx_c + 1]
                if not val.isascii() or not val.isdigit():
                    return None
                idx_c += 2
            rem_c = cat_args[idx_c:]
            if len(rem_c) >= 4 and rem_c[:2] == ["-Oz", "-o"]:
                out_vcf = rem_c[2]
                in_vcfs = rem_c[3:]
                if out_vcf.endswith(".gz") and all(
                    _verified_vcf_readable(p) for p in in_vcfs
                ):
                    with _PYSAM_LOCK:
                        prev = pysam.set_verbosity(0)
                        try:
                            with pysam.VariantFile(in_vcfs[0]) as first:
                                if len(first.header.samples) != 1:
                                    return None
                                expected_samples = list(first.header.samples)
                                expected_contigs = list(first.header.contigs)
                                with pysam.VariantFile(
                                    out_vcf, "wz", header=first.header
                                ) as sink:
                                    for rec in first:
                                        sink.write(rec)
                                    for path_i in in_vcfs[1:]:
                                        with pysam.VariantFile(path_i) as vf_i:
                                            if (
                                                list(vf_i.header.samples)
                                                != expected_samples
                                                or list(vf_i.header.contigs)
                                                != expected_contigs
                                            ):
                                                return None
                                            for rec in vf_i:
                                                sink.write(rec)
                            return (0, "", "")
                        except _pysam_errors(pysam):
                            return None
                        finally:
                            pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, tabix_expected, path_env):
        # `tabix <bgzf> <single_chrom>` (no comma)
        if (
            len(str_args) == 2
            and not str_args[0].startswith("-")
            and not str_args[1].startswith("-")
            and "," not in str_args[1]
        ):
            target, region = str_args
            if (
                Path(target).is_file()
                and Path(f"{target}.tbi").is_file()
                and is_bgzf(target)
            ):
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

        # `tabix -l <bgzf>`
        if len(str_args) == 2 and str_args[0] == "-l":
            target = str_args[1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not Path(f"{target}.tbi").is_file()
                or not is_bgzf(target)
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.TabixFile(target) as tb:
                        contigs = list(tb.contigs)
                    return (0, ("\n".join(contigs) + "\n") if contigs else "", "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `tabix [-f] -p vcf <bgzf>`
        if (len(str_args) == 4 and str_args[:3] == ["-f", "-p", "vcf"]) or (
            len(str_args) == 3 and str_args[:2] == ["-p", "vcf"]
        ):
            force = str_args[0] == "-f"
            target = str_args[-1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not is_bgzf(target)
                or (not force and Path(f"{target}.tbi").exists())
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.tabix_index(target, preset="vcf", force=force)
                    return (0, "", "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `tabix [-f] -s <c> -b <b> -e <e> <bgzf>` or `tabix [-f] -s1 -b2 -e2 <bgzf>`
        force = bool(str_args and str_args[0] == "-f")
        tail = str_args[1:] if force else str_args
        cols: tuple[int, int, int] | None = None
        if (
            len(tail) == 7
            and tail[0] == "-s"
            and tail[2] == "-b"
            and tail[4] == "-e"
            and all(
                tok.isascii() and tok.isdigit() and int(tok) >= 1
                for tok in (tail[1], tail[3], tail[5])
            )
        ):
            cols = (int(tail[1]) - 1, int(tail[3]) - 1, int(tail[5]) - 1)
        elif len(tail) == 4 and tail[:3] == ["-s1", "-b2", "-e2"]:
            cols = (0, 1, 1)
        if cols is not None:
            target = tail[-1]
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
                            seq_col=cols[0],
                            start_col=cols[1],
                            end_col=cols[2],
                            force=force,
                        )
                        return (0, "", "")
                    except _pysam_errors(pysam):
                        return None
                    finally:
                        pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, bgzip_expected, path_env):
        # `bgzip [-@ <ascii_pos_int>] (-c | -f) <plain>`
        idx = 0
        if len(str_args) >= 4 and str_args[0] == "-@":
            if (
                not str_args[1].isascii()
                or not str_args[1].isdigit()
                or int(str_args[1]) < 1
            ):
                return None
            idx = 2
        rem = str_args[idx:]
        if len(rem) == 2 and rem[0] in ("-c", "-f"):
            mode, target = rem
            if not _is_plain_text_file(target):
                return None
            if mode == "-f":
                with _PYSAM_LOCK:
                    prev = pysam.set_verbosity(0)
                    try:
                        pysam.tabix_compress(target, f"{target}.gz", force=True)
                        Path(target).unlink(missing_ok=True)
                        return (0, "", "")
                    except _pysam_errors(pysam):
                        return None
                    finally:
                        pysam.set_verbosity(prev)
            try:
                raw_bytes = Path(target).read_bytes()
            except OSError:
                return None
            return (0, _bgzf_encode(raw_bytes), "")
    return None


def _deliver_binary_stdout(target: Any, data: bytes) -> tuple[Any, bytes | None] | None:
    if target == subprocess.PIPE:
        return io.BytesIO(data), data
    if target == subprocess.DEVNULL:
        return None, None
    if hasattr(target, "write") and not isinstance(target, io.TextIOBase):
        target.write(data)
        if hasattr(target, "flush"):
            target.flush()
        return None, None
    return None


_TOOL_DIGEST_CACHE: dict[Path, bytes] = {}


def _tool_digest(path: Path) -> bytes:
    digest = _TOOL_DIGEST_CACHE.get(path)
    if digest is None:
        digest = hashlib.sha256(path.read_bytes()).digest()
        _TOOL_DIGEST_CACHE[path] = digest
    return digest


def _pipeline_cache_spec(
    stages: Sequence[Any],
    bcftools_expected: Path,
) -> tuple[str, Path] | None:
    """Return ``(cache_key, output_path)`` for a deterministic bcftools calling
    pipeline, or ``None`` if any stage is not strictly cacheable."""
    if len(stages) not in (2, 3):
        return None
    norm_stages: list[list[str]] = []
    for stage in stages:
        if isinstance(stage, (str, bytes, os.PathLike)) or not isinstance(
            stage, Sequence
        ):
            return None
        parts: list[str] = []
        for token in stage:
            raw = os.fspath(token) if isinstance(token, os.PathLike) else token
            if not isinstance(raw, str):
                return None
            parts.append(raw)
        if len(parts) < 2:
            return None
        if not _matches_tool(parts[0], bcftools_expected, os.environ.get("PATH")):
            return None
        norm_stages.append(parts)

    subcommands = tuple(s[1] for s in norm_stages)
    if subcommands not in (("mpileup", "call"), ("mpileup", "call", "annotate")):
        return None

    last = norm_stages[-1]
    out_idx: int | None = None
    for idx in range(len(last) - 1):
        if last[idx] == "-o":
            out_idx = idx + 1
            break
    if out_idx is None:
        return None
    out_path = Path(last[out_idx])
    if not out_path.name.endswith(".vcf.gz") or out_path.exists():
        return None

    hasher = hashlib.sha256()
    hasher.update(_tool_digest(bcftools_expected))
    for s_idx, parts in enumerate(norm_stages):
        hasher.update(b"\x01")
        for p_idx, tok in enumerate(parts[1:], start=1):
            if s_idx == len(norm_stages) - 1 and p_idx == out_idx:
                hasher.update(b"<OUT>\0")
                continue
            if not tok.startswith("-"):
                candidate = Path(tok)
                if candidate.is_file():
                    try:
                        hasher.update(b"<FILE:")
                        hasher.update(hashlib.sha256(candidate.read_bytes()).digest())
                        # Include sidecar indexes for FASTA/BAM/tabix inputs.
                        sidecars = [
                            Path(f"{candidate}.fai"),
                            Path(f"{candidate}.bai"),
                            candidate.with_suffix(".bai"),
                            Path(f"{candidate}.tbi"),
                        ]
                        seen_sidecars: set[Path] = set()
                        for sidecar in sidecars:
                            if sidecar in seen_sidecars or not sidecar.is_file():
                                continue
                            seen_sidecars.add(sidecar)
                            hasher.update(sidecar.suffix.encode("ascii"))
                            hasher.update(hashlib.sha256(sidecar.read_bytes()).digest())
                        hasher.update(b">\0")
                        continue
                    except OSError:
                        return None
            hasher.update(tok.encode("utf-8"))
            hasher.update(b"\0")
    return hasher.hexdigest()[:24], out_path


@pytest.fixture(autouse=True)
def _fast_microarray_simulation_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    install_cached_build_parser(monkeypatch)
    bcftools_expected = _resolve_pinned_tool("bcftools")
    tabix_expected = _resolve_pinned_tool("tabix")
    samtools_expected = _resolve_pinned_tool("samtools")
    bgzip_expected = _resolve_pinned_tool("bgzip")

    if bcftools_expected is not None:
        from wgsextract_cli.commands._microarray import vcf as microarray_vcf

        real_run_pipeline = microarray_vcf.run_pipeline
        pipe_cache_root = _shared_basetemp_cache(
            tmp_path_factory, "microarray-sim-bcftools-pipe"
        )

        def _cached_run_pipeline(
            stages: Sequence[Any], *args: Any, **kwargs: Any
        ) -> Any:
            cancel_event = kwargs.get("cancel_event")
            cacheable = (
                not args
                and kwargs.get("stdin") is None
                and kwargs.get("stdout") in (None, subprocess.DEVNULL)
                and kwargs.get("env") is None
                and kwargs.get("keep_stderr") is None
                and not kwargs.get("heartbeat")
                and (cancel_event is None or not cancel_event.is_set())
            )
            spec = (
                _pipeline_cache_spec(stages, bcftools_expected) if cacheable else None
            )
            if spec is None:
                return real_run_pipeline(stages, *args, **kwargs)
            key, out_path = spec
            entry = pipe_cache_root / key
            cached_vcf = entry / "out.vcf.gz"
            ready = entry / ".ready"
            if ready.is_file() and cached_vcf.is_file():
                out_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cached_vcf, out_path)
                return None
            pipe_cache_root.mkdir(parents=True, exist_ok=True)
            with build_lock(str(entry) + ".lock"):
                if ready.is_file() and cached_vcf.is_file():
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(cached_vcf, out_path)
                    return None
                real_run_pipeline(stages, *args, **kwargs)
                if out_path.is_file():
                    staging = (
                        pipe_cache_root
                        / f"{key}.staging.{os.getpid()}.{threading.get_ident()}"
                    )
                    if staging.exists():
                        shutil.rmtree(staging)
                    staging.mkdir(parents=True)
                    try:
                        shutil.copy2(out_path, staging / "out.vcf.gz")
                        tmp_ready = staging / ".ready.tmp"
                        tmp_ready.write_bytes(b"ok\n")
                        tmp_ready.replace(staging / ".ready")
                        if entry.exists():
                            shutil.rmtree(entry)
                        staging.rename(entry)
                    finally:
                        if staging.exists():
                            shutil.rmtree(staging)
            return None

        monkeypatch.setattr(microarray_vcf, "run_pipeline", _cached_run_pipeline)

    trusted: list[Any] = []
    if _get_pysam() is not None and (
        bcftools_expected or tabix_expected or samtools_expected or bgzip_expected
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
                factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and isinstance(command, Sequence)
                and not isinstance(command, (str, bytes))
                and len(command) >= 2
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                path_env: str | None = None
                env_ok = False
                if env is None:
                    path_env = os.environ.get("PATH")
                    env_ok = True
                elif isinstance(env, Mapping) and isinstance(env.get("PATH"), str):
                    path_env = env["PATH"]
                    env_ok = True
                if env_ok:
                    result = _run_simulation_pysam_op(
                        command,
                        bcftools_expected=bcftools_expected,
                        tabix_expected=tabix_expected,
                        samtools_expected=samtools_expected,
                        bgzip_expected=bgzip_expected,
                        path_env=path_env,
                    )
                    if result is not None:
                        rc, out_payload, err_text = result
                        is_text = bool(
                            kwargs.get("text")
                            or kwargs.get("universal_newlines")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        if isinstance(out_payload, bytes):
                            if not is_text:
                                delivered = _deliver_binary_stdout(
                                    kwargs.get("stdout"), out_payload
                                )
                                if delivered is not None:
                                    stdout_stream, stdout_data = delivered
                                    stderr_stream, stderr_data = _deliver_stream(
                                        kwargs.get("stderr"),
                                        err_text,
                                        text=False,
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
                        else:
                            stdout_stream, stdout_data = _deliver_stream(
                                kwargs.get("stdout"),
                                out_payload,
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


pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

LENGTH = 5000
CONTIGS = ("chr1", "chrX", "chrY", "chrM")
# rsID, contig, hg19 position.
MARKERS = [
    ("rsHet", "chr1", 1000),
    ("rsAlt", "chr1", 2000),
    ("rsRef", "chr1", 3000),
    ("rsLowMapq", "chr1", 4000),
    ("rsNoReads", "chr1", 4500),
    ("rsX", "chrX", 1000),
    ("rsY", "chrY", 1000),
    ("rsMT", "chrM", 1000),
]
# What a male's reads carry at each covered marker (two letters: alternate reads).
MALE = {
    "rsHet": "AC",
    "rsAlt": "CC",
    "rsRef": "AA",
    "rsLowMapq": "GG",
    "rsX": "GG",
    "rsY": "TT",
    "rsMT": "CC",
}
FEMALE = {"rsHet": "AC", "rsAlt": "CC", "rsRef": "AA", "rsX": "AG", "rsMT": "CC"}
CHROM_23ANDME = {"chr1": "1", "chrX": "X", "chrY": "Y", "chrM": "MT"}


def _genome(seed: int = 3) -> dict[str, str]:
    rng = random.Random(seed)
    seqs = {}
    for contig in CONTIGS:
        seq = [rng.choice("CGT") for _ in range(LENGTH)]
        for _, chrom, pos in MARKERS:
            if chrom == contig:
                seq[pos - 1] = "A"
        seqs[contig] = "".join(seq)
    return seqs


def _templates(root: Path) -> None:
    templates = root / "microarray" / "raw_file_templates"
    (templates / "head").mkdir(parents=True)
    (templates / "body").mkdir()
    (templates / "head" / "23andMe_V3.txt").write_bytes(b"# rsid\tchromosome\n")
    (templates / "body" / "23andMe_V3.txt").write_bytes(
        "".join(f"{r}\t{CHROM_23ANDME[c]}\t{p}\t\n" for r, c, p in MARKERS).encode(
            "utf-8"
        )
    )
    (templates / "head" / "FTDNA_V2.csv").write_bytes(b"RSID,CHROMOSOME\n")
    (templates / "body" / "FTDNA_V2.csv").write_bytes(
        "".join(f'"{r}","{CHROM_23ANDME[c]}","{p}",\n' for r, c, p in MARKERS).encode(
            "utf-8"
        )
    )


def _library(
    root: Path, *, genome: str = "hg19.fa", assembly: str | None = "GRCh37"
) -> tuple[str, dict[str, str]]:
    seqs = _genome()
    (root / "genomes").mkdir(parents=True)
    fasta = write_fasta(root / "genomes" / genome, seqs, assembly=assembly)
    _templates(root)
    if assembly == "GRCh37":
        # Stand in for bootstrap v1's GRCh37 all-sites target (#2609).
        from wgsextract_cli.core.microarray import targets as microarray_targets

        saved, microarray_targets._FORMATS = (
            microarray_targets._FORMATS,
            ["23andMe_V3", "FTDNA_V2"],
        )
        try:
            install_all_sites(root, "hg19")
        finally:
            microarray_targets._FORMATS = saved
    return str(fasta), seqs


def _bam(
    path: Path, seqs: dict[str, str], genotypes: dict[str, str], *, sex: str = "Male"
) -> str:
    """30 reads over each marker in genotypes; rsLowMapq's have MAPQ 5."""
    lines = [f"@SQ\tSN:{c}\tLN:{LENGTH}" for c in CONTIGS] + ["@RG\tID:s\tSM:s"]
    for rsid, chrom, pos in MARKERS:
        if rsid not in genotypes:
            continue
        mapq = 5 if rsid == "rsLowMapq" else 60
        for i in range(30):
            start = pos - 60 + i
            read = list(seqs[chrom][start - 1 : start + 99])
            read[pos - start] = genotypes[rsid][i % 2]
            lines.append(
                f"{rsid}{i}\t0\t{chrom}\t{start}\t{mapq}\t100M\t*\t0\t0\t"
                f"{''.join(read)}\t{'I' * 100}\tRG:Z:s"
            )
    bam = sam_to_bam(lines, path)
    run_wgsextract("sample", "set", "--input", bam, "--sex", sex)
    return bam


def _rows(path: Path, sep: str = "\t") -> dict[str, list[str]]:
    rows = {}
    for line in kit_text(path).splitlines():
        if line.startswith("#") or not line.strip():
            continue
        parts = [p.strip('"') for p in line.split(sep)]
        rows[parts[0]] = parts[1:]
    return rows


def _genotypes(path: Path, sep: str = "\t") -> dict[str, str]:
    return {rsid: parts[-1] for rsid, parts in _rows(path, sep).items()}


_BASE_LIBRARY_CACHE: dict[Path, tuple[Path, dict[str, str]]] = {}


def _ensure_base_library(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, dict[str, str]]:
    """Build the hg19 reference, templates, and genome-wide target once per run."""
    cache_root = _shared_basetemp_cache(tmp_path_factory, "microarray-sim-library")
    cached = _BASE_LIBRARY_CACHE.get(cache_root)
    if cached is not None and (cached[0].parent / ".ready").is_file():
        return cached

    key = hashlib.sha256(repr((LENGTH, CONTIGS, MARKERS)).encode("utf-8")).hexdigest()[
        :16
    ]
    entry = cache_root / key
    ref_root = entry / "reference"
    ready = entry / ".ready"
    seqs = _genome()
    if not (ready.is_file() and ref_root.is_dir()):
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (ready.is_file() and ref_root.is_dir()):
                staging = cache_root / f"{key}.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    _library(staging / "reference")
                    tmp_ready = staging / ".ready.tmp"
                    tmp_ready.write_bytes(b"ok\n")
                    tmp_ready.replace(staging / ".ready")
                    if entry.exists():
                        shutil.rmtree(entry)
                    staging.rename(entry)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging)
    result = (ref_root, seqs)
    _BASE_LIBRARY_CACHE[cache_root] = result
    return result


@pytest.fixture(scope="module")
def _base_library(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, dict[str, str]]:
    """Expose the cached base simulation library for module-scoped fixtures."""
    return _ensure_base_library(tmp_path_factory)


@pytest.fixture(scope="module")
def _base_male_bam(
    tmp_path_factory: pytest.TempPathFactory,
    _base_library: tuple[Path, dict[str, str]],
) -> Path:
    """Build the default Male BAM and its sample workspace once per run."""
    _, seqs = _base_library
    cache_root = _shared_basetemp_cache(tmp_path_factory, "microarray-sim-male-bam")
    key = hashlib.sha256(
        repr((LENGTH, CONTIGS, MARKERS, sorted(MALE.items()))).encode("utf-8")
    ).hexdigest()[:16]
    entry = cache_root / key
    ready = entry / ".ready"
    required = ("male.bam", "male.bam.bai", "wgsextract.sample.toml")

    def _is_ready() -> bool:
        return ready.is_file() and all((entry / name).is_file() for name in required)

    if not _is_ready():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not _is_ready():
                staging = cache_root / f"{key}.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    _bam(staging / "male.bam", seqs, MALE)
                    tmp_ready = staging / ".ready.tmp"
                    tmp_ready.write_bytes(b"ok\n")
                    tmp_ready.replace(staging / ".ready")
                    if entry.exists():
                        shutil.rmtree(entry)
                    staging.rename(entry)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging)
    return entry


@pytest.fixture(scope="module")
def _base_male_default_output(
    tmp_path_factory: pytest.TempPathFactory,
    _base_library: tuple[Path, dict[str, str]],
    _base_male_bam: Path,
) -> Path:
    """Serial baseline microarray output for the standard Male BAM, reused read-only."""
    from wgsextract_cli.core.microarray import targets as microarray_targets

    ref_root, _ = _base_library
    outdir = tmp_path_factory.mktemp("sim_male_default_out")
    saved_formats = microarray_targets._FORMATS
    microarray_targets._FORMATS = ["23andMe_V3", "FTDNA_V2"]
    try:
        _microarray(
            str(_base_male_bam / "male.bam"),
            str(ref_root / "genomes" / "hg19.fa"),
            outdir,
            "--no-parallel",
        )
    finally:
        microarray_targets._FORMATS = saved_formats
    return outdir


def _copy_male_bam(base_dir: Path, destination: Path) -> str:
    bam_path = destination / "male.bam"
    shutil.copy2(base_dir / "male.bam", bam_path)
    shutil.copy2(base_dir / "male.bam.bai", destination / "male.bam.bai")
    shutil.copy2(
        base_dir / "wgsextract.sample.toml",
        destination / "wgsextract.sample.toml",
    )
    return str(bam_path)


@pytest.fixture
def library(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[str, dict[str, str]]:
    ref_root, seqs = _ensure_base_library(tmp_path_factory)
    dest = tmp_path / "reference"
    shutil.copytree(ref_root, dest)
    return str(dest / "genomes" / "hg19.fa"), dict(seqs)


@pytest.fixture(autouse=True)
def _synthetic_templates_only(monkeypatch):
    from wgsextract_cli.core.microarray import targets as microarray_targets

    def unexpected_download(url, _destination):
        pytest.fail(f"Synthetic microarray simulation attempted a download: {url}")

    monkeypatch.setattr(microarray_targets, "_FORMATS", ["23andMe_V3", "FTDNA_V2"])
    from wgsextract_cli.core.ref_library import downloads

    monkeypatch.setattr(downloads, "download_file", unexpected_download)


@pytest.fixture
def quality_library(library):
    return library


def _microarray(bam: str, fasta: str, outdir: Path, *extra: str) -> None:
    run_wgsextract(
        "microarray",
        *("--input", bam, "--ref", fasta, "--outdir", str(outdir)),
        *("--formats", "23andme_v3,ftdna_v2", "--threads", "2"),
        *extra,
    )


def test_parallel_genotyping_reports_each_finished_chromosome(
    tmp_path, library, _base_male_bam
):
    fasta, _ = library
    bam = _copy_male_bam(_base_male_bam, tmp_path)
    events: list[api.ProgressEvent] = []
    params = api.MicroarrayParams(
        input=Path(bam), ref=Path(fasta), outdir=tmp_path / "out", threads=2,
        formats="23andme_v3,ftdna_v2",
    )  # fmt: skip
    api.microarray.generate(params, progress=events.append)
    contig = [event for event in events if event.stage == "contig"]
    assert sorted(event.message.split(" (")[0] for event in contig) == sorted(CONTIGS)
    assert [event.fraction for event in contig] == [0.25, 0.5, 0.75, 1.0]
    assert contig[-1].message.endswith("(4/4 contigs)")


def test_male_kit_genotypes_and_no_calls(tmp_path, library, _base_male_bam):
    fasta, _ = library
    bam = _copy_male_bam(_base_male_bam, tmp_path)

    _microarray(bam, fasta, tmp_path / "out")

    kit = _genotypes(tmp_path / "out" / "male_23andMe_V3.zip")
    assert {k: v for k, v in kit.items() if k != "rsY"} == {
        "rsHet": "AC",
        "rsAlt": "CC",
        "rsRef": "AA",
        "rsLowMapq": "--",  # MAPQ 5 reads are ignored
        "rsNoReads": "--",
        "rsX": "GG",  # too few X markers to infer a male kit
        "rsMT": "C",  # 23andMe writes haploid calls as one letter
    }
    assert _rows(tmp_path / "out" / "male_23andMe_V3.zip")["rsMT"] == [
        "MT",
        "1000",
        "C",
    ]
    ftdna = _genotypes(tmp_path / "out" / "male_FTDNA_V2.zip", ",")
    assert ftdna == {"RSID": "CHROMOSOME", **kit, "rsMT": "CC", "rsY": "TT"}
    # Positions and chromosome names follow the template, in its order.
    lines = kit_text(tmp_path / "out" / "male_FTDNA_V2.zip").splitlines()  # fmt: skip
    assert lines[0] == "RSID,CHROMOSOME"
    assert [line.split(",")[0].strip('"') for line in lines[1:]] == [
        r for r, _, _ in MARKERS
    ]
    # The run reads the bootstrap's all-sites target; it builds none (#2609).
    assert not (
        tmp_path / "reference" / "microarray" / "All_SNPs_hg19_ref.tab.gz"
    ).exists()


def test_male_y_markers_are_called(_base_male_default_output):
    assert _genotypes(_base_male_default_output / "male_23andMe_V3.zip")["rsY"] == "T"


def _target_tab(path: Path) -> str:
    path.write_text("".join(f"{c}\t{p}\t{r}\n" for r, c, p in MARKERS), encoding='utf-8')  # fmt: skip
    run_command([get_tool_path("bgzip"), "-f", str(path)])
    run_command([get_tool_path("tabix"), "-s1", "-b2", "-e2", f"{path}.gz"])
    return f"{path}.gz"


def test_reference_model_alias_genome_calls_male_x_haploid(tmp_path):
    # An unrecognised build would fall back to all-diploid and call these
    # mixed chrX reads heterozygous; a man's chrX is haploid.
    fasta, seqs = _library(tmp_path / "reference", genome="GRCh37.fa")
    bam = _bam(tmp_path / "male.bam", seqs, {**MALE, "rsX": "AG"})

    _microarray(bam, fasta, tmp_path / "out", "--min-gq", "0")

    assert _genotypes(tmp_path / "out" / "male_23andMe_V3.zip")["rsX"] in ("AA", "GG")


def test_1334_unknown_build_is_refused_not_called_all_diploid(tmp_path):
    fasta, seqs = _library(tmp_path / "reference", genome="custom.fa", assembly=None)
    bam = _bam(tmp_path / "male.bam", seqs, {**MALE, "rsX": "AG"})
    args = (bam, fasta, tmp_path / "o", "--ref-vcf-tab", _target_tab(tmp_path / "t"))
    with pytest.raises(WGSExtractError, match="build: unknown.*ploidy.txt"):
        _microarray(*args)  # #1334: called all-diploid, his chrX came out het
    (tmp_path / "reference" / "ploidy.txt").write_text("chrX 1 5000 M 1\n", encoding="utf-8")  # fmt: skip
    _microarray(*args)
    assert _genotypes(tmp_path / "o" / "male_CombinedKit.txt")["rsX"] in ("AA", "GG")


def test_hg38_without_a_liftover_chain_fails_before_calling(tmp_path):
    fasta, seqs = _library(tmp_path / "reference", genome="hg38.fa", assembly="GRCh38")
    bam = _bam(tmp_path / "male.bam", seqs, MALE)
    targets = _target_tab(tmp_path / "targets.tab")

    with pytest.raises(WGSExtractError, match="GRCh38_to_GRCh37.*ref bootstrap"):
        _microarray(bam, fasta, tmp_path / "out", "--ref-vcf-tab", targets)
    assert not list(tmp_path.glob("out/*.vcf.gz"))


def test_female_x_is_diploid_and_y_is_a_no_call(tmp_path, library):
    fasta, seqs = library
    bam = _bam(tmp_path / "female.bam", seqs, FEMALE, sex="Female")

    _microarray(bam, fasta, tmp_path / "out")

    kit = _genotypes(tmp_path / "out" / "female_23andMe_V3.zip")
    assert kit["rsX"] == "AG"
    assert kit["rsY"] == "--"


def test_library_ploidy_file_calls_male_y(tmp_path, library, _base_male_bam):
    fasta, _ = library
    (tmp_path / "reference" / "ploidy.txt").write_text("* * * F 2\n* * * M 2\n", encoding="utf-8")  # fmt: skip
    bam = _copy_male_bam(_base_male_bam, tmp_path)

    _microarray(bam, fasta, tmp_path / "out")

    assert _genotypes(tmp_path / "out" / "male_23andMe_V3.zip")["rsY"] == "T"


def test_parallel_calling_writes_the_same_kit_in_natural_order(
    tmp_path, library, _base_male_bam, _base_male_default_output
):
    fasta, _ = library
    bam = _copy_male_bam(_base_male_bam, tmp_path)

    _microarray(bam, fasta, tmp_path / "parallel", "--parallel")

    serial = (_base_male_default_output / "male_CombinedKit.txt").read_text(
        encoding="utf-8"
    )
    parallel = (tmp_path / "parallel" / "male_CombinedKit.txt").read_text(encoding="utf-8")  # fmt: skip
    assert parallel == serial
    chroms = [line.split("\t")[1] for line in serial.splitlines()[1:]]
    assert list(dict.fromkeys(chroms)) == ["1", "X", "Y", "MT"]
    assert not list((tmp_path / "parallel").glob("chrom_chunks_*"))


def test_region_in_the_other_naming_style_limits_the_kit(
    tmp_path, library, _base_male_bam
):
    fasta, _ = library
    bam = _copy_male_bam(_base_male_bam, tmp_path)

    _microarray(bam, fasta, tmp_path / "out", "--region", "X")

    kit = _genotypes(tmp_path / "out" / "male_CombinedKit.txt")
    assert kit == {"rsX": "GG"}


def test_no_reads_at_any_marker_warns_and_writes_no_calls(tmp_path, library, caplog):
    fasta, seqs = library
    bam = _bam(tmp_path / "empty.bam", seqs, {})

    _microarray(bam, fasta, tmp_path / "out")

    assert "No target genotypes were produced" in caplog.text
    kit = _genotypes(tmp_path / "out" / "empty_23andMe_V3.zip")
    assert set(kit.values()) == {"--"}


def test_reason_report_distinguishes_low_mapq_and_no_reads_without_changing_kits(
    tmp_path, quality_library, _base_male_bam, _base_male_default_output
):
    fasta, _ = quality_library
    bam = _copy_male_bam(_base_male_bam, tmp_path)
    _microarray(bam, fasta, tmp_path / "reasons", "--call-reasons")
    for suffix in ("23andMe_V3.zip", "FTDNA_V2.zip", "CombinedKit.txt"):
        assert kit_text(_base_male_default_output / f"male_{suffix}") == kit_text(
            tmp_path / "reasons" / f"male_{suffix}"
        )
    report = _rows(tmp_path / "reasons/male_CombinedKit_reasons.tsv")
    assert report["rsLowMapq"][-2:] == ["--", "low_mapq"]
    assert report["rsNoReads"][-2:] == ["--", "no_reads"]
    assert report["rsHet"][-2:] == ["AC", "called"]


def test_vcf_reason_only_preserves_unsupported_records_and_existing_calls(
    tmp_path, quality_library
):
    fasta, _ = quality_library
    records = [
        "1 1000 . A C 50 PASS . GT 0/1",
        "1 1000 . A AT 50 PASS . GT 1/1",
        "1 2000 . A AC 50 PASS . GT 1/1",
    ]
    vcf = _vcf(tmp_path / "unsupported.vcf", ("1",), records)
    _microarray(vcf, fasta, tmp_path / "legacy")
    _microarray(vcf, fasta, tmp_path / "reasons", "--call-reasons")
    for suffix in ("23andMe_V3.zip", "FTDNA_V2.zip", "CombinedKit.txt"):
        assert kit_text(tmp_path / "legacy" / f"unsupported_{suffix}") == kit_text(
            tmp_path / "reasons" / f"unsupported_{suffix}"
        )
    report = _rows(tmp_path / "reasons/unsupported_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", "unsupported_allele"]
    assert report["rsAlt"][-2:] == ["--", "unsupported_allele"]


@pytest.mark.parametrize(
    ("region", "expected"),
    [
        ("1:900-4600", ["chr1:900-4600"]),
        ("chr1:900-4600,chrX:900-1100", ["chr1:900-4600", "chrX:900-1100"]),
    ],
)
def test_reason_depth_uses_indexed_normalized_regions(
    tmp_path, quality_library, _base_male_bam, monkeypatch, region, expected
):
    from wgsextract_cli.core.microarray import command_output

    fasta, _ = quality_library
    bam = _copy_male_bam(_base_male_bam, tmp_path)
    original = command_output.run_command
    commands = []

    def tracked(command, *args, **kwargs):
        if command[:2] == ["samtools", "depth"]:
            commands.append(command)
        return original(command, *args, **kwargs)

    monkeypatch.setattr(command_output, "run_command", tracked)
    _microarray(bam, fasta, tmp_path / "out", "--region", region, "--call-reasons")
    assert [
        (command[command.index("-Q") + 1], command[command.index("-r") + 1])
        for command in commands
    ] == [(str(mapq), span) for mapq in (0, 10) for span in expected]
    assert all("-b" in command for command in commands)
    report = _rows(tmp_path / "out/male_CombinedKit_reasons.tsv")
    assert report["rsLowMapq"][-2:] == ["--", "low_mapq"]
    assert report["rsNoReads"][-2:] == ["--", "no_reads"]


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        (("--min-dp", "31"), "low_dp"),
        (("--min-gq", "9999"), "low_gq"),
    ],
)
def test_quality_thresholds_suppress_alignment_calls(
    tmp_path, quality_library, _base_male_bam, flags, reason, caplog
):
    fasta, _ = quality_library
    bam = _copy_male_bam(_base_male_bam, tmp_path)
    _microarray(bam, fasta, tmp_path / "out", *flags, "--call-reasons")
    report = _rows(tmp_path / "out/male_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", reason]
    assert _genotypes(tmp_path / "out/male_23andMe_V3.zip")["rsHet"] == "--"
    assert "target genotypes are no-calls" in caplog.text
    assert "configured quality/FILTER gates" in caplog.text
    assert "the input has no reads at the kit's positions" not in caplog.text


@pytest.mark.parametrize(
    ("minimum", "genotype", "reason"), [(30, "AC", "called"), (31, "--", "low_dp")]
)
def test_parallel_calling_retains_quality_fields(
    tmp_path, quality_library, _base_male_bam, minimum, genotype, reason
):
    fasta, _ = quality_library
    bam = _copy_male_bam(_base_male_bam, tmp_path)
    _microarray(
        bam,
        fasta,
        tmp_path / "out",
        "--parallel",
        "--threads",
        "1",
        "--min-dp",
        str(minimum),
        "--min-gq",
        "20",
        "--call-reasons",
    )
    report = _rows(tmp_path / "out/male_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == [genotype, reason]


def test_a_missing_target_file_is_reported_before_calling(
    tmp_path, library, _base_male_bam
):
    fasta, _ = library
    bam = _copy_male_bam(_base_male_bam, tmp_path)
    missing = str(tmp_path / "targets.tab.gz")

    with pytest.raises(WGSExtractError, match="--ref-vcf-tab not found"):
        _microarray(bam, fasta, tmp_path / "out", "--ref-vcf-tab", missing)
    assert not (tmp_path / "out").exists()


def _vcf(
    path: Path,
    contigs: tuple[str, ...],
    records: list[str],
    extra_headers: str = "",
    *,
    evidence: bool = True,
) -> str:
    if evidence:
        for name, description in (("DP", "Depth"), ("GQ", "Quality")):
            if f"ID={name}," not in extra_headers:
                extra_headers += f'##FORMAT=<ID={name},Number=1,Type=Integer,Description="{description}">\n'
        prepared = []
        for record in records:
            parts = record.replace(" ", "\t").split("\t")
            if len(parts) != 10:
                raise ValueError("Expected a single-sample VCF fixture record")
            formats, values = parts[8].split(":"), parts[9].split(":")
            values += ["."] * (len(formats) - len(values))
            for name, value in (("DP", "30"), ("GQ", "60")):
                if name not in formats:
                    formats.append(name)
                    values.append(value)
            parts[8], parts[9] = ":".join(formats), ":".join(values)
            prepared.append("\t".join(parts))
        records = prepared
    text = (
        "##fileformat=VCFv4.2\n"
        + "".join(f"##contig=<ID={c},length={LENGTH}>\n" for c in contigs)
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        + extra_headers
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "".join(r.replace(" ", "\t") + "\n" for r in records)
    )
    pysam = _get_pysam()
    if pysam is not None:
        out = f"{path}.gz"
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.BGZFile(out, "wb") as sink:
                    sink.write(text.encode("utf-8"))
                pysam.tabix_index(out, preset="vcf", force=True)
            finally:
                pysam.set_verbosity(prev)
        return out
    path.write_bytes(text.encode("utf-8"))
    return bgzip_index(path)


FEMALE_VCF = [
    "1 1000 . A C 50 PASS . GT 0/1",
    "1 2000 . A C 50 PASS . GT 1/1",
    "1 4000 . A G 50 PASS . GT ./.",
    "X 1000 . A G 50 PASS . GT 0/1",
]


def test_vcf_legacy_opt_in_fills_absent_targets_with_the_reference(tmp_path, library):
    fasta, _ = library
    vcf = _vcf(tmp_path / "female.vcf", ("1", "X", "Y", "MT"), FEMALE_VCF)

    _microarray(
        vcf, fasta, tmp_path / "out", "--assume-hom-ref", "--min-dp", "0",
        "--min-gq", "0",
    )  # fmt: skip

    kit = _genotypes(tmp_path / "out" / "female_23andMe_V3.zip")
    assert {k: v for k, v in kit.items() if k != "rsY"} == {
        "rsHet": "AC",
        "rsAlt": "CC",
        "rsRef": "AA",
        "rsLowMapq": "--",  # a no-call in the VCF stays one
        "rsNoReads": "AA",
        "rsX": "AG",
        "rsMT": "--",  # the VCF has no MT calls at all: unknown, not reference
    }


def test_vcf_with_no_variant_at_any_target_warns(
    tmp_path, library, monkeypatch, caplog
):
    from wgsextract_cli.commands._microarray import combined

    # A kit this small can be all reference; the warning is for a whole chip's.
    monkeypatch.setattr(combined, "MIN_TARGETS_TO_EXPECT_A_VARIANT", 1)
    fasta, _ = library
    vcf = _vcf(tmp_path / "elsewhere.vcf", ("1",), ["1 1500 . C G 50 PASS . GT 0/1"])

    _microarray(vcf, fasta, tmp_path / "out")

    # Issue #373: it said "written as the reference allele" over a kit of no-calls.
    assert "absent markers are written as no-calls" in caplog.text
    kit = _genotypes(tmp_path / "out" / "elsewhere_23andMe_V3.zip")
    assert set(kit.values()) == {"--"}


def test_vcf_input_without_chry_calls_writes_y_no_calls(tmp_path, library):
    fasta, _ = library
    vcf = _vcf(tmp_path / "female.vcf", ("1", "X", "Y", "MT"), FEMALE_VCF)

    _microarray(vcf, fasta, tmp_path / "out")

    assert _genotypes(tmp_path / "out" / "female_23andMe_V3.zip")["rsY"] == "--"


def test_vcf_absent_reference_assumption_can_be_disabled(tmp_path, quality_library):
    fasta, _ = quality_library
    vcf = _vcf(tmp_path / "female.vcf", ("1", "X", "Y", "MT"), FEMALE_VCF)
    _microarray(vcf, fasta, tmp_path / "out", "--no-assume-hom-ref", "--call-reasons")
    report = _rows(tmp_path / "out/female_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["AC", "called"]
    assert report["rsRef"][-2:] == ["--", "absent_from_vcf"]
    assert report["rsY"][-2:] == ["--", "absent_contig"]


def test_vcf_quality_gates_use_sample_fields_and_record_filter(
    tmp_path, quality_library
):
    fasta, _ = quality_library
    headers = (
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        '##FILTER=<ID=q10,Description="Filtered">\n'
    )
    records = [
        "1 1000 . A C 50 q10 . GT:DP:GQ 0/1:10:30",
        "1 2000 . A C 50 PASS . GT:DP:GQ 1/1:4:30",
        "1 3000 . A C 50 PASS . GT:DP:GQ 0/1:10:19",
        "1 4000 . A G 50 PASS . GT:DP:GQ 1/1:5:20",
        "1 4500 . A C 50 PASS . GT:DP:GQ 0/1/1:5:20",
    ]
    vcf = _vcf(tmp_path / "quality.vcf", ("1",), records, headers)
    _microarray(
        vcf,
        fasta,
        tmp_path / "out",
        "--min-dp",
        "5",
        "--min-gq",
        "20",
        "--exclude-filtered",
        "--call-reasons",
        "--no-assume-hom-ref",
    )
    report = _rows(tmp_path / "out/quality_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", "filtered"]
    assert report["rsAlt"][-2:] == ["--", "low_dp"]
    assert report["rsRef"][-2:] == ["--", "low_gq"]
    assert report["rsLowMapq"][-2:] == ["GG", "called"]
    assert report["rsNoReads"][-2:] == ["--", "unsupported_allele"]


def test_vcf_missing_quality_cannot_pass_an_enabled_threshold(
    tmp_path, quality_library
):
    fasta, _ = quality_library
    vcf = _vcf(
        tmp_path / "female.vcf", ("1", "X", "Y", "MT"), FEMALE_VCF, evidence=False
    )
    _microarray(vcf, fasta, tmp_path / "out", "--min-gq", "10", "--call-reasons")
    report = _rows(tmp_path / "out/female_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", "missing_dp"]
    assert report["rsRef"][-2:] == ["--", "absent_from_vcf"]


def test_absent_sites_and_weak_exports_are_no_calls_by_default(tmp_path, library):
    """Absent-site and weak-export regression: never invent reference calls."""
    fasta, _ = library
    headers = (
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        '##FILTER=<ID=LowQual,Description="Filtered">\n'
    )
    vcf = _vcf(
        tmp_path / "weak.vcf", ("1",), [
            "1 1000 . A C 1 LowQual . GT:DP:GQ 0/1:1:1",
            "1 2000 . A C 50 PASS . GT:DP:GQ 0/1:1:60",
            "1 3000 . A C 50 PASS . GT:DP:GQ 0/1:30:1",
            "1 4000 . A C 50 PASS . GT:DP:GQ 0/0:30:60",
        ], headers,
    )  # fmt: skip
    result = api.microarray.generate(
        api.MicroarrayParams(
            input=Path(vcf), ref=Path(fasta), outdir=tmp_path / "out",
            formats="23andme_v3,ftdna_v2", threads=1, call_reasons=True,
        )
    )  # fmt: skip
    report = _rows(tmp_path / "out/weak_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", "filtered"]
    assert report["rsAlt"][-2:] == ["--", "low_dp"]
    assert report["rsRef"][-2:] == ["--", "low_gq"]
    assert report["rsLowMapq"][-2:] == ["AA", "called"]
    assert report["rsNoReads"][-2:] == ["--", "absent_from_vcf"]
    counts = result.metrics
    assert counts["call_reason_filtered"] == counts["call_reason_low_dp"] == 1
    assert counts["call_reason_low_gq"] == counts["call_reason_absent_from_vcf"] == 1
    exported = _genotypes(tmp_path / "out/weak_23andMe_V3.zip")
    assert exported["rsLowMapq"] == "AA"
    assert all(
        exported[rsid] == "--" for rsid in ("rsHet", "rsAlt", "rsRef", "rsNoReads")
    )


@pytest.mark.parametrize(
    ("sample", "record_filter", "expected", "reason"),
    [
        ("0/0:30:60:30", "PASS", "AA", "called"),
        ("0/0:30:60:1", "PASS", "--", "low_dp"),
        ("0/0:30:1:30", "PASS", "--", "low_gq"),
        ("0/0:30:60:30", "LowQual", "--", "filtered"),
        ("0/0:30:.:30", "PASS", "--", "missing_gq"),
    ],
)
@pytest.mark.parametrize("minimum_only", [False, True])
def test_weak_reference_block_interiors_do_not_export_as_reference(
    tmp_path, library, sample, record_filter, expected, reason, minimum_only
):
    fasta, _ = library
    headers = (
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##ALT=<ID=NON_REF,Description="Any other allele">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        '##FILTER=<ID=LowQual,Description="Filtered">\n'
    )
    fields = "GT:DP:GQ:MIN_DP"
    if minimum_only:
        headers = headers.replace(
            '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n', ""
        )
        values = sample.split(":")
        sample = ":".join([values[0], *values[2:]])
        fields = "GT:GQ:MIN_DP"
    vcf = _vcf(
        tmp_path / "block.g.vcf", ("1",),
        [f"1 900 . A <NON_REF> . {record_filter} END=3500 {fields} {sample}"],
        headers, evidence=False,
    )  # fmt: skip
    _microarray(vcf, fasta, tmp_path / "out", "--call-reasons")
    report = _rows(tmp_path / "out/block.g_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == [expected, reason]
    assert report["rsRef"][-2:] == [expected, reason]
    assert report["rsNoReads"][-2:] == ["--", "absent_from_vcf"]


@pytest.mark.parametrize(
    ("minimum", "values", "expected", "reason"),
    [
        ("", "GT:DP:GQ 0/0:30:60", "--", "missing_dp"),
        ("", "GT:DP:GQ:MIN_DP 0/0:30:60:.", "--", "missing_dp"),
        (";MIN_DP=2", "GT:DP:GQ 0/0:30:60", "--", "low_dp"),
        (";MIN_DP=30", "GT:DP:GQ 0/0:30:60", "AA", "called"),
    ],
)
@pytest.mark.parametrize(("start", "end"), [(900, 3500), (1000, 1000)])
def test_issue_1044_block_dp_does_not_certify_interior_chip_markers(
    tmp_path, library, minimum, values, expected, reason, start, end
):
    fasta, _ = library
    headers = (
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##INFO=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum block depth">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Start-site depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
    )
    vcf = _vcf(
        tmp_path / "unknown.g.vcf",
        ("1",),
        [f"1 {start} . A <NON_REF> . PASS END={end}{minimum} {values}"],
        headers,
        evidence=False,
    )
    _microarray(vcf, fasta, tmp_path / "out", "--call-reasons")
    report = _rows(tmp_path / "out/unknown.g_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == [expected, reason]
    assert report["rsRef"][-2:] == (
        [expected, reason] if end >= 3000 else ["--", "absent_from_vcf"]
    )


@pytest.mark.parametrize(("field", "reason"), [("DP", "low_dp"), ("GQ", "low_gq")])
def test_partial_quality_header_fixture_retains_weak_evidence(
    tmp_path, library, field, reason
):
    fasta, _ = library
    vcf = _vcf(
        tmp_path / "partial.vcf", ("1",),
        [f"1 1000 . A C 50 PASS . GT:{field} 0/1:1"],
        f'##FORMAT=<ID={field},Number=1,Type=Integer,Description="Evidence">\n',
    )  # fmt: skip
    _microarray(vcf, fasta, tmp_path / "out", "--call-reasons")
    report = _rows(tmp_path / "out/partial_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", reason]


def test_strand_mask_uses_site_alleles_not_just_the_called_genotype(
    tmp_path, quality_library
):
    fasta, seqs = quality_library
    seqs["chr1"] = seqs["chr1"][:2999] + "C" + seqs["chr1"][3000:]
    write_fasta(Path(fasta), seqs)
    records = [
        "1 1000 . A T 50 PASS . GT 1/1",
        "1 2000 . A C 50 PASS . GT 1/1",
        "1 3000 . C G 50 PASS . GT 0/1",
        "1 4000 . A T,G 50 PASS . GT 1/1",
    ]
    vcf = _vcf(tmp_path / "strand.vcf", ("1",), records)
    _microarray(vcf, fasta, tmp_path / "legacy")
    _microarray(
        vcf,
        fasta,
        tmp_path / "masked",
        "--strand-ambiguous",
        "no-call",
        "--call-reasons",
    )
    before = _genotypes(tmp_path / "legacy/strand_CombinedKit.txt")
    assert before["rsHet"] == "TT"
    report = _rows(tmp_path / "masked/strand_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", "strand_ambiguous"]
    assert report["rsRef"][-2:] == ["--", "strand_ambiguous"]
    assert report["rsAlt"][-2:] == ["CC", "called"]
    assert report["rsLowMapq"][-2:] == ["TT", "called"]
    assert report["rsNoReads"][-2:] == ["--", "absent_from_vcf"]


def test_alignment_strand_mask_does_not_infer_a_mitochondrial_probe_strand(
    tmp_path, quality_library
):
    fasta, seqs = quality_library
    calls = {**MALE, "rsHet": "AT", "rsX": "TT"}
    bam = _bam(tmp_path / "male.bam", seqs, calls)
    _microarray(
        bam,
        fasta,
        tmp_path / "out",
        "--strand-ambiguous",
        "no-call",
        "--call-reasons",
    )
    report = _rows(tmp_path / "out/male_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", "strand_ambiguous"]
    assert report["rsX"][-2:] == ["--", "strand_ambiguous"]
    assert report["rsMT"][-2:] == ["CC", "called"]


@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_vcf_record_cannot_restore_a_strand_mask(
    tmp_path, quality_library, reverse
):
    fasta, _ = quality_library
    records = [
        "1 1000 . A T 50 PASS . GT 1/1",
        "1 1000 . A C 50 PASS . GT 1/1",
    ]
    vcf = _vcf(
        tmp_path / "duplicate.vcf",
        ("1",),
        list(reversed(records)) if reverse else records,
    )
    _microarray(
        vcf,
        fasta,
        tmp_path / "out",
        "--strand-ambiguous",
        "no-call",
        "--call-reasons",
    )
    report = _rows(tmp_path / "out/duplicate_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", "strand_ambiguous"]
    assert _genotypes(tmp_path / "out/duplicate_FTDNA_V2.zip", ",")["rsHet"] == "--"


@pytest.mark.parametrize("kind", ["bam", "vcf"])
def test_retired_identity_is_reported_and_cannot_reappear_in_vendor_output(
    tmp_path, quality_library, _base_male_bam, monkeypatch, kind
):
    from wgsextract_cli.commands import microarray
    from wgsextract_cli.core.microarray import identity as microarray_identity

    fasta, _ = quality_library
    for template in (
        Path(fasta).parents[1] / "microarray/raw_file_templates/body"
    ).iterdir():
        template.write_text(template.read_text(encoding="utf-8").replace("rsHet", "rs20"), encoding="utf-8")  # fmt: skip
    # The release build would ship a target naming the renamed marker.
    install_all_sites(Path(fasta).parents[1], "hg19")
    monkeypatch.setattr(
        microarray_identity,
        "load_rsid_map",
        lambda: {"rs20": microarray_identity.RsidIdentity(None, "withdrawn")},
    )
    monkeypatch.setattr(microarray, "load_rsid_map", microarray_identity.load_rsid_map)
    source = (
        _copy_male_bam(_base_male_bam, tmp_path)
        if kind == "bam"
        else _vcf(tmp_path / "male.vcf", ("1",), ["1 1000 . A C 50 PASS . GT 0/1"])
    )
    _microarray(source, fasta, tmp_path / "out", "--resolve-rsids", "--call-reasons")
    report = _rows(tmp_path / "out/male_CombinedKit_reasons.tsv")
    assert report["rs20"][-2:] == ["--", "retired_rsid"]
    assert _genotypes(tmp_path / "out/male_23andMe_V3.zip")["rs20"] == "--"
    assert _genotypes(tmp_path / "out/male_FTDNA_V2.zip", ",")["rs20"] == "--"


def test_vcf_input_region_in_the_vcfs_naming_style(tmp_path, library):
    fasta, _ = library
    vcf = _vcf(tmp_path / "female.vcf", ("1", "X", "Y", "MT"), FEMALE_VCF)

    _microarray(vcf, fasta, tmp_path / "out", "--region", "1")

    kit = _genotypes(tmp_path / "out" / "female_CombinedKit.txt")
    assert kit == {
        "rsHet": "AC",
        "rsAlt": "CC",
        "rsRef": "--",
        "rsLowMapq": "--",
        "rsNoReads": "--",
    }


def test_hg38_input_is_lifted_to_the_hg19_templates(tmp_path, monkeypatch):
    # hg38 = hg19 + 100 on every contig: GRCh38_to_GRCh37 maps [100, 5000) to [0, 4900).
    root = tmp_path / "reference"
    seqs = _genome()
    shifted = {c: "N" * 100 + s[:-100] for c, s in seqs.items()}
    (root / "genomes").mkdir(parents=True)
    fasta = str(write_fasta(root / "genomes" / "hg38.fa", shifted, assembly="GRCh38"))
    _templates(root)
    with gzip.open(root / "GRCh38_to_GRCh37.chain.gz", "wt", encoding="utf-8") as chain:
        for i, c in enumerate(CONTIGS, 1):
            chain.write(
                f"chain 1 {c} {LENGTH} + 100 {LENGTH} {c} {LENGTH} + 0 "
                f"{LENGTH - 100} {i}\n{LENGTH - 100}\n\n"
            )
    targets = tmp_path / "targets_hg38.tab"
    targets.write_text(
        "#CHROM\tPOS\tID\n" + "".join(f"{c}\t{p + 100}\t{r}\n" for r, c, p in MARKERS), encoding="utf-8"
    )  # fmt: skip
    run_command([get_tool_path("bgzip"), "-f", str(targets)])
    targets_gz = f"{targets}.gz"
    run_command([get_tool_path("tabix"), "-s", "1", "-b", "2", "-e", "2", targets_gz])
    hg38_markers = [(r, c, p + 100) for r, c, p in MARKERS]
    lines = [f"@SQ\tSN:{c}\tLN:{LENGTH}" for c in CONTIGS] + ["@RG\tID:s\tSM:s"]
    for rsid, chrom, pos in hg38_markers:
        if rsid in ("rsHet", "rsAlt"):
            for i in range(30):
                start = pos - 60 + i
                read = list(shifted[chrom][start - 1 : start + 99])
                read[pos - start] = MALE[rsid][i % 2]
                lines.append(
                    f"{rsid}{i}\t{16 * (i % 2)}\t{chrom}\t{start}\t60\t100M\t*\t0\t0\t"
                    f"{''.join(read)}\t{'I' * 100}\tRG:Z:s"
                )
    bam = sam_to_bam(lines, tmp_path / "sample.bam")
    run_wgsextract("sample", "set", "--input", bam, "--sex", "Male")
    library = tmp_path / "configured-library"
    monkeypatch.setitem(settings, "reference_library", str(library))

    _microarray(bam, fasta, tmp_path / "out", "--ref-vcf-tab", targets_gz)

    # The liftover cache goes in the configured library, not beside --ref.
    caches = list(tmp_path.rglob("hg19-coordinates/*.bin"))
    assert [c.is_relative_to(library) for c in caches] == [True]

    out = tmp_path / "out"
    assert _rows(out / "sample_CombinedKit.txt")["rsHet"] == ["1", "1100", "AC"]
    assert _rows(out / "sample_CombinedKit_hg19.txt")["rsHet"] == ["1", "1000", "AC"]
    kit = _rows(out / "sample_23andMe_V3.zip")
    assert kit["rsHet"] == ["1", "1000", "AC"]
    assert kit["rsAlt"] == ["1", "2000", "CC"]
    assert kit["rsRef"] == ["1", "3000", "--"]


def _deep_bam(path: Path, seqs: dict[str, str]) -> str:
    """Over 255 low-quality reads on both strands, two in five carrying C, at
    each rsHet/rsX/rsMT."""
    rng = random.Random(11)
    lines = [f"@SQ\tSN:{c}\tLN:{LENGTH}" for c in CONTIGS] + ["@RG\tID:s\tSM:s"]
    for rsid, chrom, pos in MARKERS:
        if rsid not in ("rsHet", "rsX", "rsMT"):
            continue
        for i in range(1200):
            start = pos - 99 + i % 100
            read = list(seqs[chrom][start - 1 : start + 99])
            read[pos - start] = "C" if rng.random() < 0.4 else "A"
            quals = "".join(chr(33 + rng.randint(13, 30)) for _ in read)
            lines.append(
                f"{rsid}{i}\t{16 * (i % 2)}\t{chrom}\t{start}\t60\t100M\t*\t0\t0\t"
                f"{''.join(read)}\t{quals}\tRG:Z:s"
            )
    bam = sam_to_bam(lines, path)
    run_wgsextract("sample", "set", "--input", bam, "--sex", "Male")
    return bam


def _records(directory: Path) -> list[str]:
    """Body of the annotated call set the kits were made from."""
    matches: list[list[str]] = []
    for path in directory.glob("*.vcf.gz"):
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            body = [line.rstrip("\r\n") for line in stream if not line.startswith("#")]
        if body and body[0].split("\t")[2].startswith("rs"):
            matches.append(body)
    (records,) = matches
    return records


def test_parallel_default_calls_deep_sites_as_one_stream_does(tmp_path, library):
    fasta, seqs = library
    bam = _deep_bam(tmp_path / "deep.bam", seqs)

    _microarray(bam, fasta, tmp_path / "serial", "--no-parallel", "--min-gq", "1")
    _microarray(bam, fasta, tmp_path / "parallel", "--min-gq", "1")

    serial = _records(tmp_path / "serial")
    assert [line.split("\t")[2] for line in serial] == ["rsHet", "rsX", "rsMT"]
    assert _records(tmp_path / "parallel") == serial
    for name in ("CombinedKit.txt", "23andMe_V3.zip", "FTDNA_V2.zip"):
        assert kit_text(tmp_path / "parallel" / f"deep_{name}") == kit_text(
            tmp_path / "serial" / f"deep_{name}"
        )


def test_library_default_runs_from_an_unguarded_spawn_script(
    tmp_path, library, _base_male_bam, _base_male_default_output
):
    """Parallel by default must not need the caller's `__main__` guard, as a
    process pool would under the spawn start method (Windows, macOS)."""
    fasta, _ = library
    bam = _copy_male_bam(_base_male_bam, tmp_path)
    script = tmp_path / "script.py"
    script.write_text(
        "import logging, multiprocessing\n"
        "from wgsextract_cli import api\n"
        "from wgsextract_cli.core.microarray import targets as microarray_targets\n"
        "logging.getLogger().setLevel(logging.INFO)\n"
        "multiprocessing.set_start_method('spawn', force=True)\n"
        "microarray_targets._FORMATS = ['23andMe_V3', 'FTDNA_V2']\n"
        "api.microarray.generate(api.MicroarrayParams(\n"
        f"    input={bam!r}, ref={fasta!r}, outdir={str(tmp_path / 'api')!r},\n"
        "    formats='23andme_v3,ftdna_v2', threads=2))\n", encoding="utf-8"
    )  # fmt: skip
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, encoding="utf-8", timeout=300
    )  # fmt: skip
    assert done.returncode == 0, done.stderr[-2000:]
    assert "chromosomes in parallel" in done.stderr
    for name in ("CombinedKit.txt", "23andMe_V3.zip", "FTDNA_V2.zip"):
        assert kit_text(tmp_path / "api" / f"male_{name}") == kit_text(
            _base_male_default_output / f"male_{name}"
        )
