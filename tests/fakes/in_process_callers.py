"""In-process execution for non-DeepVariant caller fakes and genotyping stand-ins.

Intercepts only test stand-in scripts at ``ProcessRegistry.spawn`` so every
production ``run_command``/``popen``/``run_captured`` code path (stop
checkpoints, provenance recording, live status steps, ``ToolExecutionError``
formatting, and real htslib/bcftools/samtools pipelines) runs unchanged.
"""

from __future__ import annotations

import ast
import csv
import functools
import gzip
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import traceback
import zlib
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from wgsextract_cli.core import process_registry, vcf_alleles

try:
    import pysam as _pysam
except ImportError:
    _pysam = None

_REAL_SPAWN = process_registry.ProcessRegistry.spawn
_REAL_POPEN = subprocess.Popen
_REAL_RUN = subprocess.run

_FILE_SHA256_CACHE: dict[tuple[str, int, int], bytes] = {}
_MPILEUP_CALL_CACHE: dict[tuple[bytes, bytes, str, str], bytes] = {}
_DEPTH_CACHE: dict[tuple[bytes, str], str] = {}
_IDXSTATS_CACHE: dict[bytes, list[str]] = {}
_SAMTOOLS_HEADER_CACHE: dict[tuple[bytes, bytes, bool], tuple[str, str]] = {}
_BGZIP = shutil.which("bgzip") or "bgzip"
_TABIX = shutil.which("tabix") or "tabix"
_BCFTOOLS = shutil.which("bcftools") or "bcftools"
_SAMTOOLS = shutil.which("samtools") or "samtools"
_BGZIP_RESOLVED = Path(_BGZIP).resolve() if shutil.which("bgzip") else None
_SAMTOOLS_RESOLVED = Path(_SAMTOOLS).resolve() if shutil.which("samtools") else None
_BGZF_EOF = (
    b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
    b"\x1b\x00\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
)
_BGZF_MAX_BLOCK = 65_280


class _ScriptExit(BaseException):
    def __init__(self, code: object = 0) -> None:
        super().__init__(code)
        self.code = code


class _CompletedProcess:
    """Minimal Popen-compatible result for synchronous in-process fakes."""

    def __init__(
        self,
        args: list[str],
        returncode: int,
        stdout: Any,
        stderr: Any,
        *,
        stdout_data: str | bytes | None = None,
        stderr_data: str | bytes | None = None,
    ) -> None:
        self.args = args
        self.pid = 0
        self.returncode: int | None = returncode
        self.stdin: Any = None
        self.stdout = stdout
        self.stderr = stderr
        self._stdout_data = stdout_data
        self._stderr_data = stderr_data

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: Any, **_kwargs: Any) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        assert self.returncode is not None
        return self.returncode

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        del input, timeout
        return self._stdout_data, self._stderr_data

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        offset += os.write(fd, view[offset:])


def _deliver_stream(
    target: Any, content: str, *, text: bool, default_fd: int | None = None
) -> tuple[Any, str | bytes | None]:
    if target == subprocess.PIPE:
        data: str | bytes = content if text else content.encode("utf-8")
        stream: Any = io.StringIO(content) if text else io.BytesIO(content.encode())
        return stream, data
    if target == subprocess.DEVNULL:
        return None, None
    if target is None:
        if content and default_fd is not None:
            with suppress(OSError):
                _write_all_fd(default_fd, content.encode("utf-8"))
        return None, None
    raw = content.encode("utf-8")
    if isinstance(target, int):
        if not raw:
            return None, None
        if len(raw) <= 32_768:
            with suppress(OSError):
                _write_all_fd(target, raw)
            return None, None
        duped = os.dup(target)

        def _drain() -> None:
            try:
                _write_all_fd(duped, raw)
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    os.close(duped)

        threading.Thread(target=_drain, daemon=True).start()
        return None, None
    if hasattr(target, "write"):
        is_text = isinstance(target, io.TextIOBase) or (
            text and "b" not in getattr(target, "mode", "")
        )
        with suppress(OSError):
            target.write(content if is_text else raw)
            if hasattr(target, "flush"):
                target.flush()
    return None, None


def _build_process(
    cmd: list[str],
    returncode: int,
    stdout_text: str,
    stderr_text: str,
    kwargs: Mapping[str, Any],
) -> _CompletedProcess:
    text = bool(kwargs.get("text") or kwargs.get("encoding"))
    stdout_target = kwargs.get("stdout")
    stderr_target = kwargs.get("stderr")
    if stderr_target == subprocess.STDOUT:
        stdout_text += stderr_text
        stderr_text = ""
        stderr_target = None
    out_stream, out_data = _deliver_stream(
        stdout_target, stdout_text, text=text, default_fd=1
    )
    err_stream, err_data = _deliver_stream(
        stderr_target, stderr_text, text=text, default_fd=2
    )
    return _CompletedProcess(
        cmd,
        returncode,
        out_stream,
        err_stream,
        stdout_data=out_data,
        stderr_data=err_data,
    )


def _file_sha256(path: str | Path) -> bytes:
    resolved = str(Path(path).resolve())
    st = os.stat(resolved)
    key = (resolved, st.st_mtime_ns, st.st_size)
    cached = _FILE_SHA256_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256(Path(resolved).read_bytes()).digest()
    _FILE_SHA256_CACHE[key] = digest
    return digest


def _write_bgzip(text: str, output: str | Path) -> None:
    if _pysam is not None:
        with _pysam.BGZFile(str(output), "wb") as sink:
            sink.write(text.encode("utf-8"))
        return
    with open(output, "wb") as sink:
        _REAL_RUN(
            [_BGZIP, "-c"],
            input=text.encode("utf-8"),
            stdout=sink,
            stderr=subprocess.PIPE,
            check=True,
        )


def _bgzip_and_index(text: str, output: str | Path) -> None:
    _write_bgzip(text, output)
    if _pysam is not None:
        _pysam.tabix_index(str(output), preset="vcf", force=True)
        return
    _REAL_RUN(
        [_TABIX, "-f", "-p", "vcf", str(output)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=True,
    )


def _read_fasta_sequences(ref: str) -> dict[str, str]:
    opener = gzip.open if ref.endswith(".gz") else open
    sequences: dict[str, list[str]] = {}
    name: str | None = None
    with opener(ref, "rt", encoding="utf-8") as source:
        for line in source:
            if line.startswith(">"):
                name = line[1:].split()[0]
                sequences[name] = []
            elif name is not None:
                sequences[name].append(line.strip())
    return {k: "".join(v) for k, v in sequences.items()}


_WHOLE_BAM_SLICE_MAX_BYTES = 512 * 1024
_WHOLE_BAM_PARSED_CACHE: dict[
    tuple[bytes, bytes, str], tuple[str, list[tuple[str, int, str]], bool]
] = {}


def _parse_region_intervals(
    region_args: list[str], ref: str
) -> dict[str, list[tuple[int, int]]] | None:
    """Parse ``-r`` / ``-R`` region args into 1-based inclusive spans per contig."""
    if len(region_args) != 2 or region_args[0] not in ("-r", "-R"):
        return None
    fai = Path(f"{ref}.fai")
    if not fai.is_file():
        return None
    lengths: dict[str, int] = {}
    for line in fai.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            lengths[parts[0]] = int(parts[1])
    spans: dict[str, list[tuple[int, int]]] = {}
    if region_args[0] == "-R":
        bed_path = Path(region_args[1])
        if not bed_path.is_file():
            return None
        for raw in bed_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) < 3:
                return None
            chrom = fields[0]
            if chrom not in lengths:
                return None
            start = int(fields[1]) + 1
            end = int(fields[2])
            if start < 1 or end < start or end > lengths[chrom]:
                return None
            spans.setdefault(chrom, []).append((start, end))
    else:
        for item in region_args[1].split(","):
            if not item:
                continue
            chrom, sep, coord = item.rpartition(":") if ":" in item else (item, "", "")
            if chrom not in lengths:
                return None
            if not sep:
                start, end = 1, lengths[chrom]
            else:
                lo_s, dash, hi_s = coord.partition("-")
                if not lo_s.isdigit():
                    return None
                start = int(lo_s)
                end = int(hi_s) if hi_s else (lengths[chrom] if dash else start)
            if start < 1 or end < start or end > lengths[chrom]:
                return None
            spans.setdefault(chrom, []).append((start, end))
    return spans


