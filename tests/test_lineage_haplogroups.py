"""Native Yleaf and Haplogrep integration using real bcftools/samtools."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import logging
import math
import os
import random
import shutil
import struct
import subprocess
import sys
import textwrap
import threading
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.haplogrep_helpers import mini_tree as mini_tree
from tests.htslib_helpers import (
    needs_htslib,
    needs_tools,
    sam_to_bam,
)
from tests.htslib_helpers import write_fasta as _build_fasta
from tests.network_helpers import blocked_network as blocked_network
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import (
    reuse_tool_versions as reuse_tool_versions,
)
from tests.yleaf_helpers import native_tables as native_tables
from wgsextract_cli.api import CommandFailed
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.builds import resolve_build
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.ref_library.mitochondrial import (
    CHM13_CHRM,
    CHM13_CHRM_MD5,
    RCRS_MD5,
    pinned_sequences,
)
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.ydna.yleaf_native.trees import MANIFEST

# Haplogrep's trees are downloaded; serve a tiny one instead.
pytestmark = [needs_htslib, pytest.mark.usefixtures("mini_tree", "reuse_tool_versions")]

_HAPLOGREP = '"SampleID"\t"Range"\t"Haplogroup"\t"Rank"\t"Quality"\n'
_REAL_PYTHON = Path(sys.executable).resolve()
_IN_PROCESS_HAPLOGREP: dict[Path, tuple[str, int]] = {}
_FASTA_CACHE: dict[tuple[tuple[str, str], ...], tuple[bytes, bytes]] = {}
_SESSION_CACHE_DIR: Path | None = None
_BCFTOOLS_VIEW_VERSIONS: dict[tuple[Path, int, int], str | None] = {}

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL
_SUPPORTED_SPAWN_KWARGS = frozenset(
    {
        "stdin",
        "stdout",
        "stderr",
        "cwd",
        "env",
        "text",
        "encoding",
        "errors",
        "shell",
        "executable",
    }
)

_FMT_CHROM_POS_REF = frozenset({r"%CHROM\t%POS\t%REF\n", "%CHROM\t%POS\t%REF\n"})
_FMT_ALT = frozenset({r"%ALT\n", "%ALT\n"})
_FMT_POS_END_GT_DOT = frozenset(
    {r"%POS\t%END\t%REF\t%ALT[\t%GT]\t.\n", "%POS\t%END\t%REF\t%ALT[\t%GT]\t.\n"}
)
_FMT_POS_END_GT_AF = frozenset(
    {
        r"%POS\t%END\t%REF\t%ALT[\t%GT][\t%AF]\n",
        "%POS\t%END\t%REF\t%ALT[\t%GT][\t%AF]\n",
    }
)
_FMT_QUICK_SEX = frozenset(
    {
        r"%POS\t%END\t%REF\t%ALT\t%FILTER[\t%GT\t%FT]\n",
        "%POS\t%END\t%REF\t%ALT\t%FILTER[\t%GT\t%FT]\n",
    }
)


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
    if os.name == "nt":
        return None
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        resolved = Path(configured).resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return None
    return resolved


def _path_entries_all_absolute(path_env: str) -> bool:
    entries = path_env.split(os.pathsep)
    if not entries:
        return False
    return all(bool(entry) and Path(entry).is_absolute() for entry in entries)


def _matches_tool(
    exe: Any, expected: Path | None, path_env: str, *, same_cwd: bool
) -> bool:
    if os.name == "nt" or expected is None or not isinstance(exe, str) or not exe:
        return False
    try:
        has_sep = os.sep in exe or "/" in exe
        if has_sep:
            path = Path(exe)
            if not same_cwd and not path.is_absolute():
                return False
        else:
            if not same_cwd and not _path_entries_all_absolute(path_env):
                return False
            candidate = shutil.which(exe, path=path_env)
            if not candidate:
                return False
            path = Path(candidate)
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            return False
        return resolved == expected
    except OSError:
        return False


def _resolve_effective_cwd(cwd: Any) -> tuple[Path, bool] | None:
    try:
        current = Path.cwd().resolve()
    except OSError:
        return None
    if cwd is None:
        return current, True
    if not isinstance(cwd, (str, os.PathLike)):
        return None
    raw = os.fspath(cwd)
    if not isinstance(raw, str) or not raw:
        return None
    candidate = Path(raw)
    try:
        if not candidate.is_dir():
            return None
        resolved = candidate.resolve()
    except OSError:
        return None
    return resolved, (resolved == current)


def _is_bgzf_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            fixed = stream.read(12)
            if len(fixed) < 12 or fixed[:4] != b"\x1f\x8b\x08\x04":
                return False
            xlen = struct.unpack("<H", fixed[10:12])[0]
            extra = stream.read(xlen)
            if len(extra) < xlen:
                return False
    except OSError:
        return False
    pos = 0
    while pos + 4 <= len(extra):
        si1 = extra[pos]
        si2 = extra[pos + 1]
        slen = struct.unpack("<H", extra[pos + 2 : pos + 4])[0]
        pos += 4
        if pos + slen > len(extra):
            return False
        if si1 == ord("B") and si2 == ord("C") and slen == 2:
            return True
        pos += slen
    return False


def _valid_variant_magic(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            head = stream.read(4)
    except OSError:
        return False
    suffix = path.suffix.lower()
    if head[:2] == b"\x1f\x8b" or suffix in (".gz", ".bgz"):
        return _is_bgzf_file(path)
    if suffix == ".bcf":
        return head == b"BCF\x02"
    return True


def _coerce_cmd_strings(command: Sequence[Any]) -> list[str] | None:
    parts: list[str] = []
    for item in command:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, os.PathLike):
            raw = os.fspath(item)
            if not isinstance(raw, str):
                return None
            parts.append(raw)
        else:
            return None
    return parts


def _resolve_input_path(raw: str, effective_cwd: Path) -> Path | None:
    if not raw or raw.startswith("-"):
        return None
    candidate = Path(raw)
    resolved = candidate if candidate.is_absolute() else (effective_cwd / candidate)
    try:
        if not resolved.is_file():
            return None
    except OSError:
        return None
    return resolved


def _is_positive_ascii_int(value: str) -> bool:
    return value.isascii() and value.isdigit() and int(value) > 0


def _format_gt(sample: Any) -> str | None:
    if "GT" not in sample:
        return "."
    indices = sample.allele_indices
    if not indices:
        return "."
    if len(indices) > 2:
        return None
    sep = "|" if sample.phased else "/"
    return sep.join("." if allele is None else str(allele) for allele in indices)


def _format_scalar_or_tuple(value: Any) -> str | None:
    if value is None:
        return "."
    if isinstance(value, tuple):
        parts: list[str] = []
        for item in value:
            if item is None:
                parts.append(".")
            elif isinstance(item, float):
                if not math.isfinite(item):
                    return None
                parts.append(f"{item:g}")
            else:
                parts.append(str(item))
        return ",".join(parts)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return f"{value:g}"
    return str(value)


def _bcftools_view_version(bcftools: Path | None) -> str | None:
    """The ``##bcftools_viewVersion`` value this exact binary writes."""
    if bcftools is None:
        return None
    try:
        stat = bcftools.stat()
    except OSError:
        return None
    key = (bcftools, stat.st_size, stat.st_mtime_ns)
    if key not in _BCFTOOLS_VIEW_VERSIONS:
        lines = subprocess.run(
            [str(bcftools), "--version"], capture_output=True, text=True
        ).stdout.splitlines()
        version = None
        if (
            len(lines) >= 2
            and lines[0].startswith("bcftools ")
            and lines[1].startswith("Using htslib ")
        ):
            version = (
                f"{lines[0].removeprefix('bcftools ')}"
                f"+htslib-{lines[1].removeprefix('Using htslib ')}"
            )
        _BCFTOOLS_VIEW_VERSIONS[key] = version
    return _BCFTOOLS_VIEW_VERSIONS[key]


def _format_filter(rec: Any) -> str:
    keys = list(rec.filter.keys())
    return ";".join(keys) if keys else "."