def _parse_whole_bam_vcf(
    vcf_bytes: bytes,
) -> tuple[str, list[tuple[str, int, str]], bool]:
    """Parse a BGZF VCF into (header, records, slice_safe).

    ``slice_safe`` is True only when every record is a pure SNP with DP < 200,
    where ``bcftools mpileup`` is strictly column-independent (no indels
    spanning boundaries and no >255x subsampling PRNG coupling).
    """
    header_lines: list[str] = []
    records: list[tuple[str, int, str]] = []
    slice_safe = True
    text = gzip.decompress(vcf_bytes).decode("utf-8", errors="replace")
    for line in text.splitlines(keepends=True):
        if line.startswith("#"):
            header_lines.append(line)
            continue
        fields = line.split("\t", 8)
        if len(fields) < 8:
            slice_safe = False
            break
        chrom, pos_s, ref_a, alt_a, info = (
            fields[0],
            fields[1],
            fields[3],
            fields[4],
            fields[7],
        )
        if len(ref_a) != 1 or any(len(a) != 1 for a in alt_a.split(",")):
            slice_safe = False
        for tag in info.split(";"):
            if tag.startswith("DP="):
                try:
                    if int(tag[3:]) >= 200:
                        slice_safe = False
                except ValueError:
                    slice_safe = False
        records.append((chrom, int(pos_s), line))
    return "".join(header_lines), records, slice_safe


def _bgzf_bytes(text: str) -> bytes:
    raw = text.encode("utf-8")
    out = bytearray()
    for offset in range(0, len(raw), _BGZF_MAX_BLOCK):
        chunk = raw[offset : offset + _BGZF_MAX_BLOCK]
        comp = zlib.compressobj(
            zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -zlib.MAX_WBITS
        )
        deflated = comp.compress(chunk) + comp.flush()
        bsize = 18 + len(deflated) + 8 - 1
        out += (
            b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
            + struct.pack("<H", bsize)
            + deflated
            + struct.pack("<II", zlib.crc32(chunk) & 0xFFFFFFFF, len(chunk))
        )
    out += _BGZF_EOF
    return bytes(out)