def _run_readonly_bcftools(
    pysam_mod: Any, args: list[str], effective_cwd: Path, bcftools: Path | None
) -> tuple[int, str, str] | None:
    samtools_error = getattr(pysam_mod, "SamtoolsError", OSError)
    exc_types = (OSError, ValueError, KeyError, samtools_error)

    # bcftools view -h <file>: the header plus bcftools' own provenance lines.
    if len(args) == 3 and args[0] == "view" and args[1] == "-h":
        target = _resolve_input_path(args[2].partition("##idx##")[0], effective_cwd)
        version = _bcftools_view_version(bcftools)
        if target is None or version is None or not _valid_variant_magic(target):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(str(target)) as vf:
                    meta, chrom_line = str(vf.header).rsplit("\n#CHROM", 1)
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)
        # htslib drops a generic header line identical to one already there.
        version_line = f"##bcftools_viewVersion={version}"
        if version_line not in meta.split("\n"):
            meta += f"\n{version_line}"
        command = " ".join(args)
        return (
            0,
            f"{meta}\n##bcftools_viewCommand={command}; Date={time.ctime()}\n"
            f"#CHROM{chrom_line}",
            "",
        )

    # bcftools view -h --no-version <file> OR bcftools view --no-version -h <file>
    if (
        len(args) == 4
        and args[0] == "view"
        and (
            (args[1] == "-h" and args[2] == "--no-version")
            or (args[1] == "--no-version" and args[2] == "-h")
        )
    ):
        target = _resolve_input_path(args[3], effective_cwd)
        if target is None or not _valid_variant_magic(target):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(str(target)) as vf:
                    return (0, str(vf.header), "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # bcftools query -l <file>
    if len(args) == 3 and args[0] == "query" and args[1] == "-l":
        target = _resolve_input_path(args[2], effective_cwd)
        if target is None or not _valid_variant_magic(target):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(str(target)) as vf:
                    samples = list(vf.header.samples)
                out = "\n".join(samples) + "\n" if samples else ""
                return (0, out, "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # All `bcftools index` calls (including `-s` and `--nrecords`) are delegated
    # to the real binary so stale-index stderr warnings are preserved.

    # bcftools view -H <file>
    if len(args) == 3 and args[0] == "view" and args[1] == "-H":
        target = _resolve_input_path(args[2], effective_cwd)
        if target is None or not _valid_variant_magic(target):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(str(target)) as vf:
                    return (0, "".join(str(rec) for rec in vf), "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # bcftools view -r <single_region> -i 'CHROM="Y" || CHROM="chrY"' -H <file>
    if (
        len(args) == 7
        and args[0] == "view"
        and args[1] == "-r"
        and args[3] == "-i"
        and args[4] == 'CHROM="Y" || CHROM="chrY"'
        and args[5] == "-H"
    ):
        region = args[2]
        if not region or region.startswith("-") or "," in region:
            return None
        target = _resolve_input_path(args[6], effective_cwd)
        if target is None or not _valid_variant_magic(target):
            return None
        if not (Path(f"{target}.tbi").is_file() or Path(f"{target}.csi").is_file()):
            return None
        contig = region.split(":", 1)[0]
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(str(target)) as vf:
                    if contig not in vf.header.contigs:
                        return None
                    out = "".join(
                        str(rec)
                        for rec in vf.fetch(region=region)
                        if rec.chrom in ("Y", "chrY")
                    )
                return (0, out, "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # bcftools query -f <exact_fmt> <file>
    if len(args) == 4 and args[0] == "query" and args[1] == "-f":
        fmt = args[2]
        target = _resolve_input_path(args[3], effective_cwd)
        if target is None or not _valid_variant_magic(target):
            return None
        if fmt in _FMT_CHROM_POS_REF:
            with _PYSAM_LOCK:
                prev = pysam_mod.set_verbosity(0)
                try:
                    with pysam_mod.VariantFile(str(target)) as vf:
                        out = "".join(
                            f"{rec.chrom}\t{rec.pos}\t{rec.ref}\n" for rec in vf
                        )
                    return (0, out, "")
                except exc_types:
                    return None
                finally:
                    pysam_mod.set_verbosity(prev)
        if fmt in _FMT_ALT:
            with _PYSAM_LOCK:
                prev = pysam_mod.set_verbosity(0)
                try:
                    with pysam_mod.VariantFile(str(target)) as vf:
                        out = "".join(
                            f"{','.join(rec.alts) if rec.alts else '.'}\n" for rec in vf
                        )
                    return (0, out, "")
                except exc_types:
                    return None
                finally:
                    pysam_mod.set_verbosity(prev)
        if fmt in _FMT_POS_END_GT_DOT or fmt in _FMT_POS_END_GT_AF:
            want_af = fmt in _FMT_POS_END_GT_AF
            with _PYSAM_LOCK:
                prev = pysam_mod.set_verbosity(0)
                try:
                    with pysam_mod.VariantFile(str(target)) as vf:
                        if "GT" not in vf.header.formats:
                            return None
                        if want_af and "AF" not in vf.header.formats:
                            return None
                        rows: list[str] = []
                        for rec in vf:
                            alt = ",".join(rec.alts) if rec.alts else "."
                            gts: list[str] = []
                            afs: list[str] = []
                            for sample in rec.samples.values():
                                gt = _format_gt(sample)
                                if gt is None:
                                    return None
                                gts.append(gt)
                                if want_af:
                                    af = _format_scalar_or_tuple(
                                        sample.get("AF") if "AF" in sample else None
                                    )
                                    if af is None:
                                        return None
                                    afs.append(af)
                            tail = (
                                "".join(f"\t{af}" for af in afs) if want_af else "\t."
                            )
                            rows.append(
                                f"{rec.pos}\t{rec.stop}\t{rec.ref}\t{alt}"
                                + "".join(f"\t{gt}" for gt in gts)
                                + tail
                                + "\n"
                            )
                    return (0, "".join(rows), "")
                except exc_types:
                    return None
                finally:
                    pysam_mod.set_verbosity(prev)

    # bcftools query --allow-undef-tags -r <contig>:<start>-<end>
    #                -f '%POS\t%END\t%REF\t%ALT\t%FILTER[\t%GT\t%FT]\n' <file[##idx##idx]>
    if (
        len(args) == 7
        and args[0] == "query"
        and args[1] == "--allow-undef-tags"
        and args[2] == "-r"
        and args[4] == "-f"
        and args[5] in _FMT_QUICK_SEX
    ):
        region = args[3]
        if "," in region or ":" not in region:
            return None
        contig, _, span = region.partition(":")
        start_s, sep, end_s = span.partition("-")
        if (
            not contig
            or not sep
            or not _is_positive_ascii_int(start_s)
            or not _is_positive_ascii_int(end_s)
        ):
            return None
        start, end = int(start_s), int(end_s)
        if start > end:
            return None
        raw_target = args[6]
        if "##idx##" in raw_target:
            vcf_raw, _, idx_raw = raw_target.partition("##idx##")
            vcf_path = _resolve_input_path(vcf_raw, effective_cwd)
            idx_path = _resolve_input_path(idx_raw, effective_cwd)
            if (
                vcf_path is None
                or idx_path is None
                or idx_path.suffix.lower() not in (".tbi", ".csi")
            ):
                return None
        else:
            vcf_path = _resolve_input_path(raw_target, effective_cwd)
            idx_path = None
            if vcf_path is None or not (
                Path(f"{vcf_path}.tbi").is_file() or Path(f"{vcf_path}.csi").is_file()
            ):
                return None
        if not _is_bgzf_file(vcf_path):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                open_kwargs: dict[str, Any] = {}
                if idx_path is not None:
                    open_kwargs["index_filename"] = str(idx_path)
                with pysam_mod.VariantFile(str(vcf_path), **open_kwargs) as vf:
                    if contig not in vf.header.contigs:
                        return None
                    rows = []
                    for rec in vf.fetch(contig, start - 1, end):
                        alt = ",".join(rec.alts) if rec.alts else "."
                        flt = _format_filter(rec)
                        sample_cells: list[str] = []
                        for sample in rec.samples.values():
                            gt = _format_gt(sample)
                            if gt is None:
                                return None
                            ft = _format_scalar_or_tuple(
                                sample.get("FT") if "FT" in sample else None
                            )
                            if ft is None:
                                return None
                            sample_cells.append(f"\t{gt}\t{ft}")
                        rows.append(
                            f"{rec.pos}\t{rec.stop}\t{rec.ref}\t{alt}\t{flt}"
                            + "".join(sample_cells)
                            + "\n"
                        )
                return (0, "".join(rows), "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    return None


def _run_readonly_samtools(
    pysam_mod: Any, args: list[str], effective_cwd: Path
) -> tuple[int, str, str] | None:
    samtools_error = getattr(pysam_mod, "SamtoolsError", OSError)
    exc_types = (OSError, ValueError, KeyError, samtools_error)

    # Plain `samtools view -H` (without `--no-PG`) is ALWAYS delegated.

    # samtools faidx <ref.fa> <contig>
    if len(args) == 3 and args[0] == "faidx":
        ref_path = _resolve_input_path(args[1], effective_cwd)
        contig = args[2]
        if (
            ref_path is None
            or not contig
            or contig.startswith("-")
            or any(ch in contig for ch in (":", "-", " ", "\t", "\n"))
        ):
            return None
        fai_path = Path(f"{ref_path}.fai")
        if not fai_path.is_file():
            return None
        line_blen: int | None = None
        try:
            for line in fai_path.read_text(encoding="utf-8").splitlines():
                parts = line.split("\t")
                if len(parts) >= 5 and parts[0] == contig:
                    line_blen = int(parts[3])
                    break
        except (OSError, ValueError):
            return None
        if line_blen is None or line_blen <= 0:
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.FastaFile(str(ref_path)) as fasta:
                    if contig not in fasta.references:
                        return None
                    seq = fasta.fetch(contig)
                body = "".join(
                    seq[i : i + line_blen] + "\n" for i in range(0, len(seq), line_blen)
                )
                return (0, f">{contig}\n{body}", "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # samtools idxstats <file.bam>
    if len(args) == 2 and args[0] == "idxstats":
        target = _resolve_input_path(args[1], effective_cwd)
        if (
            target is None
            or target.suffix.lower() != ".bam"
            or not _is_bgzf_file(target)
            or not Path(f"{target}.bai").is_file()
        ):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.AlignmentFile(str(target), "rb") as af:
                    lines = [
                        f"{st.contig}\t{af.get_reference_length(st.contig)}"
                        f"\t{st.mapped}\t{st.unmapped}\n"
                        for st in af.get_index_statistics()
                    ]
                    lines.append(f"*\t0\t0\t{af.nocoordinate}\n")
                return (0, "".join(lines), "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    return None


def write_fasta(path: Path, sequences: dict[str, str]) -> Path:
    key = tuple(sequences.items())
    cached = _FASTA_CACHE.get(key)
    if cached is None:
        can_build_direct = bool(sequences) and all(
            bool(name)
            and bool(seq)
            and name.isascii()
            and seq.isascii()
            and "\n" not in name
            and "\r" not in name
            and "\n" not in seq
            and "\r" not in seq
            for name, seq in sequences.items()
        )
        if can_build_direct:
            fasta_chunks: list[bytes] = []
            fai_lines: list[bytes] = []
            offset = 0
            for name, seq in sequences.items():
                header = f">{name}\n".encode("ascii")
                body = f"{seq}\n".encode("ascii")
                seq_offset = offset + len(header)
                fasta_chunks.append(header)
                fasta_chunks.append(body)
                fai_lines.append(
                    f"{name}\t{len(seq)}\t{seq_offset}\t{len(seq)}\t{len(seq) + 1}\n".encode(
                        "ascii"
                    )
                )
                offset += len(header) + len(body)
            cached = (b"".join(fasta_chunks), b"".join(fai_lines))
            _FASTA_CACHE[key] = cached
        else:
            built = _build_fasta(path, sequences)
            cached = (built.read_bytes(), Path(f"{built}.fai").read_bytes())
            _FASTA_CACHE[key] = cached
            return built
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(cached[0])
    Path(f"{path}.fai").write_bytes(cached[1])
    return path


def _run_in_process_haplogrep(
    script: Path,
    argv: list[str],
    cwd: str | os.PathLike[str] | None,
    spec: tuple[str, int],
) -> tuple[int, str, str]:
    result_text, code = spec
    if not argv:
        return 0, "Haplogrep 3 3.2.2\n", ""
    if "--in" not in argv:
        return 1, "", "ValueError: '--in' is not in list\n"
    given = argv[argv.index("--in") + 1]
    with gzip.open(given, "rt", encoding="utf-8") as stream:
        lines = [line.rstrip("\n") for line in stream]
    contigs = [f"{line}\n" for line in lines if line.startswith("##contig")]
    records = [
        parts[:2] + parts[3:5] + parts[9:10]
        for line in lines
        if line[:1] != "#"
        for parts in [line.split("\t")]
    ]
    cfg_dir = Path(cwd) if cwd is not None else Path.cwd()
    entry = {
        "argv": argv,
        "env": os.environ.get("YLEAF_DATA_DIR"),
        "records": records,
        "contigs": contigs,
        "cfg": (cfg_dir / "haplogrep3.yaml").read_text(encoding="utf-8"),
    }
    with (script.parent / "calls.jsonl").open("a", encoding="utf-8") as sink:
        sink.write(json.dumps(entry) + "\n")
    Path(argv[argv.index("--out") + 1]).write_bytes(result_text.encode("utf-8"))
    return code, "", ""


@pytest.fixture(autouse=True)
def _intercept_fake_haplogrep(monkeypatch: pytest.MonkeyPatch) -> None:
    real_spawn = process_registry.ProcessRegistry.spawn
    pysam_mod = _get_pysam() if os.name != "nt" else None
    bcftools_expected = (
        _resolve_pinned_tool("bcftools") if pysam_mod is not None else None
    )
    samtools_expected = (
        _resolve_pinned_tool("samtools") if pysam_mod is not None else None
    )

    def spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str] | str,
        *,
        new_group: bool = True,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            factory is None
            and not kwargs.get("shell")
            and kwargs.get("executable") is None
            and set(kwargs).issubset(_SUPPORTED_SPAWN_KWARGS)
            and not isinstance(command, str)
            and isinstance(command, Sequence)
            and len(command) >= 2
            and (
                kwargs.get("encoding") is None
                or (
                    isinstance(kwargs.get("encoding"), str)
                    and kwargs["encoding"].lower().replace("_", "-")
                    in ("utf-8", "utf8")
                )
            )
            and (
                kwargs.get("errors") is None
                or (
                    isinstance(kwargs.get("errors"), str)
                    and kwargs["errors"] in ("strict", "replace", "ignore")
                )
            )
        ):
            # 1. Existing in-process fake Haplogrep Python script interception.
            if isinstance(command[0], str) and isinstance(command[1], str):
                try:
                    exe = Path(command[0]).resolve()
                    script = Path(command[1]).resolve()
                except OSError:
                    exe = None
                    script = None
                if exe == _REAL_PYTHON and script is not None:
                    spec = _IN_PROCESS_HAPLOGREP.get(script)
                    if spec is not None:
                        rc, out_text, err_text = _run_in_process_haplogrep(
                            script,
                            [str(part) for part in command[2:]],
                            kwargs.get("cwd"),
                            spec,
                        )
                        text_mode = bool(
                            kwargs.get("text")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        stdout_stream, stdout_data = _deliver_stream(
                            kwargs.get("stdout"),
                            out_text,
                            text=text_mode,
                            fallback_stream=sys.stdout,
                        )
                        stderr_stream, stderr_data = _deliver_stream(
                            kwargs.get("stderr"),
                            err_text,
                            text=text_mode,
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

            # 2. Read-only libhts queries via pysam (POSIX only; full real fallback).
            if (
                os.name != "nt"
                and pysam_mod is not None
                and len(command) >= 3
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stdout") == subprocess.PIPE
                and kwargs.get("stderr")
                in (subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT)
            ):
                env = kwargs.get("env")
                if env is None:
                    path_env = os.environ.get("PATH")
                elif isinstance(env, Mapping):
                    path_env = env.get("PATH")
                else:
                    path_env = None
                cwd_info = _resolve_effective_cwd(kwargs.get("cwd"))
                if isinstance(path_env, str) and cwd_info is not None:
                    result: tuple[int, str, str] | None = None
                    cmd_list = _coerce_cmd_strings(command)
                    if cmd_list is not None and _matches_tool(
                        command[0],
                        bcftools_expected,
                        path_env,
                        same_cwd=cwd_info[1],
                    ):
                        result = _run_readonly_bcftools(
                            pysam_mod, cmd_list[1:], cwd_info[0], bcftools_expected
                        )
                    elif cmd_list is not None and _matches_tool(
                        command[0],
                        samtools_expected,
                        path_env,
                        same_cwd=cwd_info[1],
                    ):
                        result = _run_readonly_samtools(
                            pysam_mod, cmd_list[1:], cwd_info[0]
                        )
                    if result is not None and cmd_list is not None:
                        code, out_text, err_text = result
                        text_mode = bool(
                            kwargs.get("text")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        stdout_target = kwargs.get("stdout")
                        stderr_target = kwargs.get("stderr")
                        if stderr_target == subprocess.STDOUT:
                            out_text += err_text
                            err_text = ""
                            stderr_target = None
                        out_stream, out_data = _deliver_stream(
                            stdout_target,
                            out_text,
                            text=text_mode,
                            fallback_stream=None,
                        )
                        err_stream, err_data = _deliver_stream(
                            stderr_target,
                            err_text,
                            text=text_mode,
                            fallback_stream=None,
                        )
                        return _ContextCompletedProcess(
                            cmd_list,
                            code,
                            stdout=out_stream,
                            stderr=err_stream,
                            stdout_data=out_data,
                            stderr_data=err_data,
                        )
        return real_spawn(
            self,
            key,
            command,
            new_group=new_group,
            factory=factory,
            **kwargs,
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", spawn)


@pytest.fixture(autouse=True)
def _fast_lineage_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    _intercept_fake_haplogrep: None,
    reuse_tool_versions: None,
) -> None:
    del _intercept_fake_haplogrep, reuse_tool_versions
    global _SESSION_CACHE_DIR
    from tests._vcf_cli_helpers import install_cached_build_parser
    from tests.vep_pgs_helpers import shared_basetemp_cache

    _SESSION_CACHE_DIR = shared_basetemp_cache(tmp_path_factory, "lineage-haplogroups")
    install_cached_build_parser(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(process_registry.ProcessRegistry.spawn,),
    )


def _copy_cached_bundle(
    cache_key: str,
    names: tuple[str, ...],
    dest: Path,
    builder: Any,
) -> None:
    """Build or reuse an immutable fixture bundle in shared_basetemp_cache."""
    cache_dir = _SESSION_CACHE_DIR
    if cache_dir is None:
        builder(dest)
        return
    digest = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:24]
    entry = cache_dir / digest
    ready = cache_dir / f"{digest}.ready"
    if not (ready.is_file() and entry.is_dir()):
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (ready.is_file() and entry.is_dir()):
                staging = (
                    cache_dir
                    / f"{digest}.staging.{os.getpid()}.{threading.get_ident()}"
                )
                tmp_ready = (
                    cache_dir
                    / f".{digest}.ready.{os.getpid()}.{threading.get_ident()}.tmp"
                )
                ready.unlink(missing_ok=True)
                shutil.rmtree(staging, ignore_errors=True)
                shutil.rmtree(entry, ignore_errors=True)
                staging.mkdir(parents=True)
                try:
                    builder(staging)
                    missing = [name for name in names if not (staging / name).is_file()]
                    if missing:
                        raise FileNotFoundError(
                            f"Cached fixture builder missing: {', '.join(missing)}"
                        )
                    staging.rename(entry)
                    tmp_ready.write_bytes(b"ready\n")
                    tmp_ready.replace(ready)
                except BaseException:
                    shutil.rmtree(staging, ignore_errors=True)
                    tmp_ready.unlink(missing_ok=True)
                    raise
    for name in names:
        shutil.copy2(entry / name, dest / name)


def _fake_tool(path: Path, body: str) -> str:
    """A Python stand-in that logs its argv, env and input records to calls.jsonl."""
    script = textwrap.dedent(
        """\
            import gzip, json, os, sys
            from pathlib import Path
            argv = sys.argv[1:]
            here = Path(__file__).parent

            def records(vcf):
                opener = gzip.open if vcf.endswith(".gz") else open
                with opener(vcf, "rt", encoding="utf-8") as f:
                    lines = [l.rstrip("\\n").split("\\t") for l in f]
                return [l[:2] + l[3:5] + l[9:10] for l in lines if l[0][:1] != "#"]

            def log(**extra):
                entry = {"argv": argv, "env": os.environ.get("YLEAF_DATA_DIR"), **extra}
                with open(here / "calls.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\\n")

            """
    ) + textwrap.dedent(body)
    path.write_bytes(script.encode("utf-8"))
    return str(path)


def _haplogrep(
    tmp_path: Path,
    result: str = _HAPLOGREP + '"kit"\t"1-16569"\t"H1c"\t"1"\t"0.93"\n',
    code: int = 0,
    *,
    in_process: bool = True,
) -> str:
    target = tmp_path / "haplogrep.py"
    path = _fake_tool(
        target,
        f"""\
        if not argv:
            sys.exit(print("Haplogrep 3 3.2.2"))
        given = argv[argv.index("--in") + 1]
        with gzip.open(given, "rt") as f:
            contigs = [l for l in f if l.startswith("##contig")]
        log(records=records(given), contigs=contigs, cfg=Path("haplogrep3.yaml").read_text())
        Path(argv[argv.index("--out") + 1]).write_text({result!r})
        sys.exit({code})
        """,
    )
    resolved = target.resolve()
    if in_process:
        _IN_PROCESS_HAPLOGREP[resolved] = (result, code)
    else:
        _IN_PROCESS_HAPLOGREP.pop(resolved, None)
    return path


def _calls(tmp_path: Path) -> list[dict]:
    lines = (tmp_path / "calls.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _haplogrep_call(tmp_path: Path) -> dict:
    """What one ``lineage mt`` run gave Haplogrep: the same input for the default
    tree and the YFull tree every run also calls (#2768)."""
    call, yfull = _calls(tmp_path)
    assert [_called_tree(c) for c in (call, yfull)] == [
        "phylotree-fu-rcrs",
        "yfull-mtree-rcrs",
    ]
    assert yfull["records"] == call["records"]
    return call


def _called_tree(call: dict) -> str:
    argv = call["argv"]
    return argv[argv.index("--tree") + 1].partition("@")[0]


def _vcf(path: Path, contigs: dict[str, int], body: str, meta: str = "") -> str:
    from tests.vcf_pipeline_helpers import fast_bgzip_index_text

    text = (
        "##fileformat=VCFv4.2\n" + meta
        + "".join(f"##contig=<ID={c},length={n}>\n" for c, n in contigs.items())
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tkit\n" + body
    )  # fmt: skip
    return fast_bgzip_index_text(path, text)


_HG38 = {"chr1": 248_956_422, "chrX": 156_040_895, "chrY": 57_227_415, "chrM": 16_569}
_KIT_BODY = (
    "chr1\t1000\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n"
    "chrX\t5000\t.\tC\tT\t50\tPASS\t.\tGT\t1\n"
    "chrY\t2781480\t.\tC\tT\t50\tPASS\t.\tGT\t1\n"
    "chrY\t15000000\t.\tG\tA\t50\tPASS\t.\tGT\t1\n"
    "chrM\t73\t.\tA\tG\t50\tPASS\t.\tGT\t1\n"
    "chrM\t263\t.\tA\tG\t50\tPASS\t.\tGT\t1\n"
)


# --- y-haplogroup ------------------------------------------------------------


def _y_rows(output: Path, suffix: str) -> list[dict[str, str]]:
    with (output / f"yleaf/kit/kit.{suffix}").open(encoding="utf-8") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def test_855_unfiltered_caller_vcf_needs_explicit_quality_assessment(
    tmp_path, native_tables
):
    meta = (
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Block minimum">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
    )
    body = (
        "chrY\t100\t.\tA\tG\t60\t.\t.\tGT:DP:GQ\t1:20:60\n"
        "chrY\t110\t.\tA\tG\t60\t.\t.\tGT:DP:GQ\t1:20:60\n"
        "chrY\t120\t.\tA\tG\t5\t.\t.\tGT:DP:GQ\t1:20:60\n"
        "chrY\t135\t.\tA\t<NON_REF>\t60\t.\tEND=160\tGT:MIN_DP:GQ\t0:20:60\n"
    )
    raw = _vcf(tmp_path / "raw.vcf.gz", {"chrY": 1000}, body, meta)
    reference = write_fasta(tmp_path / "reference.fa", {"chrY": "A" * 1000})
    with pytest.raises(WGSExtractError, match="could not predict"):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            raw,
            "--build",
            "hg38",
            "--ref",
            str(reference),
            "--outdir",
            str(tmp_path / "unassessed"),
        )
    assessed = tmp_path / "kit.vcf.gz"
    run_command(
        [
            "bcftools",
            "filter",
            "--exclude",
            "QUAL<20",
            "--soft-filter",
            "LowQual",
            "--mode",
            "+",
            "-Oz",
            "-o",
            str(assessed),
            raw,
        ]
    )
    run_command(["bcftools", "index", str(assessed)])
    output = tmp_path / "assessed"
    run_wgsextract(
        "lineage",
        "y",
        "--input",
        str(assessed),
        "--build",
        "hg38",
        "--ref",
        str(reference),
        "--outdir",
        str(output),
    )
    assert Counter(row["state"] for row in _y_rows(output, "out")) == {"D": 2, "A": 5}
    assert {row["pos"] for row in _y_rows(output, "fmf")} == {"120", "130"}


@pytest.mark.parametrize("heterozygote", ["0/1", "1/0", "0|1", "1|0"])
@pytest.mark.parametrize("with_ad", [False, True])
def test_855_y_no_call_filtered_and_gt_order_are_unknown(
    tmp_path, native_tables, heterozygote, with_ad
):
    meta = (
        '##FILTER=<ID=LowQual,Description="Failed quality">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
    )
    if with_ad:
        meta += '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allele depths">\n'
    records = [
        (100, "PASS", "1", "20", "60", "0,20"),
        (110, "PASS", "1/1", "20", "60", "0,20"),
        (120, "LowQual", "1/1", "20", "60", "0,20"),
        (130, "PASS", "./.", "20", "60", "0,20"),
        (140, "PASS", heterozygote, "20", "60", "0,20"),
        (150, "PASS", ".", "20", "60", "20,0"),
        (160, "PASS", "1", "20", "5", "0,20"),
    ]
    body = "".join(
        f"chrY\t{pos}\t.\tA\tG\t60\t{flt}\t.\tGT:DP:GQ"
        + (":AD" if with_ad else "")
        + f"\t{gt}:{dp}:{gq}"
        + (f":{ad}" if with_ad else "")
        + "\n"
        for pos, flt, gt, dp, gq, ad in records
    )
    vcf = _vcf(tmp_path / "kit.vcf.gz", {"chrY": 1000}, body, meta)
    reference = write_fasta(tmp_path / "reference.fa", {"chrY": "A" * 1000})
    panel = tmp_path / "positions.txt"
    panel.write_text(
        (native_tables / "hg38/new_positions.txt")
        .read_text(encoding="utf-8")
        .replace("150\tA>G\tA\tG", "150\tG>A\tG\tA")
        .replace("151\tA>G\tA\tG", "151\tG>A\tG\tA"), encoding="utf-8"
    )  # fmt: skip
    output = tmp_path / "output"
    result = CommandResult(command="lineage y")
    with collecting(result):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            vcf,
            "--build",
            "hg38",
            "--ref",
            str(reference),
            "--outdir",
            str(output),
            "--pos-file",
            str(panel),
        )
    passing = _y_rows(output, "out")
    failed = _y_rows(output, "fmf")
    assert [(r["pos"], r["state"]) for r in passing] == [("100", "D"), ("110", "D")]
    assert len(failed) == 7
    assert {r["state"] for r in failed} == {"NA"}
    assert (
        next(r for r in failed if r["pos"] == "151")["Description"]
        == "Unassessed position"
    )
    assert any(w.code == "y_evidence_rejected" for w in result.warnings)


@pytest.mark.parametrize("build", ["hg19", "hg38", "t2t"])
def test_855_y_callable_reference_block_not_fasta_absence(
    tmp_path, native_tables, build
):
    meta = (
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
    )
    body = (
        "chrY\t100\t.\tA\tG\t60\tPASS\t.\tGT:DP:GQ\t1:20:60\n"
        "chrY\t110\t.\tA\tG\t60\tPASS\t.\tGT:DP:GQ\t1/1:20:60\n"
        "chrY\t135\t.\tA\t<NON_REF>\t60\tPASS\tEND=160\tGT:MIN_DP:GQ\t0/0:20:60\n"
        "chrY\t150\t.\tA\tG\t60\tPASS\t.\tGT:DP:GQ\t./.:20:60\n"
    )
    vcf = _vcf(tmp_path / "kit.vcf.gz", {"chrY": 1000}, body, meta)
    reference = write_fasta(tmp_path / "reference.fa", {"chrY": "A" * 1000})
    output = tmp_path / "output"
    run_wgsextract(
        "lineage",
        "y",
        "--input",
        vcf,
        "--build",
        build,
        "--ref",
        str(reference),
        "--outdir",
        str(output),
    )
    passing = _y_rows(output, "out")
    assert Counter(r["state"] for r in passing) == {"D": 2, "A": 4}
    assert {r["pos"] for r in _y_rows(output, "fmf")} == {"120", "130", "150"}
    assert all(int(r["reads"]) == 20 for r in passing)


@pytest.mark.parametrize(
    ("minimum", "expected_ancestral"),
    [("", 0), (";MIN_DP=3", 0), (";MIN_DP=20", 5)],
)
@pytest.mark.parametrize(
    "depth_format,depth_sample", [("GT:DP:GQ", "0:20:60"), ("GT:GQ", "0:60")]
)
def test_855_y_reference_block_point_depth_is_not_interior_evidence(
    tmp_path, native_tables, minimum, expected_ancestral, depth_format, depth_sample
):
    meta = (
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##INFO=<ID=MIN_DP,Number=1,Type=Integer,Description="Block minimum depth">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Point or average depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
    )
    body = (
        "chrY\t100\t.\tA\tG\t60\tPASS\t.\tGT:DP:GQ\t1:20:60\n"
        "chrY\t110\t.\tA\tG\t60\tPASS\t.\tGT:DP:GQ\t1:20:60\n"
        f"chrY\t135\t.\tA\t<NON_REF>\t60\tPASS\tEND=160{minimum}\t{depth_format}\t{depth_sample}\n"
    )
    vcf = _vcf(tmp_path / "kit.vcf.gz", {"chrY": 1000}, body, meta)
    reference = write_fasta(tmp_path / "reference.fa", {"chrY": "A" * 1000})
    output = tmp_path / "output"
    run_wgsextract(
        "lineage",
        "y",
        "--input",
        vcf,
        "--build",
        "hg38",
        "--ref",
        str(reference),
        "--outdir",
        str(output),
    )
    states = Counter(r["state"] for r in _y_rows(output, "out"))
    assert states["D"] == 2
    assert states["A"] == expected_ancestral


@pytest.mark.parametrize(
    ("format_field", "sample"),
    [
        ("GT:DP", "1:."),
        ("GT:DP", "1:0"),
        ("GT:DP", "1:9"),
        ("GT:AD:DP", "0/0:0,20:20"),
        ("GT:AD:DP", "1:.:."),
    ],
)
def test_855_y_missing_depth_and_ad_gt_disagreement_cannot_predict(
    tmp_path, native_tables, format_field, sample
):
    meta = (
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allele depths">\n'
    )
    vcf = _vcf(
        tmp_path / "kit.vcf.gz",
        {"chrY": 1000},
        f"chrY\t100\t.\tA\tG\t60\tPASS\t.\t{format_field}\t{sample}\n",
        meta,
    )
    output = tmp_path / "output"
    with pytest.raises(WGSExtractError, match="could not predict"):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            vcf,
            "--build",
            "hg38",
            "--no-ref-inference",
            "--outdir",
            str(output),
        )
    assert not _y_rows(output, "out")


@pytest.mark.parametrize("tree_links", [False, True])
def test_y_haplogroup_from_vcf_uses_native_markers_only_on_chry(
    tmp_path,
    capsys,
    tree_links,
    native_tables,
):
    body = "chr1\t100\t.\tA\tT\t50\tPASS\t.\tGT\t1\n" + "".join(
        f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT\t{gt}\n"
        for pos, gt in ((100, 1), (110, 1), (120, 1), (130, 1), (140, 0), (150, 0))
    )
    vcf = _vcf(
        tmp_path / "kit.vcf.gz",
        _HG38,
        body.replace("\tGT\t", "\tGT:DP\t").replace("\n", ":20\n"),
        '##reference=GRCh38.fa\n##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n',
    )
    run_wgsextract(
        "lineage", "y", "--input", vcf, "--outdir", str(tmp_path / "o"),
        "--no-ref-inference",
        *(["--tree-links"] if tree_links else []),
    )  # fmt: skip
    assert sorted(p.name for p in (tmp_path / "o").iterdir()) == ["yleaf"]
    output = capsys.readouterr().out
    assert "R1b1\tM-leaf\tVCF\t6\t1.0\t1.0\t1.0\t1.0" in output
    assert "Ralf et al." in output
    # Issue #359: the result names the tree release it was called against.
    yfull = MANIFEST["trees"]["yfull"]
    assert (
        f"tree YFull YTree {yfull['version']} ({yfull['date']}, {yfull['license']})"
        in output
    )
    assert ("https://www.yfull.com/tree/M-leaf/" in output) is tree_links
    assert ("https://hras.yseq.net/?dna_type=y&hg=M-leaf" in output) is tree_links
    assert (
        "https://discover.familytreedna.com/y-dna/M-leaf/tree" in output
    ) is tree_links


@pytest.mark.parametrize("name", ["kit.vcf.bgz", "kit.VCF.BGZ"])
def test_issue_1243_y_haplogroup_reads_vcf_bgz(tmp_path, capsys, native_tables, name):
    # gnomAD-style .vcf.bgz input was refused as not a BAM, CRAM or VCF.
    body = "".join(
        f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t{gt}:20\n"
        for pos, gt in ((100, 1), (110, 1), (120, 1), (130, 1), (140, 0), (150, 0))
    )
    meta = '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
    vcf = _vcf(tmp_path / name, _HG38, body, "##reference=GRCh38.fa\n" + meta)
    output = tmp_path / "o"
    run_wgsextract(
        "lineage", "y", "--input", vcf, "--outdir", str(output),
        "--no-ref-inference",
    )  # fmt: skip
    assert "R1b1\tM-leaf\tVCF\t6" in capsys.readouterr().out
    assert len(_y_rows(output, "out")) == 6


@pytest.mark.parametrize(
    "prediction",
    [
        "Sample_name\tHg\tHg_marker\n",
        "Sample_name\tHg\tHg_marker\tValid_markers\nkit\tNA\t\t0\n",
        "Sample_name\tHg\tHg_marker\tValid_markers\nkit\tNA\t\t3\n",
    ],
)
def test_y_haplogroup_without_a_prediction_is_an_error(
    tmp_path, monkeypatch, prediction
):
    from wgsextract_cli.ydna.yleaf_native import analysis

    def no_call(_input, output, **_kwargs):
        output.mkdir(parents=True, exist_ok=True)
        (output / "hg_prediction.hg").write_text(prediction, encoding="utf-8")
        return output / "hg_prediction.hg"

    # Yleaf's analysis is the boundary: what it writes when nothing matched.
    monkeypatch.setattr(analysis, "analyze", no_call)
    vcf = _vcf(tmp_path / "kit.vcf.gz", _HG38, _KIT_BODY)
    with pytest.raises(WGSExtractError, match="could not predict a Y haplogroup"):
        run_wgsextract(
            "lineage", "y", "--input", vcf, "--no-ref-inference",
        )  # fmt: skip


def test_mitochondrial_tree_links_are_opt_in(tmp_path, capsys):
    from wgsextract_cli.commands.lineage import _print_haplogrep_result

    output = tmp_path / "haplogrep.txt"
    output.write_text(_HAPLOGREP + '"kit"\t"1-16569"\t"H1c"\t"1"\t"0.93"\n', encoding="utf-8")  # fmt: skip
    _print_haplogrep_result(str(output), None)
    assert "https://" not in capsys.readouterr().out
    _print_haplogrep_result(str(output), None, tree_links=True)
    text = capsys.readouterr().out
    assert "https://www.yfull.com/mtree/H1c/" in text
    assert "https://hras.yseq.net/?dna_type=mt&hg=H1c" in text
    assert "https://discover.familytreedna.com/mtdna/H1c/tree" in text


def test_y_haplogroup_uses_the_vcf_build(tmp_path, monkeypatch):
    from wgsextract_cli.ydna.yleaf_native import analysis

    seen = []

    def stop(*args, **kwargs):
        seen.append(kwargs["build"])
        raise WGSExtractError("stop")

    monkeypatch.setattr(analysis, "analyze", stop)
    hg19 = {"chr1": 249_250_621, "chrY": 59_373_566}
    body = "chrY\t7000000\t.\tG\tA\t50\tPASS\t.\tGT\t1\n"
    vcf = _vcf(tmp_path / "kit.vcf.gz", hg19, body, "##reference=hg19.fa\n")
    with pytest.raises(WGSExtractError, match="stop"):
        run_wgsextract("lineage", "y", "--input", vcf)
    assert seen == ["hg19"]


@pytest.mark.parametrize(
    ("reference_build", "no_inference", "mismatch"),
    [("hg19", False, True), ("hg38", False, False), ("hg19", True, False)],
)
def test_y_build_override_cannot_infer_against_an_incompatible_fasta(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    native_tables: Path,
    reference_build: str,
    no_inference: bool,
    mismatch: bool,
) -> None:
    reference = write_fasta(tmp_path / f"{reference_build}.fa", {"chrY": "A" * 400})
    vcf = _vcf(
        tmp_path / "kit.vcf.gz",
        {"chrY": 400},
        "".join(
            f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t{gt}:20\n"
            for pos, gt in ((100, 1), (110, 1), (120, 1), (130, 1), (140, 0), (150, 0))
        ),
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n',
    )
    args = ["lineage", "y", "--input", vcf, "--build", "hg38"]
    args += ["--ref", str(reference)]
    if mismatch:
        with pytest.raises(WGSExtractError, match="selected reference FASTA is hg19"):
            run_wgsextract(*args)
        assert not (tmp_path / "yleaf").exists()
    else:
        run_wgsextract(*args, *(["--no-ref-inference"] if no_inference else []))
        assert "R1b1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("build", "yleaf"),
    [("hg38", "hg38"), ("hs37d5", "hg19"), ("GRCh37", "hg19"), ("t2t", "t2t")],
)
def test_yleaf_build_names(build, yleaf, tmp_path, monkeypatch):
    from wgsextract_cli.ydna.yleaf_native import analysis as yleaf_analysis

    assert resolve_build(build, allowed=("hg19", "hg38", "t2t"), require=True) == yleaf
    vcf = _vcf(
        tmp_path / "kit.vcf.gz",
        {"chrY": 400},
        "chrY\t100\t.\tG\tA\t50\tPASS\t.\tGT\t1\n",
        f"##reference={build}.fa\n",
    )
    seen: list[str] = []

    def stop(*_args, build: str, **_kwargs):
        seen.append(build)
        raise WGSExtractError("stop")

    monkeypatch.setattr(yleaf_analysis, "analyze", stop)
    with pytest.raises(WGSExtractError, match="stop"):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            vcf,
            "--no-ref-inference",
            "--force",
        )
    assert seen == [yleaf]


def test_yleaf_build_refuses_unknown_or_unsupported_builds(tmp_path):
    from wgsextract_cli.core.utils import UsageError

    vcf = _vcf(
        tmp_path / "unknown.vcf.gz",
        {"chrY": 400},
        "chrY\t100\t.\tG\tA\t50\tPASS\t.\tGT\t1\n",
    )
    with pytest.raises(UsageError, match="--build"):
        run_wgsextract("lineage", "y", "--input", vcf, "--no-ref-inference", "--force")
    with pytest.raises(UsageError, match="not supported"):
        resolve_build("hg18", allowed=("hg19", "hg38", "t2t"), require=True)


def test_y_haplogroup_vcf_without_chry_fails(tmp_path, native_tables):
    body = _KIT_BODY.replace("chrY", "chrX")
    vcf = _vcf(tmp_path / "f.vcf.gz", _HG38, body, "##reference=GRCh38.fa\n")
    with pytest.raises(WGSExtractError, match="no records on chromosome Y"):
        run_wgsextract("lineage", "y", "--input", vcf, "--no-ref-inference")
    assert not (tmp_path / "calls.jsonl").exists()


def test_y_haplogroup_reports_no_matching_markers(tmp_path, native_tables):
    vcf = _vcf(tmp_path / "kit.vcf.gz", _HG38, _KIT_BODY, "##reference=GRCh38.fa\n")
    with pytest.raises(WGSExtractError, match="could not predict"):
        run_wgsextract(
            "lineage", "y", "--input", vcf,
            "--no-ref-inference",
        )  # fmt: skip


def test_y_haplogroup_fastq_requires_explicit_alignment(tmp_path):
    ref = write_fasta(tmp_path / "ref.fa", {"chrY": "ACGT" * 100})
    fq = tmp_path / "kit.fastq.gz"
    fq.write_bytes(gzip.compress(b"@r1\nACGT\n+\nIIII\n"))
    argv = ["lineage", "y", "--input", str(fq), "--ref", str(ref)]
    with pytest.raises(WGSExtractError, match="Align FASTQ"):
        run_wgsextract(*argv)


def _reads(
    chrom: str,
    genome: str,
    n: int,
    start: int = 0,
    snp: int | None = None,
    alt: str = "C",
):
    """``n`` 50 bp reads at ``start``, with ``alt`` at 0-based ``snp`` if given."""
    seq = genome[start : start + 50]
    if snp is not None:
        seq = seq[: snp - start] + alt + seq[snp - start + 1 :]
    return [
        f"{chrom}_{i}\t0\t{chrom}\t{start + 1}\t60\t50M\t*\t0\t0\t{seq}\t{'I' * 50}"
        for i in range(n)
    ]


def test_y_haplogroup_from_cram_decodes_with_the_reference(tmp_path, native_tables):
    header = ["@SQ\tSN:chrX\tLN:400", "@SQ\tSN:chrY\tLN:400"]
    # A derived marker at position 130 (A>G).
    genome = "".join(
        "G" if pos in (100, 110, 120, 130) else "A" for pos in range(1, 401)
    )
    ref = write_fasta(tmp_path / "ref.fa", {"chrX": genome, "chrY": genome})
    bam = sam_to_bam(
        header + _reads("chrY", genome, 20, start=95), tmp_path / "kit.bam"
    )
    run_wgsextract(
        "lineage", "y", "--input", bam, "--ref", str(ref), "--build", "hg38",
    )  # fmt: skip
    bam_prediction = (tmp_path / "WGSEv6" / "yleaf/hg_prediction.hg").read_text(encoding="utf-8")  # fmt: skip
    assert _y_rows(tmp_path / "WGSEv6", "fmf") == []

    from wgsextract_cli.core.utils import run_command

    cram = str(tmp_path / "kit.cram")
    run_command(["samtools", "view", "-C", "-T", str(ref), "-o", cram, bam])
    run_command(["samtools", "index", cram])
    run_wgsextract(
        "lineage", "y", "--input", cram, "--ref", str(ref), "--build", "hg38",
    )  # fmt: skip
    assert (tmp_path / "WGSEv6" / "yleaf/hg_prediction.hg").read_text(
        encoding="utf-8"
    ) == bam_prediction
    assert _y_rows(tmp_path / "WGSEv6", "fmf") == []


def test_y_haplogroup_from_cram_without_a_reference_fails(
    tmp_path, monkeypatch, native_tables
):
    genome = "".join(random.Random(7).choices("ACGT", k=400))
    encoder = tmp_path / "encoder"
    encoder.mkdir()
    ref = write_fasta(encoder / "ref.fa", {"chrX": genome, "chrY": genome})
    header = ["@SQ\tSN:chrX\tLN:400", "@SQ\tSN:chrY\tLN:400"]
    bam = sam_to_bam(header + _reads("chrY", genome, 20, start=95), encoder / "k.bam")
    cram = str(tmp_path / "kit.cram")

    from wgsextract_cli.core.utils import run_command

    run_command(["samtools", "view", "-C", "-T", str(ref), "-o", cram, bam])
    run_command(["samtools", "index", cram])
    # Nothing can find the encoding reference: not beside the CRAM, not in a
    # library, and not from htslib's MD5 lookup (which defaults to the network).
    for path in encoder.iterdir():
        path.unlink()
    monkeypatch.setenv("REF_PATH", str(tmp_path / "no-ref-cache"))
    monkeypatch.delenv("REF_CACHE", raising=False)

    with pytest.raises(WGSExtractError, match="reference FASTA.*CRAM"):
        run_wgsextract("lineage", "y", "--input", cram, "--build", "hg38")
    assert not list(tmp_path.rglob("hg_prediction.hg"))


def test_y_haplogroup_rejects_unsupported_input(tmp_path):
    sam = tmp_path / "kit.sam"
    sam.write_text("@SQ\tSN:chrY\tLN:10\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="Native Yleaf accepts"):
        run_wgsextract(
            "lineage", "y", "--input", str(sam),
        )  # fmt: skip


@pytest.mark.parametrize(
    ("meta", "contigs", "expected"),
    [
        (
            "##reference=chm13v2.0.fa\n",
            {"chr1": 248_387_328, "chrY": 62_460_029},
            "t2t",
        ),
        (
            "##reference=human_g1k_v37.fasta\n",
            {"1": 249_250_621, "Y": 59_373_566},
            "hg19",
        ),
    ],
)
def test_y_haplogroup_detects_build_from_vcf_contig_lengths(
    tmp_path,
    meta,
    contigs,
    expected,
    monkeypatch,
):
    y = "chrY" if "chrY" in contigs else "Y"
    vcf = _vcf(
        tmp_path / "kit.vcf.gz",
        contigs,
        f"{y}\t100\t.\tA\tG\t50\tPASS\t.\tGT\t1\n",
        meta,
    )
    from wgsextract_cli.ydna.yleaf_native import analysis

    seen = []

    def stop(*args, **kwargs):
        seen.append(kwargs["build"])
        raise WGSExtractError("stop")

    monkeypatch.setattr(analysis, "analyze", stop)
    with pytest.raises(WGSExtractError, match="stop"):
        run_wgsextract("lineage", "y", "--input", vcf)
    assert seen == [expected]


# --- mt-haplogroup -----------------------------------------------------------


@pytest.mark.parametrize("mt", ["chrM", "MT"])
def test_mt_haplogroup_from_vcf_hands_haplogrep_only_mtdna(tmp_path, capsys, mt):
    contigs = {(mt if c == "chrM" else c): n for c, n in _HG38.items()}
    vcf = _vcf(tmp_path / "kit.vcf.gz", contigs, _KIT_BODY.replace("chrM", mt))
    run_wgsextract(
        "lineage", "mt", "--input", vcf, "--outdir", str(tmp_path / "o"),
        "--haplogrep-path", _haplogrep(tmp_path),
        *(["--tree-links"] if mt == "chrM" else []),
    )  # fmt: skip
    call = _haplogrep_call(tmp_path)
    # contract: Haplogrep must not use a remote tree repository on classify.
    assert "repositories: []" in call["cfg"]
    assert call["records"] == [[mt, "73", "A", "G", "1"], [mt, "263", "A", "G", "1"]]
    assert sorted(p.name for p in (tmp_path / "o").iterdir()) == [
        "haplogrep_results.txt"
    ]
    out = capsys.readouterr().out
    assert "Haplogroup      : H1c" in out and "Quality         : 0.93" in out
    assert ("https://www.yfull.com/mtree/H1c/" in out) is (mt == "chrM")
    assert ("https://discover.familytreedna.com/mtdna/H1c/tree" in out) is (
        mt == "chrM"
    )


def test_mt_haplogroup_vcf_without_mtdna_fails(tmp_path):
    body = "".join(line for line in _KIT_BODY.splitlines(True) if "chrM" not in line)
    vcf = _vcf(tmp_path / "kit.vcf.gz", _HG38, body)
    with pytest.raises(WGSExtractError, match="no variants on chromosome (chrM|MT)"):
        run_wgsextract(
            "lineage", "mt", "--input", vcf,
            "--haplogrep-path", _haplogrep(tmp_path),
        )  # fmt: skip
    assert not (tmp_path / "temp_haplogrep_input.vcf.gz").exists()


def test_mt_haplogroup_haplogrep_failure_cleans_up(tmp_path):
    vcf = _vcf(tmp_path / "kit.vcf.gz", _HG38, _KIT_BODY)
    with pytest.raises(WGSExtractError, match="Haplogrep failed"):
        run_wgsextract(
            "lineage", "mt", "--input", vcf, "--outdir", str(tmp_path / "o"),
            "--haplogrep-path", _haplogrep(tmp_path, code=2),
        )  # fmt: skip
    assert sorted(p.name for p in (tmp_path / "o").iterdir()) == [
        "haplogrep_results.txt"
    ]


def _mito_bam(
    tmp_path: Path, mt_length: int, read_groups: tuple[str, ...] = ()
) -> tuple[str, Path]:
    """A BAM with 12 reads carrying ALT C at chrM:150 (and none elsewhere)."""
    names = ("ref.fa", "ref.fa.fai", "kit.bam", "kit.bam.bai")

    def _build(root: Path) -> None:
        rng = random.Random(3)
        mito = "".join(rng.choice("AGT") for _ in range(mt_length))
        write_fasta(root / "ref.fa", {"chr1": mito[:500], "chrM": mito})
        header = ["@SQ\tSN:chr1\tLN:500", f"@SQ\tSN:chrM\tLN:{mt_length}"]
        header += [f"@RG\tID:{sample}\tSM:{sample}" for sample in read_groups]
        reads = _reads("chrM", mito, 12, start=120, snp=149) + _reads("chr1", mito, 5)
        sam_to_bam(header + reads, root / "kit.bam")

    _copy_cached_bundle(
        f"mito-bam:{mt_length}:{','.join(read_groups)}",
        names,
        tmp_path,
        _build,
    )
    return str(tmp_path / "kit.bam"), tmp_path / "ref.fa"


def test_mt_haplogroup_from_bam_calls_haploid_mtdna_variants(tmp_path):
    bam, ref = _mito_bam(tmp_path, 16_569)
    run_wgsextract(
        "lineage", "mt", "--input", bam, "--ref", str(ref),
        "--haplogrep-path", _haplogrep(tmp_path),
    )  # fmt: skip
    call = _haplogrep_call(tmp_path)
    assert [(*r[:2], r[3], r[4].split(":")[0]) for r in call["records"]] == [
        ("chrM", "150", "C", "1")
    ]
    assert not (tmp_path / "temp_haplogrep_input.vcf.gz").exists()


def test_mt_haplogroup_refuses_or_warns_on_yoruba_mtdna(tmp_path, caplog):
    bam, ref = _mito_bam(tmp_path, 16_571)
    with caplog.at_level(logging.WARNING):
        try:
            run_wgsextract(
                "lineage", "mt", "--input", bam, "--ref", str(ref),
                "--haplogrep-path", _haplogrep(tmp_path),
            )  # fmt: skip
        except WGSExtractError as e:
            assert "Yoruba" in str(e)
            return
    assert "Yoruba" in caplog.text


def _mito_on(tmp_path: Path, mito: str, m5: str = "") -> tuple[str, Path]:
    """A BAM on a chrM-only reference, its reads carrying ALT C at 1-based 2011."""
    assert mito[2010] != "C"
    names = ("ref.fa", "ref.fa.fai", "kit.bam", "kit.bam.bai")

    def _build(root: Path) -> None:
        write_fasta(root / "ref.fa", {"chrM": mito})
        sq = f"@SQ\tSN:chrM\tLN:{len(mito)}" + (f"\tM5:{m5}" if m5 else "")
        reads = _reads("chrM", mito, 12, start=1990, snp=2010)
        sam_to_bam([sq, *reads], root / "kit.bam")

    mito_digest = hashlib.sha256(mito.encode("ascii")).hexdigest()
    _copy_cached_bundle(f"mito-on:{mito_digest}:{m5}", names, tmp_path, _build)
    return str(tmp_path / "kit.bam"), tmp_path / "ref.fa"


@pytest.mark.parametrize("chrm", ["rotated", "origin split", "M5"])
def test_mt_haplogroup_refuses_a_chrm_that_is_not_rcrs_positions_827(tmp_path, chrm):
    """#827: CHM13's chrM is the rCRS's length but rotated 576 bp, so it passed
    the length check and Haplogrep classified shifted positions. Since #832
    CHM13's own chrM is mapped onto the rCRS; other rotations are refused."""
    rcrs = pinned_sequences()[0]
    mito = {
        "rotated": rcrs[576:] + rcrs[:576],
        "origin split": rcrs[1:] + rcrs[:1],  # its first 40 bp cross the end
        "M5": rcrs,
    }[chrm]
    # M5: the header says CHM13 even though --ref is (wrongly) an rCRS FASTA.
    bam, ref = _mito_on(tmp_path, mito, m5=CHM13_CHRM_MD5 if chrm == "M5" else "")
    with pytest.raises(WGSExtractError) as error:
        run_wgsextract(
            "lineage", "mt", "--input", bam, "--ref", str(ref),
            "--haplogrep-path", _haplogrep(tmp_path),
        )  # fmt: skip
    if chrm == "M5":
        assert "CHM13v2.0's chrM in the alignment's header" in str(error.value)
        assert "--ref" in str(error.value)
    else:
        assert "not the rCRS" in str(error.value) and "realign" in str(error.value)
    assert not (tmp_path / "calls.jsonl").exists()  # Haplogrep never ran


@pytest.mark.parametrize("chrm", ["rCRS", "unrecognised"])
def test_mt_haplogroup_warns_unless_the_chrm_is_confirmed_rcrs_827(tmp_path, chrm):
    rcrs = pinned_sequences()[0]
    mito = rcrs if chrm == "rCRS" else rcrs[::-1].replace("C", "G")
    bam, ref = _mito_on(tmp_path, mito)
    result = _classify(
        bam, tmp_path / "o", ref=ref, haplogrep_path=_haplogrep(tmp_path)
    )
    unconfirmed = "mt_reference_unconfirmed" in {w.code for w in result.warnings}
    assert unconfirmed is (chrm == "unrecognised")
    call = _haplogrep_call(tmp_path)
    assert [r[:2] + r[3:4] for r in call["records"]] == [["chrM", "2011", "C"]]


@pytest.mark.parametrize(
    "evidence",
    ["REF alleles", "stale rCRS md5", "contig md5", "quoted md5", "plain VCF md5"],
)
def test_mt_haplogroup_refuses_a_vcf_called_against_chm13_827(tmp_path, evidence):
    """#827: a VCF called against CHM13 reads as rCRS positions to Haplogrep."""
    rcrs, chm13 = pinned_sequences()
    sites = [73, 263, 750, 2706, 7028]
    if evidence in ("REF alleles", "stale rCRS md5"):
        md5 = RCRS_MD5 if evidence == "stale rCRS md5" else ""
        meta = f"##contig=<ID=chrM,length=16569,md5={md5}>\n" if md5 else ""
        refs = chm13
    else:
        md5 = f'"{CHM13_CHRM_MD5}"' if evidence == "quoted md5" else CHM13_CHRM_MD5
        meta, refs = f"##contig=<ID=chrM,length=16569,md5={md5}>\n", rcrs
    body = "".join(
        f"chrM\t{p}\t.\t{refs[p - 1]}\t{'T' if refs[p - 1] != 'T' else 'G'}"
        "\t50\tPASS\t.\tGT\t1\n"
        for p in sites
    )
    contigs = {} if meta else {"chrM": 16_569}
    vcf = _vcf(tmp_path / "kit.vcf.gz", contigs, body, meta)
    if evidence == "plain VCF md5":
        plain = tmp_path / "plain.vcf"  # can't be indexed, so its chrM is a guess
        plain.write_bytes(gzip.decompress(Path(vcf).read_bytes()))
        vcf = str(plain)
    # #832: a variants-only VCF can't be mapped onto the rCRS (10208).
    with pytest.raises(WGSExtractError, match="CHM13v2.0's chrM.*variants only"):
        run_wgsextract(
            "lineage", "mt", "--input", vcf,
            "--haplogrep-path", _haplogrep(tmp_path),
        )  # fmt: skip
    assert not (tmp_path / "calls.jsonl").exists()


def test_mt_haplogroup_refuses_mtdna_split_over_two_contigs_827(tmp_path):
    """#827: an MT contig's rCRS md5 mustn't vouch for chrM records too."""
    body = (
        "MT\t73\t.\tA\tG\t50\tPASS\t.\tGT\t1\nchrM\t263\t.\tA\tG\t50\tPASS\t.\tGT\t1\n"
    )
    vcf = _vcf(tmp_path / "kit.vcf.gz", {"MT": 16_569, "chrM": 16_569}, body)
    plain = tmp_path / "plain.vcf"
    plain.write_bytes(gzip.decompress(Path(vcf).read_bytes()))
    with pytest.raises(WGSExtractError, match="records on MT, chrM"):
        run_wgsextract(
            "lineage", "mt", "--input", str(plain),
            "--haplogrep-path", _haplogrep(tmp_path),
        )  # fmt: skip


@pytest.mark.parametrize("at_10208", ["C", "T"])
def test_mt_haplogroup_maps_a_chm13_chrm_onto_rcrs_positions_832(tmp_path, at_10208):
    """#832: an alignment on CHM13's chrM was refused. It is mapped onto the
    rCRS now: HG00096's 750G sits at CHM13 174, and a sample matching CHM13
    at 10208 has no variant there yet carries 10208C against the rCRS."""
    chm13 = pinned_sequences()[1]
    assert (chm13[173], chm13[9630]) == ("A", "C")
    ref = write_fasta(tmp_path / "ref.fa", {"chrM": chm13})
    reads = _reads("chrM", chm13, 12, start=150, snp=173, alt="G")
    snp = 9630 if at_10208 == "T" else None
    reads += _reads("chrM", chm13, 12, start=9600, snp=snp, alt="T")
    bam = sam_to_bam([f"@SQ\tSN:chrM\tLN:{len(chm13)}", *reads], tmp_path / "k.bam")
    result = _classify(
        bam, tmp_path / "o", ref=ref, haplogrep_path=_haplogrep(tmp_path)
    )
    call = _haplogrep_call(tmp_path)
    expected = [["chrM", "750", "A", "G"]]
    expected += [["chrM", "10208", "T", "C"]] if at_10208 == "C" else []
    assert [r[:4] for r in call["records"]] == expected
    assert f"md5={RCRS_MD5}" in "".join(call["contigs"])
    assert "rCRS" in result.details["mt_reference"]
    assert not result.warnings


_POLY_C = {  # CHM13 16294-16310 is rCRS 302-316 with a C after 310
    "HG00096": (
        "16294\t.\tACCCCCCC\tACCCCCCCC",
        [("302", "A", "AC"), ("310", "T", "TC")],
    ),
    "CHM13's C": ("", [("310", "T", "TC")]),
    "the rCRS's": ("16302\t.\tTC\tT", []),
    # A shorter allele keeps the longer one's REF padding (GATK, DeepVariant).
    "the rCRS's, padded": ("16302\t.\tTCC\tT,TC", []),
}


@pytest.mark.parametrize("sample", _POLY_C)
def test_mt_haplogroup_renormalises_chm13_indels_against_rcrs_832(tmp_path, sample):
    """#832: indels in the poly-C run by rCRS 310 are restated against the
    rCRS, left-aligned as bcftools calls them there; CHM13's extra C counts
    only when the sample has it."""
    indel, expected = _POLY_C[sample]
    chm13 = pinned_sequences()[1]
    rows = [
        (q, f"chrM\t{q}\t.\t{chm13[q - 1]}\t.\t50\tPASS\t.\tGT\t0\n")
        for q in range(16280, 16321)
    ]
    if indel:  # after the reference call at its position
        gt = len(indel.split()[3].split(","))  # the last ALT
        rows.append((int(indel.split()[0]), f"chrM\t{indel}\t50\tPASS\t.\tGT\t{gt}\n"))
    body = "".join(row for _q, row in sorted(rows, key=lambda r: r[0]))
    meta = f"##contig=<ID=chrM,length=16569,md5={CHM13_CHRM_MD5}>\n"
    vcf = _vcf(tmp_path / "kit.vcf.gz", {}, body, meta)
    _classify(vcf, tmp_path / "o", haplogrep_path=_haplogrep(tmp_path))
    call = _haplogrep_call(tmp_path)
    assert [tuple(r[1:4]) for r in call["records"]] == expected


def test_mt_haplogroup_contamination_needs_the_alignment_on_chm13_832(tmp_path):
    chm13 = pinned_sequences()[1]
    meta = f"##contig=<ID=chrM,length=16569,md5={CHM13_CHRM_MD5}>\n"
    body = f"chrM\t174\t.\t{chm13[173]}\t.\t50\tPASS\t.\tGT\t0\n"
    vcf = _vcf(tmp_path / "kit.vcf.gz", {}, body, meta)
    with pytest.raises(WGSExtractError, match="--contamination.*BAM or CRAM"):
        run_wgsextract(
            "lineage", "mt", "--input", vcf, "--contamination",
            "--haplogrep-path", _haplogrep(tmp_path),
            "--haplocheck-path", _haplogrep(tmp_path),
        )  # fmt: skip
    assert not (tmp_path / "calls.jsonl").exists()


_CHM13_META = (
    f"##contig=<ID=chrM,length=16569,md5={CHM13_CHRM_MD5}>\n"
    '##INFO=<ID=END,Number=1,Type=Integer,Description="end">\n'
)


@pytest.mark.parametrize(
    ("site", "af", "expected"),
    [
        (9631, "", None),
        (9631, "0.5", None),
        # Mutect2 writes 0/1 even for a homoplasmy; Haplogrep's level decides.
        (9631, "0.99", []),
        (9631, "0.05", [["10208", "T", "C"]]),
        (174, "", [["750", "A", "G"]]),
    ],
)
def test_mt_haplogroup_refuses_a_mixed_call_at_rcrs_10208_on_chm13_832(
    tmp_path, site, af, expected
):
    """PR #927 review: a CHM13 0/1 9631 C>T read as T, so the sample's C
    vanished at rCRS 10208. A mixture there is refused unless its level
    (FORMAT/AF) puts one allele above Haplogrep's 0.9; one elsewhere still
    reads as its ALT, as on an rCRS VCF."""
    chm13 = pinned_sequences()[1]
    alt = "T" if site == 9631 else "G"
    fmt, level = ("GT:AF", f":{af}") if af else ("GT", "")
    body = (
        f"chrM\t{site - 1}\t.\t{chm13[site - 2]}\t.\t50\tPASS\t.\tGT\t0/0\n"
        f"chrM\t{site}\t.\t{chm13[site - 1]}\t{alt}\t50\tPASS\t.\t{fmt}\t0/1{level}\n"
    )
    meta = _CHM13_META + '##FORMAT=<ID=AF,Number=A,Type=Float,Description="l">\n'
    vcf = _vcf(tmp_path / "kit.vcf.gz", {}, body, meta)
    if expected is None:
        with pytest.raises(CommandFailed, match=r"mixed call.*rCRS 10208"):
            _classify(vcf, tmp_path / "o", haplogrep_path=_haplogrep(tmp_path))
        assert not (tmp_path / "calls.jsonl").exists()
    else:
        _classify(vcf, tmp_path / "o", haplogrep_path=_haplogrep(tmp_path))
        call = _haplogrep_call(tmp_path)
        assert [r[1:4] for r in call["records"]] == expected


@pytest.mark.parametrize("alt", ["CA", "C"])
def test_mt_haplogroup_keeps_the_anchor_of_a_chm13_gvcf_record_832(tmp_path, alt):
    """PR #927 review: a gVCF's 9631 CT>CA (or CT>C) keeps CHM13's C at
    9631, but with no reference block over it that C was dropped, and with it
    rCRS 10208C."""
    chm13 = pinned_sequences()[1]
    assert chm13[9630:9632] == "CT"
    body = (
        f"chrM\t1\t.\t{chm13[0]}\t<NON_REF>\t.\tPASS\tEND=100\tGT\t0/0\n"
        f"chrM\t9631\t.\tCT\t{alt},<NON_REF>\t50\tPASS\t.\tGT\t1/1\n"
    )
    vcf = _vcf(tmp_path / "kit.vcf.gz", {}, body, _CHM13_META)
    _classify(vcf, tmp_path / "o", haplogrep_path=_haplogrep(tmp_path))
    call = _haplogrep_call(tmp_path)
    assert ["10208", "T", "C"] in [r[1:4] for r in call["records"]]
    if alt == "CA":
        assert ["10209", "T", "A"] in [r[1:4] for r in call["records"]]


def _chm13_vcf(path: Path, samples: list[str], refcall: str) -> str:
    """A CHM13 chrM VCF of ``samples`` with 750G (at CHM13 174) and a 9631
    C>T row each sample calls ``refcall``; sites only without samples."""
    from tests.vcf_pipeline_helpers import fast_bgzip_index_text

    chm13 = pinned_sequences()[1]
    rows = [(174, chm13[173], "G", "1"), (9631, "C", "T", refcall)]
    header = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"
    if samples:
        header += "\tFORMAT\t" + "\t".join(samples)
    body = "".join(
        f"chrM\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t."
        + ("\tGT" + f"\t{gt}" * len(samples) if samples else "")
        + "\n"
        for pos, ref, alt, gt in rows
    )
    text = (
        "##fileformat=VCFv4.2\n" + _CHM13_META
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        + header + "\n" + body
    )  # fmt: skip
    return fast_bgzip_index_text(path, text)


@pytest.mark.parametrize(
    ("shape", "error"),
    [
        ("RefCall", "variants only"),
        ("two samples", "--sample"),
        ("sites only", "no samples"),
    ],
)
def test_mt_haplogroup_needs_reference_only_records_on_chm13_832(
    tmp_path, shape, error
):
    """PR #927 review: a 0/0 on a real ALT (a DeepVariant RefCall, a cohort
    subset) passed for all-sites calls and dropped 10208C; multi-sample and
    sites-only VCFs crashed unpacking genotypes."""
    samples = {"RefCall": ["kit"], "two samples": ["kit", "mum"], "sites only": []}
    vcf = _chm13_vcf(tmp_path / "kit.vcf.gz", samples[shape], "0/0")
    with pytest.raises(CommandFailed, match=error):
        _classify(vcf, tmp_path / "o", haplogrep_path=_haplogrep(tmp_path))
    assert not (tmp_path / "calls.jsonl").exists()


def test_mt_haplogroup_refuses_an_rcrs_header_on_a_chm13_reference_832(tmp_path):
    """PR #927 review: an alignment whose header gives the rCRS's M5, run with
    a CHM13 --ref, was called against CHM13 and mapped as if aligned to it."""
    chm13 = pinned_sequences()[1]
    bam, ref = _mito_on(tmp_path, chm13, m5=RCRS_MD5)
    with pytest.raises(WGSExtractError) as error:
        run_wgsextract(
            "lineage", "mt", "--input", bam, "--ref", str(ref),
            "--haplogrep-path", _haplogrep(tmp_path),
        )  # fmt: skip
    assert "rCRS in the alignment's header" in str(error.value)
    assert "CHM13v2.0's chrM" in str(error.value) and "--ref" in str(error.value)
    assert not (tmp_path / "calls.jsonl").exists()


@pytest.mark.parametrize(("ref", "md5"), [("A", ""), ("A", "0" * 32), ("A", RCRS_MD5)])
def test_mt_haplogroup_vcf_warns_unless_its_chrm_is_confirmed_rcrs_827(
    tmp_path, ref, md5
):
    """#827: rCRS and CHM13 share the A at 73, so only an rCRS md5 confirms
    it; an unknown md5 proves nothing (a REF matching neither is refused, #2757)."""
    meta = f"##contig=<ID=chrM,length=16569,md5={md5}>\n" if md5 else ""
    body = f"chrM\t73\t.\t{ref}\tG\t50\tPASS\t.\tGT\t1\n"
    vcf = _vcf(tmp_path / "kit.vcf.gz", {} if md5 else {"chrM": 16_569}, body, meta)
    result = _classify(vcf, tmp_path / "o", haplogrep_path=_haplogrep(tmp_path))
    warned = "mt_reference_unconfirmed" in {w.code for w in result.warnings}
    assert warned is (md5 != RCRS_MD5)


@pytest.mark.parametrize(
    "result",
    [
        _HAPLOGREP,
        '"SampleID"\t"Haplogroup"\n"kit"\t""\n',
    ],
)
def test_mt_haplogroup_without_a_haplogroup_names_the_reference(
    tmp_path, monkeypatch, result
):
    # Haplogrep writes a header alone when it gets no mtDNA variants, as when
    # the alignment was called against a reference of another build.
    # Without --ref, as the GUI's ancestry page calls it with a library set up
    # that doesn't hold this sample's reference: the FASTA beside the BAM is used.
    from wgsextract_cli.core.config import settings

    (tmp_path / "library").mkdir()
    monkeypatch.setitem(settings, "reference_library", str(tmp_path / "library"))
    bam, _ref = _mito_bam(tmp_path, 16_569)
    with pytest.raises(WGSExtractError, match=r"no mtDNA variants.*ref\.fa"):
        run_wgsextract(
            "lineage", "mt", "--input", bam,
            "--haplogrep-path", _haplogrep(tmp_path, result),
        )  # fmt: skip
    call = _haplogrep_call(tmp_path)
    assert [r[:2] for r in call["records"]] == [["chrM", "150"]]


def test_mt_haplogroup_calling_failure_stops_before_haplogrep(tmp_path):
    bam, ref = _mito_bam(tmp_path, 16_569)
    Path(f"{bam}.bai").unlink()  # mpileup -r needs the index
    with pytest.raises(WGSExtractError, match="mpileup"):
        run_wgsextract(
            "lineage", "mt", "--input", bam, "--ref", str(ref),
            "--haplogrep-path", _haplogrep(tmp_path),
        )  # fmt: skip
    assert not (tmp_path / "calls.jsonl").exists()


# --- Haplogrep 3 and haplocheck (#361) ---------------------------------------

needs_haplogrep3 = needs_tools("haplogrep3", "java")


def _mt_vcf(path: Path, body: str, af: bool = False) -> str:
    meta = '##FORMAT=<ID=AF,Number=1,Type=Float,Description="level">\n' if af else ""
    return _vcf(path, {"chrM": 16_569}, body, meta)


def _classify(vcf: str, outdir: Path, **params):
    from wgsextract_cli import api

    return api.lineage.mt(api.LineageMtParams(input=Path(vcf), outdir=outdir, **params))


def test_1052_mt_tree_needs_download_consent_then_runs_offline(
    tmp_path, mini_tree, blocked_network, monkeypatch
):
    from wgsextract_cli.core.config import settings

    monkeypatch.setitem(settings, "allow_reference_downloads", False)
    vcf = _mt_vcf(tmp_path / "fake.vcf.gz", mini_tree.vcf_body([100, 200, 300]))
    options = {"haplogrep_path": _haplogrep(tmp_path)}
    with pytest.raises(CommandFailed) as refused:
        _classify(vcf, tmp_path / "out", **options)
    assert refused.value.exit_code == 3
    assert "Haplogrep tree" in str(refused.value)
    assert "--download" in str(refused.value)
    assert not mini_tree.downloads
    assert _classify(vcf, tmp_path / "out", download=True, **options).exit_code == 0
    assert _classify(vcf, tmp_path / "out", **options).exit_code == 0
    assert len(mini_tree.downloads) == 2  # the default and YFull trees, once
    assert not blocked_network


@needs_haplogrep3
def test_haplogrep3_classifies_with_the_chosen_tree(tmp_path, mini_tree):
    vcf = _mt_vcf(tmp_path / "kit.vcf.gz", mini_tree.vcf_body([100, 200, 300]))
    for tree in (None, "mitotree-rcrs"):
        result = _classify(vcf, tmp_path / str(tree), tree=tree)
        assert result.metrics["haplogroup"] == "A1"
        assert result.details["tree"]["id"] == (tree or "phylotree-fu-rcrs")
        assert result.details["haplogrep_version"] == "3.2.2"
    _classify(vcf, tmp_path / "again")
    assert len(mini_tree.downloads) == 3  # each tree once, then reused


@needs_htslib
@pytest.mark.parametrize(
    ("tree", "expected"),
    [
        (None, ["phylotree-fu-rcrs", "yfull-mtree-rcrs"]),
        ("mitotree-rcrs", ["mitotree-rcrs", "yfull-mtree-rcrs"]),
        ("yfull-mtree-rcrs", ["yfull-mtree-rcrs"]),
        (
            "yfull-mtree-rcrs, phylotree-fu-rcrs",
            ["phylotree-fu-rcrs", "yfull-mtree-rcrs"],
        ),
        (
            "yfull-mtree-rcrs,mitotree-rcrs",
            ["yfull-mtree-rcrs", "mitotree-rcrs"],
        ),
    ],
)
def test_2768_every_mt_run_calls_the_yfull_tree_once(
    tmp_path, mini_tree, tree, expected
):
    vcf = _mt_vcf(tmp_path / "kit.vcf.gz", mini_tree.vcf_body([100, 200, 300]))
    tool = _haplogrep(tmp_path)
    result = _classify(vcf, tmp_path / "out", tree=tree, haplogrep_path=tool)
    assert [_called_tree(c) for c in _calls(tmp_path)] == expected
    assert [c["id"] for c in result.details["tree_calls"]] == expected
    assert result.details["tree"]["id"] == expected[0]


def test_mt_haplogroup_refuses_haplogrep_2(tmp_path):
    """#361: Haplogrep 2 takes other arguments and an older tree."""
    old = _fake_tool(tmp_path / "haplogrep.py", 'print("HaploGrep 2.4.0")\n')
    vcf = _vcf(tmp_path / "kit.vcf.gz", _HG38, _KIT_BODY)
    with pytest.raises(WGSExtractError, match="not Haplogrep 3"):
        run_wgsextract(
            "lineage", "mt", "--input", vcf, "--haplogrep-path", old,
        )  # fmt: skip


def test_banner_version_reprobes_opaque_wrapper_when_target_changes(tmp_path):
    """An unchanged wrapper launcher whose delegated target changes must be
    probed freshly on every run rather than reusing a cached banner."""
    target = tmp_path / "target_version.txt"
    target.write_text("Haplogrep 3 3.2.2\n", encoding="utf-8")
    expected_tsv = _HAPLOGREP + '"kit"\t"1-16569"\t"H1c"\t"1"\t"0.93"\n'
    wrapper = _fake_tool(
        tmp_path / "wrapper_haplogrep.py",
        f"""\
        if not argv:
            sys.exit(print(Path({str(target)!r}).read_text(encoding="utf-8").strip()))
        Path(argv[argv.index("--out") + 1]).write_text(
            {expected_tsv!r},
            encoding="utf-8",
        )
        """,
    )
    wrapper_stat = Path(wrapper).stat()
    vcf = _vcf(tmp_path / "kit.vcf.gz", _HG38, _KIT_BODY)
    first = _classify(vcf, tmp_path / "out1", haplogrep_path=wrapper)
    assert first.details["haplogrep_version"] == "3.2.2"

    # Mutate only the delegated target; the wrapper file itself is untouched.
    target.write_text("Haplogrep 3 3.2.9\n", encoding="utf-8")
    assert Path(wrapper).stat().st_mtime_ns == wrapper_stat.st_mtime_ns
    second = _classify(vcf, tmp_path / "out2", haplogrep_path=wrapper)
    assert second.details["haplogrep_version"] == "3.2.9"


def test_a_modified_tree_is_downloaded_again(tmp_path, mini_tree):
    vcf = _vcf(tmp_path / "kit.vcf.gz", _HG38, _KIT_BODY)
    library = tmp_path / "library"
    library.mkdir()
    argv = ["lineage", "mt", "--input", vcf, "--ref", str(library)]
    run_wgsextract(*argv, "--haplogrep-path", _haplogrep(tmp_path))
    tree_xml = next(library.glob("haplogrep3/trees/phylotree-fu-rcrs/*/tree.xml"))
    original = tree_xml.read_bytes()
    tree_xml.write_text("<phylotree/>", encoding="utf-8")
    run_wgsextract(*argv, "--haplogrep-path", _haplogrep(tmp_path))
    assert tree_xml.read_bytes() == original
    assert len(mini_tree.downloads) == 3  # only the modified tree again


@needs_haplogrep3
@needs_tools("haplocheck")
def test_contamination_check_reports_haplocheck_status(tmp_path, mini_tree):
    body = "".join(
        line.replace("\tGT\t1", "\tGT:AF\t1:1.0")
        for line in mini_tree.vcf_body([100, 200, 300]).splitlines(True)
    )
    vcf = _mt_vcf(tmp_path / "kit.vcf.gz", body, af=True)
    result = _classify(vcf, tmp_path / "o", contamination=True)
    assert result.metrics["mt_contamination"] == "ND"
    roles = {Path(o.path).name: o.role for o in result.outputs}
    expected = {
        "haplogrep_results.txt": "haplogroup_report",
        "haplocheck_contamination.txt": "contamination_report",
        "haplocheck_contamination.raw.txt": "contamination_details",
    }
    warned = {w.code for w in result.warnings}
    # haplocheck 1.3.3 can't load its HTML template on Windows (PR #436 CI).
    if sys.platform == "win32":
        assert "haplocheck_no_html" in warned
    else:
        expected["haplocheck_contamination.html"] = "contamination_html"
        assert "haplocheck_no_html" not in warned
    assert roles == expected
    written = sorted(p.name for p in (tmp_path / "o").iterdir())
    assert written == sorted([*roles, "manifests"])
    assert (
        tmp_path / "o" / "manifests" / "haplogrep_results.txt.manifest.json"
    ).is_file()


@needs_haplogrep3
@needs_tools("haplocheck")
def test_contamination_check_detects_a_mixture(tmp_path):
    # Issue #361: mutserve's calls on NA12878 chrM reads with 5% of HG01112's.
    body = (Path(__file__).parent / "fixtures" / "mt_mixture_5pct.tsv").read_text(encoding="utf-8")  # fmt: skip
    vcf = _mt_vcf(tmp_path / "mix.vcf.gz", body, af=True)
    result = _classify(vcf, tmp_path / "o", contamination=True)
    assert result.metrics["mt_contamination"] == "YES"
    assert result.metrics["mt_contamination_level"] == pytest.approx(0.05, abs=0.01)
    (warning,) = (w for w in result.warnings if w.code == "mt_contamination")
    assert warning.details["major_haplogroup"].startswith("H13")
    assert warning.details["minor_haplogroup"].startswith("A2")


def test_contamination_check_refuses_reads_of_several_samples(tmp_path):
    two, ref = _mito_bam(tmp_path, 16_569, read_groups=("mother", "child"))
    with pytest.raises(WGSExtractError, match="single-sample.*child, mother"):
        run_wgsextract(
            "lineage", "mt", "--input", two, "--ref", str(ref),
            "--contamination", "--haplogrep-path", _haplogrep(tmp_path),
            "--haplocheck-path", _haplogrep(tmp_path),
        )  # fmt: skip


def test_relative_tool_paths_survive_the_temporary_working_directory(
    tmp_path, monkeypatch
):
    vcf = _vcf(tmp_path / "kit.vcf.gz", _HG38, _KIT_BODY)
    _haplogrep(tmp_path, in_process=False)
    monkeypatch.chdir(tmp_path)
    result = _classify(vcf, tmp_path, haplogrep_path="haplogrep.py")
    assert result.metrics["haplogroup"] == "H1c"
    # The override that ran is the version recorded, not one found by name.
    assert result.provenance.tools["haplogrep3"] == "3.2.2"


def test_contamination_check_needs_heteroplasmy_levels(tmp_path):
    vcf = _vcf(tmp_path / "kit.vcf.gz", _HG38, _KIT_BODY)
    with pytest.raises(WGSExtractError, match="heteroplasmy levels"):
        run_wgsextract(
            "lineage", "mt", "--input", vcf, "--contamination",
            "--haplogrep-path", _haplogrep(tmp_path),
            "--haplocheck-path", _haplogrep(tmp_path),
        )  # fmt: skip


@needs_haplogrep3
@needs_tools("haplocheck")
def test_contamination_check_on_a_bam_calls_heteroplasmies(tmp_path, mini_tree):
    bam, ref = _mito_bam(tmp_path, 16_569)
    from wgsextract_cli import api

    result = api.lineage.mt(
        api.LineageMtParams(
            input=Path(bam), ref=ref, outdir=tmp_path / "o", contamination=True
        )
    )
    # Too few variants to judge; mutserve called the 12-read homoplasmy at 150.
    assert result.metrics["mt_contamination"] == "ND"
    (row,) = csv.DictReader(
        (tmp_path / "o" / "haplocheck_contamination.raw.txt").open(encoding="utf-8"), delimiter="\t"
    )  # fmt: skip
    assert row["Sample Coverage"] == "12" and row["Overall Homoplasmies"] == "1"


@needs_haplogrep3
@needs_tools("haplocheck")
def test_contamination_check_maps_chm13_heteroplasmies_onto_rcrs_832(
    tmp_path, mini_tree
):
    """#832: haplocheck reads rCRS positions too, so mutserve's CHM13 calls are
    mapped, and 10208C, where the sample matches CHM13, is added."""
    chm13 = pinned_sequences()[1]
    ref = write_fasta(tmp_path / "ref.fa", {"chrM": chm13})
    reads = _reads("chrM", chm13, 12, start=150, snp=173, alt="G")
    reads += _reads("chrM", chm13, 12, start=9600)
    bam = sam_to_bam([f"@SQ\tSN:chrM\tLN:{len(chm13)}", *reads], tmp_path / "k.bam")
    result = _classify(bam, tmp_path / "o", ref=ref, contamination=True)
    assert result.metrics["mt_contamination"] == "ND"
    (row,) = csv.DictReader(
        (tmp_path / "o" / "haplocheck_contamination.raw.txt").open(encoding="utf-8"), delimiter="\t"
    )  # fmt: skip
    assert row["Overall Homoplasmies"] == "2"  # 750G and 10208C
    # #1175: the kept mutserve evidence stays in CHM13 positions, and says so.
    kept = result.details["heteroplasmy"]["mt_reference"]
    assert (kept["origin"], kept["coordinates"]) == (CHM13_CHRM, "CHM13v2.0 chrM")


@needs_haplogrep3
@needs_tools("haplocheck")
def test_contamination_check_refuses_a_third_allele_mixture_at_10208_832(
    tmp_path, mini_tree
):
    """PR #927 review: mutserve's CHM13 9631 C>A at 10% became rCRS 10208
    T>A at 10%, so haplocheck read 90% T where the sample has 90% C."""
    chm13 = pinned_sequences()[1]
    ref = write_fasta(tmp_path / "ref.fa", {"chrM": chm13})
    reads = _reads("chrM", chm13, 90, start=9600)
    mixed = _reads("chrM", chm13, 10, start=9600, snp=9630, alt="A")
    reads += [read.replace("chrM_", "mixed_", 1) for read in mixed]
    # mutserve calls a heteroplasmy only when both strands carry it.
    reads = [
        r.replace("\t0\t", "\t16\t", 1) if i % 2 else r for i, r in enumerate(reads)
    ]
    bam = sam_to_bam([f"@SQ\tSN:chrM\tLN:{len(chm13)}", *reads], tmp_path / "k.bam")
    with pytest.raises(CommandFailed, match=r"mixture of C and A.*rCRS has T"):
        _classify(bam, tmp_path / "o", ref=ref, contamination=True)
    assert not (tmp_path / "o" / "haplocheck_contamination.raw.txt").exists()


def test_lineage_mt_multi_tree_reuses_vcf_and_fails_on_secondary_error(
    tmp_path, monkeypatch
):
    """Multi-tree ``lineage mt`` prepares one input VCF, classifies every
    selected tree, and fails if a secondary tree classification fails."""
    import subprocess

    from wgsextract_cli.api._specs.lineage import LineageMtParams
    from wgsextract_cli.commands import lineage as lineage_cmd
    from wgsextract_cli.core import execution_context, haplogrep_trees
    from wgsextract_cli.core.errors import WGSExtractError
    from wgsextract_cli.core.results import CommandResult

    vcf = tmp_path / "mt.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "##contig=<ID=chrM,length=16569>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chrM\t263\t.\tA\tG\t99\tPASS\t.\tGT\t1\n",
        encoding="utf-8",
    )
    tree_files: dict[str, haplogrep_trees.HaplogrepTree] = {}
    for tid, ver, name in (
        ("phylotree-fu-rcrs", "1.2", "PhyloTree 17 FU"),
        ("mitotree-rcrs", "1.0.0", "FamilyTreeDNA Mitotree"),
        ("yfull-mtree-rcrs", "1.0", "YFull MTree"),
    ):
        tpath = tmp_path / "trees" / tid / "tree.yaml"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text("id: test\n", encoding="utf-8")
        tree_files[tid] = haplogrep_trees.HaplogrepTree(tid, ver, name, tpath)

    monkeypatch.setattr(
        haplogrep_trees,
        "ensure_tree",
        lambda tid, library=None: tree_files[tid],
    )
    fake_haplogrep = tmp_path / "haplogrep3"
    fake_haplogrep.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_haplogrep.chmod(0o755)
    monkeypatch.setattr(lineage_cmd, "verify_dependencies", lambda tools: None)
    monkeypatch.setattr(lineage_cmd, "log_dependency_info", lambda tools: None)

    classify_inputs: list[str] = []
    classify_trees: list[str] = []
    fail_second = False
    real_run_command = lineage_cmd.run_command

    def fake_run_tool(cmd, *args, **kwargs):
        if cmd and Path(cmd[0]).name == "haplogrep3":
            if "classify" not in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="Haplogrep 3 3.2.1\n", stderr=""
                )
            inp = cmd[cmd.index("--in") + 1]
            out = Path(cmd[cmd.index("--out") + 1])
            tree_arg = cmd[cmd.index("--tree") + 1]
            classify_inputs.append(inp)
            classify_trees.append(tree_arg)
            if fail_second and len(classify_trees) > 1:
                raise WGSExtractError("secondary haplogrep failed")
            hg = "H1a" if tree_arg.startswith("phylotree-fu-rcrs") else "H1a1"
            out.write_text(
                '"SampleID"\t"Haplogroup"\t"Rank"\t"Quality"\t"Range"\n'
                f'"S1"\t"{hg}"\t1\t0.9800\t"1-16569"\n',
                encoding="utf-8",
            )
            return None
        return real_run_command(cmd, *args, **kwargs)

    monkeypatch.setattr(lineage_cmd, "run_command", fake_run_tool)

    result = CommandResult(command="lineage mt")
    with execution_context.bound(result=result, json_mode=True):
        lineage_cmd.run_mt_haplogroup(
            LineageMtParams(
                input=vcf,
                outdir=tmp_path / "out_ok",
                tree="phylotree-fu-rcrs,mitotree-rcrs",
                haplogrep_path=fake_haplogrep,
            )
        )
    assert len(classify_inputs) == 3
    assert len(set(classify_inputs)) == 1
    assert [c["id"] for c in result.details["tree_calls"]] == [
        "phylotree-fu-rcrs",
        "mitotree-rcrs",
        "yfull-mtree-rcrs",
    ]
    assert [c["haplogroup"] for c in result.details["tree_calls"]] == [
        "H1a",
        "H1a1",
        "H1a1",
    ]

    # Secondary failure must fail the run rather than report success.
    classify_inputs.clear()
    classify_trees.clear()
    fail_second = True
    result_fail = CommandResult(command="lineage mt")
    with (
        execution_context.bound(result=result_fail, json_mode=True),
        pytest.raises(WGSExtractError, match="secondary haplogrep failed"),
    ):
        lineage_cmd.run_mt_haplogroup(
            LineageMtParams(
                input=vcf,
                outdir=tmp_path / "out_fail",
                tree="phylotree-fu-rcrs,mitotree-rcrs",
                haplogrep_path=fake_haplogrep,
            )
        )