def _cached_mpileup_call(
    bcftools: str,
    alignment: str,
    ref: str,
    region_args: list[str],
    regions_key: str,
    ploidy: str,
) -> bytes:
    align_sha = _file_sha256(alignment)
    ref_sha = _file_sha256(ref)
    key = (align_sha, ref_sha, regions_key, ploidy)
    cached = _MPILEUP_CALL_CACHE.get(key)
    if cached is not None:
        return cached
    if (
        region_args
        and alignment.lower().endswith(".bam")
        and os.path.getsize(alignment) <= _WHOLE_BAM_SLICE_MAX_BYTES
    ):
        spans = _parse_region_intervals(region_args, ref)
        if spans is not None:
            whole_key = (align_sha, ref_sha, ploidy)
            parsed = _WHOLE_BAM_PARSED_CACHE.get(whole_key)
            if parsed is None:
                whole_bytes = _cached_mpileup_call(
                    bcftools, alignment, ref, [], "", ploidy
                )
                parsed = _parse_whole_bam_vcf(whole_bytes)
                _WHOLE_BAM_PARSED_CACHE[whole_key] = parsed
            header, records, slice_safe = parsed
            if slice_safe:
                kept = [
                    line
                    for chrom, pos, line in records
                    if any(start <= pos <= end for start, end in spans.get(chrom, ()))
                ]
                sliced = _bgzf_bytes(header + "".join(kept))
                _MPILEUP_CALL_CACHE[key] = sliced
                return sliced
    mpileup = _REAL_POPEN(
        [bcftools, "mpileup", "-f", ref, *region_args, "-Ou", alignment],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert mpileup.stdout is not None
    try:
        call = _REAL_RUN(
            [bcftools, "call", "--ploidy", ploidy, "-mv", "-Oz"],
            stdin=mpileup.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    finally:
        mpileup.stdout.close()
    if mpileup.wait() or call.returncode:
        raise RuntimeError(call.stderr.decode("utf-8", errors="replace"))
    _MPILEUP_CALL_CACHE[key] = call.stdout
    return call.stdout


def _cached_depth(samtools: str, alignment: str, bed_path: str) -> str:
    bed_text = Path(bed_path).read_text(encoding="utf-8")
    key = (_file_sha256(alignment), bed_text)
    cached = _DEPTH_CACHE.get(key)
    if cached is not None:
        return cached
    out = _REAL_RUN(
        [samtools, "depth", "-aa", "-b", bed_path, alignment],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    _DEPTH_CACHE[key] = out
    return out


def _cached_idxstats(samtools: str, alignment: str) -> list[str]:
    key = _file_sha256(alignment)
    cached = _IDXSTATS_CACHE.get(key)
    if cached is not None:
        return cached
    lines = _REAL_RUN(
        [samtools, "idxstats", alignment],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    _IDXSTATS_CACHE[key] = lines
    return lines


def _regions_bed(regions: list[str], ref: str, path: str) -> None:
    lengths = dict(
        line.split("\t")[:2]
        for line in Path(ref + ".fai").read_text(encoding="utf-8").splitlines()
    )
    with open(path, "w", encoding="utf-8", newline="\n") as bed:
        for item in regions:
            if "\t" in item:
                bed.write(item + "\n")
                continue
            contig, _, span = item.rpartition(":") if ":" in item else (item, "", "")
            first, _, last = span.partition("-")
            bed.write(
                f"{contig}\t{int(first) - 1 if first else 0}\t"
                f"{last or lengths[contig]}\n"
            )


def _pad_bed(bed: str, ref: str, padding: int) -> None:
    lengths = dict(
        line.split("\t")[:2]
        for line in Path(ref + ".fai").read_text(encoding="utf-8").splitlines()
    )
    padded: list[str] = []
    for line in Path(bed).read_text(encoding="utf-8").splitlines():
        contig, first, last = line.split("\t")[:3]
        padded.append(
            f"{contig}\t{max(0, int(first) - padding)}\t"
            f"{min(int(lengths[contig]), int(last) + padding)}\n"
        )
    Path(bed).write_text("".join(padded), encoding="utf-8", newline="\n")


def _write_caller_gvcf(
    vcf_path: str,
    reads: str,
    ref: str,
    out: str,
    bed: str,
    bands: list[int],
    haploid: bool,
    samtools: str,
    missed: set[tuple[str, int]] | None = None,
) -> None:
    missed = missed or set()
    sequence = _read_fasta_sequences(ref)
    contig_order = {name: i for i, name in enumerate(sequence)}
    depth = _cached_depth(samtools, reads, bed)
    header: list[str] = []
    records: list[str] = []
    with gzip.open(vcf_path, "rt", encoding="utf-8") as source:
        for raw in source:
            line = raw.rstrip("\n")
            if line.startswith("#"):
                header.append(line)
            elif line:
                records.append(line)
    called = {
        (parts[0], int(parts[1]) + i)
        for r in records
        for parts in [r.split("\t")]
        for i in range(len(parts[3]))
    }
    genotype = "0" if haploid else "0/0"
    blocks: list[list[Any]] = []
    for line in depth.splitlines():
        chrom, pos_s, here_s = line.split("\t")
        pos, here = int(pos_s), int(here_s)
        if (chrom, pos) in called:
            continue
        gq = 99 if here >= 10 else 15 if here else 0
        band: int | None = max((b for b in bands if b <= gq), default=0)
        if (chrom, pos) in missed:
            gq, band = 0, None
        last = blocks[-1] if blocks else None
        if (
            last
            and last[0] == chrom
            and last[2] == pos - 1
            and last[5] == band
            and band is not None
        ):
            last[2] = pos
            if here < last[3]:
                last[3] = here
            if gq < last[4]:
                last[4] = gq
        else:
            blocks.append([chrom, pos, pos, here, gq, band])
    rows = [
        (
            contig_order.get(c, len(contig_order)),
            a,
            1,
            f"{c}\t{a}\t.\t{sequence[c][a - 1]}\t<NON_REF>\t.\t.\tEND={b}\t"
            f"GT:DP:GQ:MIN_DP\t{genotype if band is not None else './.'}:{d}:{gq}:{d}",
        )
        for c, a, b, d, gq, band in blocks
    ]
    variants = []
    for record in records:
        fields = record.split("\t")
        fields[4] += ",<NON_REF>"
        variants.append(
            (
                contig_order.get(fields[0], len(contig_order)),
                int(fields[1]),
                0,
                "\t".join(fields),
            )
        )
    all_rows = [item[3] for item in sorted(variants + rows)]
    extra = [
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">',
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">',
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="GQ">',
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum DP">',
        '##ALT=<ID=NON_REF,Description="Any other allele">',
    ]
    joined_header = "".join(header)
    extra = [e for e in extra if e.split(",")[0] + "," not in joined_header]
    text = "\n".join(header[:-1] + extra + header[-1:] + all_rows) + "\n"
    _bgzip_and_index(text, out)


# --- Individual fake stand-in handlers ---------------------------------------


def _run_fake_gatk(
    bindir: Path, args: list[str], *, bcftools: str, samtools: str
) -> tuple[int, str, str] | None:
    state_path = bindir / "gatk-state.json"
    if not state_path.is_file():
        return None
    state = json.loads(state_path.read_text(encoding="utf-8"))
    on_contig = state.get("on_contig") or {}
    if any(action != "slow" for action in on_contig.values()):
        return None
    if args[:1] == ["--version"]:
        ver = state.get("version", "4.6.2.0")
        return 0, f"The Genome Analysis Toolkit (GATK) v{ver}\n", ""
    parsed = args[2:] if args[:1] == ["--java-options"] else args
    if not parsed:
        return None
    tool, rest = parsed[0], parsed[1:]
    opts = dict(zip(rest[::2], rest[1::2], strict=False))
    with open(state["log"], "a", encoding="utf-8") as log:
        log.write(json.dumps(args) + "\n")
    if tool == "GenotypeGVCFs":
        kept: list[str] = []
        with gzip.open(opts["-V"], "rt", encoding="utf-8") as source:
            for raw in source:
                line = raw.rstrip("\n")
                if not line.startswith("#"):
                    fields = line.split("\t")
                    alts = [a for a in fields[4].split(",") if a != "<NON_REF>"]
                    if not alts:
                        continue
                    fields[4] = ",".join(alts)
                    line = "\t".join(fields)
                kept.append(line)
        _write_bgzip("\n".join(kept) + "\n", opts["-O"])
        return 0, "", ""

    def local(flag: str) -> str:
        value = opts[flag]
        if state.get("windows") and "/" in value:
            raise _ScriptExit(
                f"A USER ERROR has occurred: {flag} {value} is not a Windows path"
            )
        return value.replace("\\", "/") if os.sep == "/" else value

    try:
        ref, alignment, out, tmp = (local(f) for f in ("-R", "-I", "-O", "--tmp-dir"))
        l_path = local("-L") if "-L" in opts else None
    except _ScriptExit as exc:
        return 1, "", f"{exc.code}\n"
    stem = ref[: -len(".gz")] if ref.endswith(".gz") else ref
    if not os.path.isfile(stem.rsplit(".", 1)[0] + ".dict"):
        return (
            1,
            "",
            f"A USER ERROR has occurred: Fasta dict file for {ref} does not exist\n",
        )
    if not os.path.isdir(tmp):
        return 1, "", f"A USER ERROR has occurred: --tmp-dir {tmp} does not exist\n"
    if " " in tmp:
        return (
            1,
            "",
            "htsjdk.tribble.TribbleException: Unable to automatically instantiate codec\n",
        )
    if state.get("require_cram") and not alignment.endswith(".cram"):
        return 1, "", "This qualification requires direct CRAM input, not BAM staging\n"
    if alignment.endswith(".cram") and not state["reads_cram"]:
        return (
            1,
            "",
            "htsjdk.samtools.cram.CRAMException: CRAM version 3.1 is not supported\n",
        )
    intervals = Path(l_path).read_text(encoding="utf-8").split() if l_path else []
    if state["fail"]:
        return 1, "", f"A USER ERROR has occurred: {state['fail']}\n"
    for contig, action in on_contig.items():
        if action == "slow" and any(i.split(":")[0] == contig for i in intervals):
            time.sleep(0.05)
    if intervals:
        assert l_path is not None
        if l_path.endswith(".bed"):
            regions = ["-R", l_path]
            regions_key = "R:" + Path(l_path).read_text(encoding="utf-8")
        else:
            joined = ",".join(intervals)
            regions = ["-r", joined]
            regions_key = "r:" + joined
    else:
        regions, regions_key = [], ""
    gvcf = opts.get("-ERC") == "GVCF"
    calls = out + ".calls.vcf.gz" if gvcf else out
    try:
        vcf_bytes = _cached_mpileup_call(
            bcftools,
            alignment,
            ref,
            regions,
            regions_key,
            opts.get("--sample-ploidy", "2"),
        )
    except RuntimeError as exc:
        return 1, "", str(exc)
    Path(calls).write_bytes(vcf_bytes)
    if gvcf:
        bands = [
            int(v) for k, v in zip(rest[::2], rest[1::2], strict=False) if k == "-GQB"
        ] or list(range(1, 61))
        lines = (
            Path(local("-L")).read_text(encoding="utf-8").splitlines()
            if "-L" in opts
            else [
                line.split("\t")[0]
                for line in Path(ref + ".fai").read_text(encoding="utf-8").splitlines()
            ]
        )
        bed = out + ".regions.bed"
        _regions_bed([line for line in lines if line.strip()], ref, bed)
        if state.get("block_padding", 0):
            _pad_bed(bed, ref, int(state["block_padding"]))
        _write_caller_gvcf(
            calls,
            alignment,
            ref,
            out,
            bed,
            bands,
            opts.get("--sample-ploidy") == "1",
            samtools,
        )
        Path(calls).unlink(missing_ok=True)
        Path(bed).unlink(missing_ok=True)
    return 0, "", ""


def _parse_clair3_meta(script_text: str) -> dict[str, Any] | None:
    ver_match = re.search(r'print\("Clair3 v([^"]+)"\)', script_text)
    if not ver_match:
        return None
    version = ver_match.group(1)
    old_htslib = not version[:1].isdigit() or tuple(map(int, version.split("."))) < (
        2,
        0,
        5,
    )
    return {"version": version, "old_htslib": old_htslib}


def _run_fake_clair3(
    bindir: Path,
    args: list[str],
    meta: dict[str, Any],
    env: Mapping[str, str],
    stdin_spec: Any,
    *,
    bcftools: str,
    samtools: str,
) -> tuple[int, str, str]:
    if args in ([], ["-v"], ["--version"], ["-h"], ["--help"]):
        return 0, f"Clair3 v{meta['version']}\n", ""
    opts = dict(
        (arg[2:].split("=", 1) if "=" in arg else (arg[2:], "true")) for arg in args
    )
    with open(opts["bam_fn"], "rb") as reads_f:
        head = reads_f.read(6)
    stdin_closed = stdin_spec == subprocess.DEVNULL
    record = {
        "opts": opts,
        "cram_version": list(head[4:6]) if head[:4] == b"CRAM" else None,
        "bed": Path(opts["bed_fn"]).read_text(encoding="utf-8")
        if "bed_fn" in opts
        else None,
        "stdin_closed": stdin_closed,
        "pythonpath": env.get("PYTHONPATH"),
        "model": os.path.realpath(opts["model_path"]),
    }
    with (bindir / "clair3-runs.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(record) + "\n")
    if not record["stdin_closed"]:
        return 1, "", "parallel: stdin is still open\n"
    if opts.get("use_gpu") == "True" and not env.get("FAKE_GPUS"):
        return (
            1,
            "",
            "[ERROR] No GPU available, Please disabling --use_gpu for variant calling, exiting.\n",
        )
    mounts = [m for m in env.get("FAKE_MOUNTS", "").split(os.pathsep) if m]

    def visible(path: str) -> bool:
        return any(
            os.path.commonpath([os.path.realpath(path), os.path.realpath(m)])
            == os.path.realpath(m)
            for m in mounts
        )

    if record["pythonpath"]:
        return 1, "", "ImportError: Clair3's Python loaded modules from PYTHONPATH\n"
    for name in ("pileup.pt", "full_alignment.pt"):
        weights = os.path.join(opts["model_path"], name)
        if not os.path.isfile(weights) or (mounts and not visible(weights)):
            return 1, "", f"[ERROR] {name} not found in {opts['model_path']}\n"
    out = opts["output"]
    os.makedirs(out)
    stdout_lines: list[str] = []
    if any(
        any(c.isspace() for c in opts.get(name, ""))
        for name in ("bam_fn", "ref_fn", "model_path", "output", "bed_fn")
    ):
        return 0, "[WARNING] No contig intersection found, output header only\n", ""
    failure: dict[str, Any] = {
        "errors": [],
        "log": "log/1_call_var_bam_pileup.log",
        "stderr": "",
    }
    failure_path = bindir / "clair3-failure.json"
    cram_ver = record["cram_version"]
    if isinstance(cram_ver, list) and cram_ver >= [3, 1] and meta["old_htslib"]:
        failure["errors"] = [
            "[E::cram_next_slice] Failure to decode slice",
            "[ERROR] Failed to read alignment record (BAM/CRAM decode error).",
        ]
    elif failure_path.exists():
        failure = json.loads(failure_path.read_text(encoding="utf-8"))

    def report_failure() -> tuple[int, str, str]:
        step_log = Path(out) / failure["log"]
        step_log.parent.mkdir(parents=True, exist_ok=True)
        step_log.write_text(
            "Calling variants ...\n" + "\n".join(failure["errors"]) + "\n",
            encoding="utf-8",
        )
        return 8, "\n".join(failure["errors"]) + "\n", str(failure["stderr"])

    if failure["errors"] and not failure.get("after_vcf"):
        return report_failure()
    if "bed_fn" in opts:
        regions = ["-R", opts["bed_fn"]]
        regions_key = "R:" + Path(opts["bed_fn"]).read_text(encoding="utf-8")
    else:
        regions, regions_key = [], ""
    ploidy = "1" if "haploid_precise" in opts else "2"
    vcf_bytes = _cached_mpileup_call(
        bcftools, opts["bam_fn"], opts["ref_fn"], regions, regions_key, ploidy
    )
    missed: set[tuple[str, int]] = set()
    miss_indels = (bindir / "clair3-miss-indels").exists()
    header_lines: list[str] = []
    body_lines: list[str] = []
    with gzip.open(io.BytesIO(vcf_bytes), "rt", encoding="utf-8") as source:
        for raw in source:
            line = raw.rstrip("\n")
            if line.startswith("#"):
                header_lines.append(line)
            elif line:
                fields = line.split("\t")
                if miss_indels and (
                    len(fields[3]) != 1
                    or any(len(a) != 1 for a in fields[4].split(","))
                ):
                    missed.add((fields[0], int(fields[1])))
                    continue
                body_lines.append(line)
    # Add ##cmdline / ##reference and rename sample column in memory.
    extra_headers = [
        "##cmdline=run_clair3.py " + " ".join(args),
        "##reference=" + opts["ref_fn"],
    ]
    chrom_line = header_lines[-1].split("\t")
    if len(chrom_line) >= 10:
        chrom_line[9] = opts["sample_name"]
    final_header = header_lines[:-1] + extra_headers + ["\t".join(chrom_line)]
    merge_vcf = os.path.join(out, "merge_output.vcf.gz")
    _write_bgzip("\n".join(final_header + body_lines) + "\n", merge_vcf)
    if failure["errors"] and failure.get("after_vcf"):
        return report_failure()
    stats = _cached_idxstats(samtools, opts["bam_fn"])
    with_reads = {row.split("\t")[0] for row in stats if int(row.split("\t")[2])}
    wanted = (
        {
            line.split("\t")[0]
            for line in Path(opts["bed_fn"]).read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
        if "bed_fn" in opts
        else with_reads
    )
    if "gvcf" in opts and (bindir / "clair3-no-gvcf").exists():
        pass
    elif "gvcf" in opts and not (wanted & with_reads):
        stdout_lines.append(
            "[WARNING] No contig intersection found, output header only"
        )
    elif "gvcf" in opts:
        bed = os.path.join(out, "gvcf.bed")
        if "bed_fn" in opts:
            shutil.copyfile(opts["bed_fn"], bed)
        else:
            _regions_bed(
                [
                    line.split("\t")[0]
                    for line in Path(opts["ref_fn"] + ".fai")
                    .read_text(encoding="utf-8")
                    .splitlines()
                ],
                opts["ref_fn"],
                bed,
            )
        pad_file = bindir / "clair3-block-padding"
        if pad_file.exists():
            _pad_bed(bed, opts["ref_fn"], int(pad_file.read_text(encoding="utf-8")))
        _write_caller_gvcf(
            merge_vcf,
            opts["bam_fn"],
            opts["ref_fn"],
            os.path.join(out, "merge_output.gvcf.gz"),
            bed,
            list(range(0, 100, 5)),
            "haploid_precise" in opts,
            samtools,
            missed,
        )
    return 0, ("\n".join(stdout_lines) + "\n" if stdout_lines else ""), ""


def _parse_header_var(script_text: str, name: str) -> Any:
    match = re.search(rf"^{name}\s*=\s*(.+)$", script_text, re.MULTILINE)
    return ast.literal_eval(match.group(1)) if match else None


def _run_fake_nvidia_smi(script_text: str, args: list[str]) -> tuple[int, str, str]:
    gpus_path = _parse_header_var(script_text, "GPUS")
    if any(a.startswith("--query-gpu=") for a in args):
        gpus = json.loads(Path(gpus_path).read_text(encoding="utf-8"))
        if isinstance(gpus, str):
            return 1, "", gpus + "\n"
        if "--query-gpu=driver_version" in args:
            return 0, "\n".join("550.54.14" for _ in gpus) + "\n", ""
        lines = []
        for i, g in enumerate(gpus):
            if g is None:
                lines.append(f"{i}, NVIDIA GB10, [N/A], [N/A]")
            else:
                lines.append(
                    f"{i}, NVIDIA GeForce RTX 3090, {g['total']}, {g['total'] - g['used']}"
                )
        return 0, ("\n".join(lines) + "\n" if lines else ""), ""
    return 0, "NVIDIA-SMI (fake)\n", ""


def _run_fake_pbrun(
    script_text: str, args: list[str], env: Mapping[str, str]
) -> tuple[int, str, str] | None:
    if not args:
        return None
    tool, rest = args[0], args[1:]
    if tool not in ("deepvariant", "haplotypecaller", "fq2bam", "minimap2"):
        return None
    log_path = _parse_header_var(script_text, "LOG")
    gpus_path = _parse_header_var(script_text, "GPUS")
    tools_map = _parse_header_var(script_text, "TOOLS")
    beds = [rest[i + 1] for i, arg in enumerate(rest) if arg == "--interval-file"]
    intervals = [
        line.split()[:3]
        for bed in beds
        if os.path.isfile(bed)
        for line in Path(bed).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    with open(log_path, "a", encoding="utf-8") as out_f:
        out_f.write(
            json.dumps({"tool": tool, "args": rest, "intervals": intervals}) + "\n"
        )
    if not env.get("FAKE_GPUS"):
        return 1, "", "pbrun: no CUDA-capable device is detected\n"
    gpus = [
        g
        for g in json.loads(Path(gpus_path).read_text(encoding="utf-8"))
        if g is not None
    ]
    low = {
        "fq2bam": "--low-memory",
        "minimap2": "--low-memory",
        "haplotypecaller": "--htvc-low-memory",
    }.get(tool)

    def need(gpu: Mapping[str, int]) -> int:
        if low in rest:
            return {"haplotypecaller": 11_001}.get(tool, 13_865)
        if tool == "fq2bam":
            return gpu["total"] - 2_527
        return {"minimap2": 17_500, "haplotypecaller": 17_563}.get(tool, 13_211)

    if any(g["total"] - g["used"] < need(g) for g in gpus):
        return 1, "", f"pbrun {tool}: cudaErrorMemoryAllocation: out of memory\n"

    def opt(name: str) -> str | None:
        return rest[rest.index(name) + 1] if name in rest else None

    def every(name: str) -> list[str]:
        return [rest[i + 1] for i, arg in enumerate(rest) if arg == name]

    ref = opt("--ref")
    tmp_dir = opt("--tmp-dir")
    if not tmp_dir or not os.path.isdir(tmp_dir):
        return 1, "", "pbrun: --tmp-dir isn't a directory\n"
    assert ref is not None
    if tool in ("fq2bam", "minimap2"):
        if not isinstance(tools_map, dict):
            return None

        def pipe(stages: list[list[str]], out_path: str) -> tuple[int, str, str]:
            procs: list[subprocess.Popen[Any]] = []
            for stage in stages:
                stdin_arg = procs[-1].stdout if procs else subprocess.DEVNULL
                procs.append(
                    _REAL_POPEN(stage, stdin=stdin_arg, stdout=subprocess.PIPE)
                )
            cram = (
                ["-O", "cram", "--reference", ref] if out_path.endswith(".cram") else []
            )
            sort = _REAL_RUN(
                [tools_map["samtools"], "sort", *cram, "-o", out_path, "-"],
                stdin=procs[-1].stdout,
            )
            if any(p.wait() for p in procs) or sort.returncode:
                return 1, "", f"pbrun {tool}: alignment failed\n"
            _REAL_RUN([tools_map["samtools"], "index", out_path], check=True)
            Path(out_path.rsplit(".", 1)[0] + "_chrs.txt").write_text(
                "chr1\n", encoding="utf-8"
            )
            return 0, "", ""

        out_bam = opt("--out-bam")
        assert out_bam is not None
        if tool == "fq2bam":
            paired = "--in-fq" in rest
            at = rest.index("--in-fq" if paired else "--in-se-fq") + 1
            reads, rg = rest[at : at + 1 + paired], rest[at + 1 + paired]
            if "\\tPU:" not in rg:
                return 1, "", "pbrun fq2bam: the read group needs a PU\n"
            return pipe([[tools_map["bwa"], "mem", "-R", rg, ref, *reads]], out_bam)
        preset_map = {
            "map-hifi": "map-hifi",
            "map-ont": "map-ont",
            "map-pbmm2": "map-hifi",
        }
        preset = opt("--preset")
        assert preset is not None
        mm2 = [tools_map["minimap2"], "-a", "-y", "-x", preset_map[preset]]
        if "--in-bam" in rest:
            in_bam_arg = opt("--in-bam")
            assert in_bam_arg is not None
            header = _REAL_RUN(
                [tools_map["samtools"], "view", "-H", in_bam_arg],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            rg = next(line for line in header.splitlines() if line.startswith("@RG"))
            return pipe(
                [
                    [tools_map["samtools"], "fastq", "-T", "RG", in_bam_arg],
                    [*mm2, "-R", rg.replace("\t", "\\t"), ref, "-"],
                ],
                out_bam,
            )
        in_fq = opt("--in-fq")
        assert in_fq is not None
        rg = (
            f"@RG\\tID:{opt('--read-group-id-prefix')}\\tSM:{opt('--read-group-sm')}"
            f"\\tLB:{opt('--read-group-lb')}\\tPL:{opt('--read-group-pl')}"
        )
        return pipe([[*mm2, "-R", rg, ref, in_fq]], out_bam)
    starts: list[tuple[str, int]] = []
    for interval in every("-L"):
        if os.path.isabs(interval) or interval.endswith(".bed"):
            return (
                1,
                "",
                f"pbrun {tool}: invalid interval {interval}; "
                "pass interval files with --interval-file\n",
            )
        chrom, _, span = interval.partition(":")
        starts.append((chrom, int(span.split("-")[0]) if span else 1))
    for bed in every("--interval-file"):
        kinds: tuple[str, ...] = (
            (".bed",)
            if tool == "deepvariant"
            else (".bed", ".interval_list", ".list", ".intervals")
        )
        if not bed.endswith(kinds):
            return 1, "", f"pbrun {tool}: unknown interval file format: {bed}\n"
        for line in Path(bed).read_text(encoding="utf-8").splitlines():
            if line.strip():
                chrom, start = line.split()[:2]
                starts.append((chrom, int(start) + 1))
    in_bam = opt("--in-bam")
    if not in_bam or not os.path.exists(in_bam):
        return 1, "", f"pbrun {tool}: no such input {in_bam}\n"
    contigs = [
        line.split("\t")[:2]
        for line in Path(ref + ".fai").read_text(encoding="utf-8").splitlines()
    ]
    order = {name: i for i, (name, _) in enumerate(contigs)}
    sequences = _read_fasta_sequences(ref)
    header = ["##fileformat=VCFv4.2"]
    header += [f"##contig=<ID={name},length={length}>" for name, length in contigs]
    header += ['##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">']
    columns = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS"
    calls: list[tuple[int, int, str]] = []
    for chrom, pos in sorted(set(starts), key=lambda s: (order[s[0]], s[1])):
        base = sequences[chrom][pos - 1]
        alt = "C" if base.upper() != "C" else "G"
        if base.islower():
            alt = alt.lower()
        calls.append(
            (
                order[chrom],
                pos,
                f"{chrom}\t{pos}\t.\t{base}\t{alt}\t50\tPASS\t.\tGT\t1/1",
            )
        )
    out = opt("--out-variants")
    assert out is not None
    vcf = out
    if "--gvcf" in rest:
        if not out.endswith(".g.vcf.gz"):
            return 1, "", "pbrun deepvariant: --gvcf needs a .g.vcf.gz output\n"
        vcf = out[: -len(".g.vcf.gz")] + ".vcf.gz"
        gvcf_header = header + [
            '##INFO=<ID=END,Number=1,Type=Integer,Description="End">',
            '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="GQ">',
            '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Min DP">',
            columns,
        ]
        gvcf_rows: list[tuple[int, int, int, str]] = [
            (
                idx,
                pos,
                0,
                line.replace("\tGT\t1/1", "\tGT:GQ:MIN_DP\t1/1:50:20"),
            )
            for idx, pos, line in calls
        ]
        gvcf_rows += [
            (
                order[name],
                1,
                1,
                f"{name}\t1\t.\tN\t<*>\t0\t.\tEND={length}\tGT:GQ:MIN_DP\t0/0:50:20",
            )
            for name, length in contigs
        ]
        gvcf_text = (
            "\n".join(gvcf_header + [row[3] for row in sorted(gvcf_rows)]) + "\n"
        )
        _write_bgzip(gvcf_text, out)
    _write_bgzip(
        "\n".join([*header, columns, *(line for _, _, line in calls)]) + "\n", vcf
    )
    return 0, "", ""


_CONTAINER_BIN_PREFIXES = ("/opt/deepvariant/bin/", "/opt/bin/")


def _resolve_container_tool(dv_bin: Path, exe: str) -> tuple[str, Path] | None:
    if not exe or exe in (".", "..") or exe.endswith(("/", "\\")):
        return None
    if "/" not in exe and "\\" not in exe:
        return exe, dv_bin / exe
    for prefix in _CONTAINER_BIN_PREFIXES:
        if exe.startswith(prefix):
            rel = exe[len(prefix) :]
            if rel and "/" not in rel and "\\" not in rel and rel not in (".", ".."):
                return rel, dv_bin / rel
            return None
    candidate = Path(exe)
    if not candidate.is_absolute() or candidate.name in ("", ".", ".."):
        return None
    try:
        resolved_dv_bin = dv_bin.resolve()
        resolved_parent = candidate.parent.resolve()
    except OSError:
        return None
    if resolved_parent != resolved_dv_bin:
        return None
    name = candidate.stem if candidate.suffix.lower() == ".cmd" else candidate.name
    return name, candidate


def _run_fake_docker(
    script_text: str, args: list[str], *, bcftools: str, samtools: str
) -> tuple[int, str, str] | None:
    if not args:
        return None
    if args[0] == "events":
        return None
    root = Path(_parse_header_var(script_text, "ROOT"))
    dv_bin = Path(_parse_header_var(script_text, "DV_BIN"))
    st = json.loads((root / "state.json").read_text(encoding="utf-8"))
    running = root / "running"

    def log(record: dict[str, Any]) -> None:
        with (root / "docker.jsonl").open("a", encoding="utf-8") as out:
            out.write(json.dumps(record) + "\n")

    def flag(name: str) -> str:
        return args[args.index(name) + 1]

    if args[0] != "run":
        log({"cmd": args[0], "args": args})
    if args[0] == "info":
        if st["info_error"]:
            return 1, "", str(st["info_error"]) + "\n"
        answers = {
            "{{json .ServerVersion}}": '"27.3.1"',
            "{{.Architecture}}": st["arch"],
            "{{.MemTotal}}": str(st["mem_total"]),
            "{{json .Runtimes}}": st["runtimes"],
        }
        return 0, answers[flag("--format")] + "\n", ""
    if args[:2] == ["image", "inspect"]:
        image = st["images"].get(args[-1])
        if image is None:
            return 1, "", f"Error: No such image: {args[-1]}\n"
        if "--format" in args:
            val = image["id"] if flag("--format") == "{{.Id}}" else image["platform"]
            return 0, str(val) + "\n", ""
        system, _, machine = image["platform"].partition("/")
        payload = [
            {
                "Id": image["id"],
                "RepoDigests": image["digests"],
                "Os": system,
                "Architecture": machine,
                "Config": {"Labels": image.get("labels") or None},
            }
        ]
        return 0, json.dumps(payload) + "\n", ""
    if args[0] == "ps":
        if st["ps_error"]:
            return 1, "", str(st["ps_error"]) + "\n"
        label = flag("--filter").removeprefix("label=")
        matched = [
            name
            for name in sorted(os.listdir(running))
            if json.loads((running / name).read_text(encoding="utf-8"))["label"]
            == label
        ]
        return 0, ("\n".join(matched) + "\n" if matched else ""), ""
    if args[0] == "kill":
        record_path = running / args[1]
        with suppress(OSError, ValueError):
            pid = json.loads(record_path.read_text(encoding="utf-8"))["pid"]
            record_path.unlink()
            if pid > 0 and hasattr(signal, "SIGKILL"):
                os.kill(pid, signal.SIGKILL)
        return 0, "", ""
    if args[0] != "run":
        return 1, "", f"fake docker: unknown command {args}\n"

    opts: dict[str, Any] = {"-e": [], "-v": [], "--mount": []}
    i = 1
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--rm" or args[i].startswith(("--pull=", "--network=")):
            opts[args[i].split("=")[0]] = args[i]
            i += 1
        elif args[i] in ("-e", "-v", "--mount"):
            if i + 1 >= len(args):
                return None
            opts[args[i]].append(args[i + 1])
            i += 2
        else:
            if i + 1 >= len(args):
                return None
            opts[args[i]] = args[i + 1]
            i += 2
    if i >= len(args):
        return None
    image, command = args[i], list(args[i + 1 :])
    effective_command = (
        [opts["--entrypoint"], *command] if opts.get("--entrypoint") else list(command)
    )
    if not effective_command:
        return None
    resolved_tool = _resolve_container_tool(dv_bin, effective_command[0])
    if resolved_tool is None:
        return None
    tool_name, tool_path = resolved_tool
    tool_script = _read_tool_script(tool_path)
    if tool_script is None:
        return None
    clair3_meta: dict[str, Any] | None = None
    cuda_match: re.Match[str] | None = None
    if tool_name == "pbrun":
        if (
            len(effective_command) < 2
            or effective_command[1]
            not in ("deepvariant", "haplotypecaller", "fq2bam", "minimap2")
            or _parse_header_var(tool_script, "LOG") is None
            or _parse_header_var(tool_script, "GPUS") is None
        ):
            return None
    elif tool_name == "run_clair3.sh":
        clair3_meta = _parse_clair3_meta(tool_script)
        if clair3_meta is None:
            return None
    elif tool_name == "python" and "torch.cuda.is_available()" in " ".join(
        effective_command
    ):
        cuda_match = re.search(r"print\((True|False) and", tool_script)
        if cuda_match is None:
            return None
    else:
        return None

    env = dict(e.split("=", 1) for e in opts["-e"])
    mounts = [v.split(":")[0] for v in opts["-v"]]
    for mount in opts["--mount"]:
        fields = dict(
            field.split("=", 1) for field in next(csv.reader([mount], strict=True))
        )
        if fields["type"] != "bind" or fields["source"] != fields["target"]:
            return (
                1,
                "",
                "fake docker: expected a bind mount at the same host and container path\n",
            )
        mounts.append(fields["target"])
    name = opts.get("--name", "anonymous")
    log(
        {
            "cmd": "run",
            "image": image,
            "name": name,
            "label": opts.get("--label"),
            "entrypoint": opts.get("--entrypoint"),
            "pull": opts.get("--pull"),
            "network": opts.get("--network"),
            "gpus": opts.get("--gpus"),
            "cpus": opts.get("--cpus"),
            "env": env,
            "mounts": mounts,
            "command": command,
        }
    )
    if image not in st["images"]:
        return 1, "", f"docker: Error response from daemon: No such image: {image}\n"
    if "--gpus" in opts and not st["gpus"]:
        return (
            1,
            "",
            "docker: Error response from daemon: could not select device driver with capabilities: [[gpu]]\n",
        )
    if (
        mounts
        and hasattr(os, "getuid")
        and opts.get("-u") != f"{os.getuid()}:{os.getgid()}"
    ):
        return (
            1,
            "",
            "fake docker: would run as root and leave root-owned outputs\n",
        )

    def visible(path: str) -> bool:
        return any(os.path.commonpath([path, m]) == m for m in mounts) and (
            not os.path.exists(path)
            or any(
                os.path.commonpath([os.path.realpath(path), os.path.realpath(m)])
                == os.path.realpath(m)
                for m in mounts
            )
        )

    words = (
        shlex.split(effective_command[2])
        if effective_command[:2] == ["/bin/bash", "-c"]
        else effective_command
    )
    paths: list[str | None] = []
    for word in words:
        value = (
            word.split("=", 1)[-1] if word.startswith("--") and "=" in word else word
        )
        if value.startswith("/"):
            paths.append(value)
        else:
            paths.extend(re.findall(r"/[^\s\"']+", value))
    paths += [env.get("HOME"), env.get("TMPDIR"), opts.get("-w")]
    for path in paths:
        if (
            path
            and path != "/tmp"
            and not path.startswith(("/opt/", "/bin/", "/usr/"))
            and not visible(path)
        ):
            return (
                1,
                "",
                f"{path}: No such file or directory (not mounted in the container)\n",
            )
    container_env = {
        "PATH": f"{dv_bin}:/usr/bin:/bin",
        **env,
        "FAKE_DV_IN_IMAGE": "1",
        "FAKE_CONTAINER": name,
        "FAKE_OOM_DIR": str(root / "oom"),
        "FAKE_GPUS": "1" if "--gpus" in opts else "",
        "FAKE_MOUNTS": os.pathsep.join(mounts),
    }
    if tool_name == "pbrun":
        return _run_fake_pbrun(tool_script, effective_command[1:], container_env)
    if tool_name == "run_clair3.sh":
        assert clair3_meta is not None
        return _run_fake_clair3(
            dv_bin,
            effective_command[1:],
            clair3_meta,
            container_env,
            subprocess.DEVNULL,
            bcftools=bcftools,
            samtools=samtools,
        )
    assert cuda_match is not None
    has_cuda = cuda_match.group(1) == "True" and bool(container_env["FAKE_GPUS"])
    return 0, f"{has_cuda}\n", ""


def _read_tool_script(path: Path) -> str | None:
    candidate = path.with_suffix(".py") if path.suffix.lower() == ".cmd" else path
    if not candidate.is_file():
        return None
    try:
        data = candidate.read_bytes()
    except OSError:
        return None
    if len(data) > 65_536 or b"\x00" in data[:512]:
        return None
    return data.decode("utf-8", errors="ignore")


def _resolve_executable(cmd0: str, env: Mapping[str, str] | None) -> Path | None:
    if os.path.sep in cmd0 or (os.path.altsep and os.path.altsep in cmd0):
        return Path(cmd0)
    search_path = (env or os.environ).get("PATH")
    found = shutil.which(cmd0, path=search_path)
    return Path(found) if found else None


class _ThreadedVcfAllelesProcess:
    """In-process OS-pipe stand-in for `python .../vcf_alleles.py` in pipelines."""

    def __init__(
        self,
        cmd: list[str],
        *,
        stdin: Any,
        stdout: Any,
        stderr: Any,
    ) -> None:
        self.args = cmd
        self.pid = 0
        self.returncode: int | None = None
        self.stdin: Any = None
        self.stderr: Any = None
        self._done = threading.Event()

        in_fd: int | None = None
        source_path = cmd[2] if len(cmd) > 2 else None
        if source_path is None and stdin not in (None, subprocess.DEVNULL):
            raw_fd = stdin if isinstance(stdin, int) else stdin.fileno()
            in_fd = os.dup(raw_fd)

        out_w_fd: int | None = None
        if stdout == subprocess.PIPE:
            r_fd, out_w_fd = os.pipe()
            self.stdout: Any = os.fdopen(r_fd, "rb")
        elif isinstance(stdout, int):
            out_w_fd = os.dup(stdout)
            self.stdout = None
        elif stdout is not None and hasattr(stdout, "fileno"):
            out_w_fd = os.dup(stdout.fileno())
            self.stdout = None
        else:
            self.stdout = None

        err_fd: int | None = None
        if isinstance(stderr, int):
            err_fd = os.dup(stderr)
        elif stderr not in (None, subprocess.PIPE, subprocess.DEVNULL) and hasattr(
            stderr, "fileno"
        ):
            err_fd = os.dup(stderr.fileno())

        def _worker() -> None:
            rc = 0
            try:
                assert out_w_fd is not None
                with os.fdopen(out_w_fd, "wb") as sink:
                    if source_path is not None:
                        opener = (
                            gzip.open
                            if source_path.lower().endswith((".gz", ".bgz"))
                            else open
                        )
                        with opener(source_path, "rb") as src:
                            vcf_alleles._uppercase_stream(src, sink)
                    else:
                        assert in_fd is not None
                        with os.fdopen(in_fd, "rb") as src:
                            vcf_alleles._uppercase_stream(src, sink)
            except BrokenPipeError:
                rc = 141
            except Exception:
                rc = 1
                if err_fd is not None:
                    with suppress(OSError):
                        _write_all_fd(err_fd, traceback.format_exc().encode("utf-8"))
            finally:
                if err_fd is not None:
                    with suppress(OSError):
                        os.close(err_fd)
                self.returncode = rc
                self._done.set()

        threading.Thread(target=_worker, daemon=True).start()

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: Any, **_kwargs: Any) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout or 0)
        assert self.returncode is not None
        return self.returncode

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        del input
        self.wait(timeout)
        out = self.stdout.read() if self.stdout is not None else None
        return out, None

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


_VCF_ALLELES_PATH = str(Path(vcf_alleles.__file__).resolve())


def _is_vcf_alleles_cmd(cmd: list[str]) -> bool:
    if len(cmd) < 2 or cmd[0] != sys.executable:
        return False
    try:
        return str(Path(cmd[1]).resolve()) == _VCF_ALLELES_PATH
    except OSError:
        return False


def _bgzf_block(data: bytes) -> bytes:
    compressor = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = compressor.compress(data) + compressor.flush()
    bsize = 18 + len(compressed) + 8 - 1
    header = (
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
        + struct.pack("<H", bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data) & 0xFFFFFFFF)
    return header + compressed + trailer


def _is_bgzip_pipe_cmd(cmd: list[str], env: Mapping[str, str] | None) -> bool:
    if len(cmd) < 2 or _BGZIP_RESOLVED is None:
        return False
    resolved = _resolve_executable(cmd[0], env)
    if resolved is None or resolved != _BGZIP_RESOLVED:
        return False
    seen_c = False
    i = 1
    while i < len(cmd):
        arg = cmd[i]
        if arg == "-c":
            seen_c = True
            i += 1
        elif arg in ("-@", "--threads") and i + 1 < len(cmd) and cmd[i + 1].isdigit():
            i += 2
        else:
            return False
    return seen_c


class _ThreadedBgzipProcess:
    """In-process RFC 1952 BGZF compressor for `bgzip [-@ N] -c` pipeline stages."""

    def __init__(
        self,
        cmd: list[str],
        *,
        stdin: Any,
        stdout: Any,
        stderr: Any,
    ) -> None:
        self.args = cmd
        self.pid = 0
        self.returncode: int | None = None
        self.stdin: Any = None
        self.stderr: Any = None
        self._done = threading.Event()

        if stdin == subprocess.PIPE:
            in_fd, in_w_fd = os.pipe()
            self.stdin = os.fdopen(in_w_fd, "wb")
        else:
            raw_in_fd = stdin if isinstance(stdin, int) else stdin.fileno()
            in_fd = os.dup(raw_in_fd)

        out_w_fd: int | None = None
        if stdout == subprocess.PIPE:
            r_fd, out_w_fd = os.pipe()
            self.stdout: Any = os.fdopen(r_fd, "rb")
        elif isinstance(stdout, int):
            out_w_fd = os.dup(stdout)
            self.stdout = None
        elif stdout is not None and hasattr(stdout, "fileno"):
            out_w_fd = os.dup(stdout.fileno())
            self.stdout = None
        else:
            self.stdout = None

        err_fd: int | None = None
        if isinstance(stderr, int):
            err_fd = os.dup(stderr)
        elif stderr not in (None, subprocess.PIPE, subprocess.DEVNULL) and hasattr(
            stderr, "fileno"
        ):
            err_fd = os.dup(stderr.fileno())

        def _worker() -> None:
            rc = 0
            try:
                assert out_w_fd is not None
                with os.fdopen(in_fd, "rb") as src, os.fdopen(out_w_fd, "wb") as sink:
                    while True:
                        chunk = src.read(_BGZF_MAX_BLOCK)
                        if not chunk:
                            break
                        sink.write(_bgzf_block(chunk))
                    sink.write(_BGZF_EOF)
            except BrokenPipeError:
                rc = 141
            except Exception:
                rc = 1
                if err_fd is not None:
                    with suppress(OSError):
                        _write_all_fd(err_fd, traceback.format_exc().encode("utf-8"))
            finally:
                if err_fd is not None:
                    with suppress(OSError):
                        os.close(err_fd)
                self.returncode = rc
                self._done.set()

        threading.Thread(target=_worker, daemon=True).start()

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: Any, **_kwargs: Any) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout or 0)
        assert self.returncode is not None
        return self.returncode

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        del input
        self.wait(timeout)
        out = self.stdout.read() if self.stdout is not None else None
        return out, None

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass

    def __enter__(self) -> _ThreadedBgzipProcess:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.stdin is not None:
            with suppress(OSError):
                self.stdin.close()
        if self.stdout is not None:
            with suppress(OSError):
                self.stdout.close()
        self.wait()


def _try_cached_samtools_header(
    cmd: list[str], kwargs: Mapping[str, Any]
) -> _CompletedProcess | None:
    """Serve pure `samtools view -H [-T ref] [--no-PG] [--] <path>` from cache."""
    if len(cmd) < 4 or cmd[1:3] != ["view", "-H"] or _SAMTOOLS_RESOLVED is None:
        return None
    if kwargs.get("stdout") != subprocess.PIPE:
        return None
    if kwargs.get("stdin") not in (None, subprocess.DEVNULL):
        return None
    env = cast(Mapping[str, str] | None, kwargs.get("env"))
    if _resolve_executable(cmd[0], env) != _SAMTOOLS_RESOLVED:
        return None
    no_pg = False
    ref_arg: str | None = None
    positional: list[str] = []
    i = 3
    end_of_opts = False
    while i < len(cmd):
        arg = cmd[i]
        if not end_of_opts and arg == "--":
            end_of_opts = True
            i += 1
        elif not end_of_opts and arg == "--no-PG":
            no_pg = True
            i += 1
        elif not end_of_opts and arg in ("-T", "--reference") and i + 1 < len(cmd):
            ref_arg = cmd[i + 1]
            i += 2
        elif not end_of_opts and arg.startswith("-"):
            return None
        else:
            positional.append(arg)
            i += 1
    if len(positional) != 1:
        return None
    cwd = kwargs.get("cwd")
    base = Path(str(cwd)) if cwd is not None else None
    aln_path = Path(positional[0])
    if base is not None and not aln_path.is_absolute():
        aln_path = base / aln_path
    ref_path: Path | None = None
    if ref_arg is not None:
        ref_path = Path(ref_arg)
        if base is not None and not ref_path.is_absolute():
            ref_path = base / ref_path
    try:
        aln_sha = _file_sha256(aln_path)
        ref_sha = _file_sha256(ref_path) if ref_path is not None else b""
    except OSError:
        return None
    key = (aln_sha, ref_sha, no_pg)
    cached = _SAMTOOLS_HEADER_CACHE.get(key)
    if cached is not None:
        out_s, err_s = cached
        return _build_process(cmd, 0, out_s, err_s, kwargs)
    res = _REAL_RUN(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env=dict(env) if env is not None else None,
        cwd=str(cwd) if cwd is not None else None,
        check=False,
    )
    out_s = res.stdout or ""
    err_s = res.stderr or ""
    if res.returncode == 0:
        _SAMTOOLS_HEADER_CACHE[key] = (out_s, err_s)
    return _build_process(cmd, res.returncode, out_s, err_s, kwargs)


def _run_fake_wgse_clair3(
    script_text: str,
    args: list[str],
    env: Mapping[str, str],
    stdin_obj: Any,
    *,
    bcftools: str,
    samtools: str,
) -> tuple[int, str, str] | None:
    state_match = re.search(r"Path\((['\"].*?['\"])\)\.read_text\(\)", script_text)
    exec_match = re.search(r"os\.execv\((['\"].*?['\"]),", script_text)
    if state_match is None or exec_match is None:
        return None
    state_path = Path(ast.literal_eval(state_match.group(1)))
    target_path = Path(ast.literal_eval(exec_match.group(1)))
    if args == ["--wgse-device-check"]:
        text = state_path.read_text(encoding="utf-8")
        if text == "unusable":
            return 4, "", ""
        return 0, text + "\n", ""
    target_script = _read_tool_script(target_path)
    if target_script is None:
        return None
    meta = _parse_clair3_meta(target_script)
    if meta is None:
        return None
    return _run_fake_clair3(
        target_path.parent,
        args,
        meta,
        env,
        stdin_obj,
        bcftools=bcftools,
        samtools=samtools,
    )


def _run_fake_pharmcat_pipeline(
    script_path: Path, args: list[str], cwd: str | Path | None
) -> tuple[int, str, str] | None:
    try:
        script = script_path.read_text(encoding="utf-8")
    except OSError:
        return None
    if '"shadow_jar"' not in script or '"omit-phenotypes"' not in script:
        return None
    here = script_path.parent
    out = Path(args[args.index("-o") + 1])
    bf = args[args.index("-bf") + 1]
    outside = out / f"{bf}.outside.tsv"
    shutil.copy(args[0], here / "seen.vcf.gz")
    cwd_path = Path(cwd) if cwd is not None else Path.cwd()
    (here / "run.json").write_text(
        json.dumps(
            {
                "argv": args,
                "shadow_jar": (cwd_path / "pharmcat.jar").is_file(),
                "outside": outside.read_text(encoding="utf-8")
                if outside.exists()
                else None,
            }
        ),
        encoding="utf-8",
    )
    if (here / "exit").exists():
        return int((here / "exit").read_text(encoding="utf-8")), "", ""
    (out / f"{bf}.report.html").write_text("<html></html>", encoding="utf-8")
    if (here / "omit-phenotypes").exists():
        return 0, "", ""
    genes: dict[str, Any] = {
        "CYP2C19": {
            "callSource": "MATCHER",
            "recommendationDiplotypes": [
                {
                    "allele1": {"name": "*1"},
                    "allele2": {"name": "*17"},
                    "phenotypes": ["Rapid Metabolizer"],
                    "lookupKey": ["Rapid Metabolizer"],
                }
            ],
        }
    }
    if outside.exists():
        for line in outside.read_text(encoding="utf-8").splitlines():
            gene, genotype = line.split("\t")[:2]
            a, b = genotype.split("/")
            genes[gene] = {
                "recommendationDiplotypes": [
                    {
                        "allele1": {"name": a},
                        "allele2": {"name": b},
                        "phenotypes": ["Outside call"],
                    }
                ]
            }
    (out / f"{bf}.phenotype.json").write_text(
        json.dumps({"geneReports": genes}), encoding="utf-8"
    )
    return 0, "", ""


def install_in_process_caller_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run FakeGatk, FakeClair3, FakeParabricks, FakeDocker, fake nvidia-smi,
    fake wgse-clair3, fake pharmcat_pipeline, and pipeline vcf_alleles.py stages
    in-process at ``ProcessRegistry.spawn``."""
    current_spawn = process_registry.ProcessRegistry.spawn

    def spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        cmd = [str(part) for part in command]
        if cmd:
            if (
                _is_vcf_alleles_cmd(cmd)
                and kwargs.get("stdout") not in (None, subprocess.DEVNULL)
                and shutil.which("bcftools") == _BCFTOOLS
            ):
                return cast(
                    subprocess.Popen[Any],
                    _ThreadedVcfAllelesProcess(
                        cmd,
                        stdin=kwargs.get("stdin"),
                        stdout=kwargs.get("stdout"),
                        stderr=kwargs.get("stderr"),
                    ),
                )
            env = cast(Mapping[str, str] | None, kwargs.get("env"))
            if (
                _is_bgzip_pipe_cmd(cmd, env)
                and kwargs.get("stdin") not in (None, subprocess.DEVNULL)
                and kwargs.get("stdout") not in (None, subprocess.DEVNULL)
            ):
                return cast(
                    subprocess.Popen[Any],
                    _ThreadedBgzipProcess(
                        cmd,
                        stdin=kwargs.get("stdin"),
                        stdout=kwargs.get("stdout"),
                        stderr=kwargs.get("stderr"),
                    ),
                )
            cached_header = _try_cached_samtools_header(cmd, kwargs)
            if cached_header is not None:
                return cast(subprocess.Popen[Any], cached_header)
            if (
                len(cmd) >= 2
                and cmd[0] == sys.executable
                and Path(cmd[1]).name == "pharmcat_pipeline"
            ):
                pharmcat_result = _run_fake_pharmcat_pipeline(
                    Path(cmd[1]), cmd[2:], kwargs.get("cwd")
                )
                if pharmcat_result is not None:
                    code, out_s, err_s = pharmcat_result
                    return cast(
                        subprocess.Popen[Any],
                        _build_process(cmd, code, out_s, err_s, kwargs),
                    )
            resolved = _resolve_executable(cmd[0], env)
            script = _read_tool_script(resolved) if resolved is not None else None
            if resolved is not None and script is not None:
                result: tuple[int, str, str] | None = None
                name = (
                    resolved.stem
                    if resolved.suffix.lower() == ".cmd"
                    else resolved.name
                )
                if name == "gatk" and (resolved.parent / "gatk-state.json").is_file():
                    result = _run_fake_gatk(
                        resolved.parent,
                        cmd[1:],
                        bcftools=_BCFTOOLS,
                        samtools=_SAMTOOLS,
                    )
                elif name == "run_clair3.sh" and (resolved.parent / "models").is_dir():
                    meta = _parse_clair3_meta(script)
                    if meta is not None:
                        result = _run_fake_clair3(
                            resolved.parent,
                            cmd[1:],
                            meta,
                            env or os.environ,
                            kwargs.get("stdin"),
                            bcftools=_BCFTOOLS,
                            samtools=_SAMTOOLS,
                        )
                elif name == "wgse-clair3" and "--wgse-device-check" in script:
                    result = _run_fake_wgse_clair3(
                        script,
                        cmd[1:],
                        env or os.environ,
                        kwargs.get("stdin"),
                        bcftools=_BCFTOOLS,
                        samtools=_SAMTOOLS,
                    )
                elif name == "docker" and "FAKE_DV_IN_IMAGE" in script:
                    result = _run_fake_docker(
                        script,
                        cmd[1:],
                        bcftools=_BCFTOOLS,
                        samtools=_SAMTOOLS,
                    )
                elif name == "nvidia-smi" and "NVIDIA-SMI (fake)" in script:
                    result = _run_fake_nvidia_smi(script, cmd[1:])
                if result is not None:
                    code, out_s, err_s = result
                    return cast(
                        subprocess.Popen[Any],
                        _build_process(cmd, code, out_s, err_s, kwargs),
                    )
        return current_spawn(self, key, command, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", spawn)


def run_python_script_in_process(source: str, argv: list[str]) -> tuple[int, str, str]:
    """Execute a small self-contained test stand-in Python script without
    mutating global ``sys`` streams or ``sys.argv``."""
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()

    def _fake_exit(code: object = 0) -> None:
        raise _ScriptExit(code)

    fake_sys = SimpleNamespace(
        argv=list(argv),
        stdout=stdout_buf,
        stderr=stderr_buf,
        exit=_fake_exit,
        platform=sys.platform,
        executable=sys.executable,
    )
    namespace: dict[str, Any] = {
        "__name__": "__main__",
        "print": functools.partial(print, file=stdout_buf),
        "_FAKE_SYS": fake_sys,
    }
    # Bind `sys` in the script to our isolated namespace without touching
    # module-level sys for other threads.
    rewritten = re.sub(
        r"^import\s+json,\s*pathlib,\s*subprocess,\s*sys\b",
        "import json, pathlib, subprocess; sys = _FAKE_SYS",
        source,
        count=1,
        flags=re.MULTILINE,
    )
    returncode = 0
    try:
        exec(compile(rewritten, argv[0], "exec"), namespace)  # noqa: S102
    except _ScriptExit as exc:
        if exc.code is None or exc.code == 0:
            returncode = 0
        elif isinstance(exc.code, int):
            returncode = exc.code
        else:
            stderr_buf.write(f"{exc.code}\n")
            returncode = 1
    except Exception:
        stderr_buf.write(traceback.format_exc())
        returncode = 1
    return returncode, stdout_buf.getvalue(), stderr_buf.getvalue()


def install_in_process_scripts(
    monkeypatch: pytest.MonkeyPatch, scripts: Mapping[str, str]
) -> None:
    """Run registered Python script paths in-process at ``ProcessRegistry.spawn``.

    Falls back to real OS subprocesses when stdout is inherited (``stdout=None``)
    so OS-level file-descriptor tests (``capfd``) observe genuine child output.
    """
    current_spawn = process_registry.ProcessRegistry.spawn

    def spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        cmd = [str(part) for part in command]
        if len(cmd) >= 2 and cmd[0] == sys.executable and cmd[1] in scripts:
            code, out_s, err_s = run_python_script_in_process(scripts[cmd[1]], cmd[1:])
            return cast(
                subprocess.Popen[Any],
                _build_process(cmd, code, out_s, err_s, kwargs),
            )
        return current_spawn(self, key, command, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", spawn)
